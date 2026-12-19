"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

from __future__ import annotations


"""
Server-side BIP32-style hardened key derivation and node KEL lifecycle manager.

Provides:
  - derive_secure_path()       — pure hardened derivation used by this module
  - NodeKeyRotationManager     — enforces KEL lifecycle at startup and runs the
                                 periodic background checker

Startup contract
----------------
On every node start the manager:

1. Requires ``seed`` in config.json AND ``SECOND_FACTOR`` environment variable.
   If either is absent the node refuses to start.

2. Derives the inception signing key K0 = derive(BIP32(seed), SECOND_FACTOR).

3. Checks for a KEL inception on-chain or in the mempool for K0.
   Auto-creates one if none exists.

Periodic contract
-----------------
The ``background_kel_checker`` coroutine polls for the inception being confirmed
on-chain and then sets ``config.kel_*`` signing key.

Off-chain auth ratchet (Phase 1)
---------------------------------
P2P challenge signatures use an off-chain ratchet derived from the on-chain
anchor key K_n.  Each auth event:
  1. Derives the next ratchet key K_{n+i} from K_{n+i-1}
  2. Stores a self-certifying entry in ``key_event_log`` (main DB):
       { counter, anchor_public_key, public_key, prev_public_key,
         certification, purpose, timestamp }
  3. Returns K_{n+i} for the caller to sign with

Verifiers fetch GET /kel-offchain-log to walk the chain from the on-chain
anchor to the current signing key without knowing SECOND_FACTOR.

Off-chain auth tips live in ``key_event_log``.  Branch announcements place
their own mempool KEL entries.  Block generation parents coinbase off the
live tip (on-chain + mempool + ``key_event_log``) without a separate
auth-interval re-anchor package.
"""

import asyncio
import base64
import hashlib
import hmac as _hmac
import os
import struct
import sys
import time
from dataclasses import dataclass

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey as _CoincurvePrivateKey
from coincurve._libsecp256k1 import ffi as _ffi
from coincurve.keys import PrivateKey

from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.dualrotation import document_kel_field
from yadacoin.core.keyeventlog import KeyEventLog
from yadacoin.enums.peertypes import PEER_TYPES

# ---------------------------------------------------------------------------
# Re-anchor triplet — produced by _queue_reanchor for the block mining path.
# Collects the three transactions (unconfirmed, confirming, coinbase) that
# together form the on-chain KEL anchor step, plus the key material needed
# to sign the coinbase and populate its KEL fields.
# ---------------------------------------------------------------------------


class KelMiningRatchetNotReady(Exception):
    """Mining template cannot be built until a real main-KEL tip exists.

    Raised instead of returning an empty :class:`ReanchorTriplet` (which
    previously crashed pool init with ``to=None`` in coinbase hashing).
    """


@dataclass
class ReanchorTriplet:
    """Coinbase KEL package for block generation.

    ``coinbase_confirming`` is template-only (injected into the candidate
    block with the coinbase).  Tip is resolved from the live main KEL
    (on-chain hash-link preferred; mempool allowed for bootstrap) so a
    full triplet is always produced when the node KEL exists.

    kn1/kn2/kn3 key material supports an optional same-block pool-payout
    rotation that extends the coinbase confirming tip (template-only; no
    mempool).
    """

    coinbase_confirming: object  # Transaction — confirming KEL step after coinbase
    signer_private_key: str  # hex — key that signs the coinbase (Kn)
    signer_public_key: str  # hex — block / coinbase public key
    coinbase_prerotated: str  # address — coinbase's prerotated_key_hash (Kn+1)
    coinbase_twice_prerotated: (
        str  # address — coinbase's twice_prerotated_key_hash (Kn+2)
    )
    coinbase_public_key_hash: str  # address — coinbase's public_key_hash (Kn)
    coinbase_prev_public_key_hash: str  # address — coinbase's prev_public_key_hash
    coinbase_counter: object = None  # int | None — tip.counter + 1
    coinbase_inception_public_key_hash: str = ""  # tip inception tag
    kn1_private_key: str = ""  # hex — signs coinbase_confirming
    kn1_public_key: str = ""  # hex
    kn2_private_key: str = ""  # hex — first template payout unconfirmed signer
    kn2_public_key: str = ""  # hex
    kn2_chain_code: str = ""  # hex — seed to derive further payout pairs
    kn2_address: str = ""  # addr(Kn+2)


# ---------------------------------------------------------------------------
# BIP32-style hardened derivation helpers — server-side Python equivalent of
# deriveSecurePath() from templates/key_rotation.html.
# ---------------------------------------------------------------------------

_CURVE_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

# Max BIP32 hops when walking K0 → tip.prerotated for coinbase signer.
DERIVE_TIP_SIGNER_MAX_STEPS = 100000


def _is_kel_pkh_unique_violation(exc) -> bool:
    """True when Mongo rejects a key_event_log write due to unique __kel_pkh."""
    msg = str(exc)
    return "E11000" in msg and "__kel_pkh" in msg and "public_key_hash" in msg


async def _repair_kel_pkh_unique_index(config) -> None:
    """Drop legacy unique __kel_pkh and recreate it non-unique.

    Peer-branch root (counter 0) and first advance (counter 1) both use
    public_key_hash=addr(Kp0).  Early KEL rollout created a unique index that
    still lives on many nodes; create_indexes cannot change uniqueness in place.
    """
    try:
        await config.mongo.async_db.key_event_log.drop_index("__kel_pkh")
    except Exception as exc:
        config.app_log.debug(
            "NodeKeyRotationManager: drop __kel_pkh (may already be gone): %s", exc
        )
    try:
        await config.mongo.async_db.key_event_log.create_index(
            [("public_key_hash", 1)], name="__kel_pkh"
        )
        config.app_log.warning(
            "NodeKeyRotationManager: repaired key_event_log.__kel_pkh "
            "(was unique; now non-unique so branch root + first advance can share Kp0)"
        )
    except Exception as exc:
        config.app_log.warning(
            "NodeKeyRotationManager: failed to recreate non-unique __kel_pkh: %s",
            exc,
        )


def _bip32_hardened_child(
    parent_priv: bytes, parent_chain_code: bytes, index: int
) -> dict:
    """HMAC-SHA512(key=chainCode, data=0x00||privKey||hardIndex_BE4)
    child_priv = (IL + parent_priv) mod CURVE_ORDER
    """
    hard_index = (0x80000000 + index) & 0xFFFFFFFF
    data = b"\x00" + parent_priv + struct.pack(">I", hard_index)
    I = _hmac.new(parent_chain_code, data, hashlib.sha512).digest()
    IL, IR = I[:32], I[32:]
    child_int = (
        int.from_bytes(IL, "big") + int.from_bytes(parent_priv, "big")
    ) % _CURVE_ORDER
    return {"private_key": child_int.to_bytes(32, "big"), "chain_code": IR}


def _derive_index(factor: str, level: int) -> int:
    """index = SHA256(factor + str(level)) mod 2147483647"""
    data = (factor + str(level)).encode("utf-8")
    h = int.from_bytes(hashlib.sha256(data).digest(), "big")
    return h % 2147483647


def derive_secure_path(
    priv_key_bytes: bytes, chain_code: bytes, second_factor: str
) -> dict:
    """Derive a key via 4 sequential hardened BIP32 children.

    Exact Python equivalent of deriveSecurePath() in key_rotation.html.
    Returns a dict with keys 'private_key' (bytes, 32) and 'chain_code' (bytes, 32).
    """
    cur = {"private_key": priv_key_bytes, "chain_code": chain_code}
    for level in range(4):
        idx = _derive_index(second_factor, level)
        cur = _bip32_hardened_child(cur["private_key"], cur["chain_code"], idx)
    return cur


# ---------------------------------------------------------------------------
# Config persistence helper
# ---------------------------------------------------------------------------


def _read_second_factor() -> str:
    """Resolve SECOND_FACTOR from file or env var.

    Priority: SECOND_FACTOR_FILE > SECOND_FACTOR env var.
    Returns an empty string if neither is set (caller decides how to handle it).
    """
    sf_file = os.environ.get("SECOND_FACTOR_FILE", "")
    if sf_file:
        try:
            with open(sf_file, "r") as _f:
                return _f.read().strip()
        except Exception:
            return ""
    return os.environ.get("SECOND_FACTOR", "")


# ---------------------------------------------------------------------------
# Node KEL lifecycle manager
# ---------------------------------------------------------------------------


def _branch_identity_fork_active(config) -> bool:
    try:
        latest = getattr(config, "LatestBlock", None)
        index = int(latest.block.index)
    except Exception:
        return False
    return index >= CHAIN.KEL_BRANCH_IDENTITY_FORK


async def _peer_identity_announcement_txn_id(config, username_signature: str) -> str:
    """Identity announcement txn id for a peer username_signature, or ""."""
    sig = (username_signature or "").strip()
    if not sig or sig.lower().startswith("livestream:"):
        return ""
    try:
        from yadacoin.core.identityannouncement import IdentityAnnouncement

        found = await IdentityAnnouncement.get_by_username_signature(
            sig, include_mempool=True, config=config
        )
    except Exception:
        return ""
    txn = (found or {}).get("txn") or {}
    return (txn.get("id") or "").strip()


def _doc_kel_field(doc, field: str) -> str:
    """Read a KEL scalar from a key_event_log row or its embedded txn."""
    if not isinstance(doc, dict):
        return ""
    value = document_kel_field(doc, field)
    if value:
        return value
    txn = doc.get("txn")
    if isinstance(txn, dict):
        return document_kel_field(txn, field) or ""
    return ""


class NodeKeyRotationManager:
    """Manages the mandatory KEL lifecycle for a running node.

    Usage in app.py:
        1. Call ``NodeKeyRotationManager.startup_check(config)`` (via run_sync)
           after Mongo is initialised.
        2. Register ``manager.background_kel_checker`` as a PeriodicCallback.
    """

    # How often (seconds) to poll for the inception being confirmed.
    POLL_INTERVAL_SECONDS = 30

    # Number of off-chain auth events before an on-chain re-anchor is queued.
    OFFCHAIN_ANCHOR_INTERVAL = 100

    def __init__(self, config):
        self.config = config
        self._inception_txn_id = None  # set by startup_check or _create_inception
        self._inception_complete = False  # True once inception is confirmed on-chain
        # {address: {"utxos": [...], "block_height": int, "block_hash": str}}
        self._kel_balance_cache: dict = {}
        # Serialize legacy sweeps so PeriodicCallback overlap cannot double-spend
        # the same UTXO into miner_transactions. Lazy: asyncio.Lock() requires a
        # current event loop on Python 3.9, and sync unit tests may construct the
        # manager after another AsyncTestCase closed the loop.
        self._legacy_sweep_lock = None
        # Cached after first derivation so background_kel_checker avoids repeating it
        self._k0: dict | None = None
        self._second_factor: str = ""
        self._pq_private_key = None
        self._pq_seed: bytes | None = None
        self._branch_pq_keys: dict[str, tuple] = {}
        self.pq_public_key: str = ""
        # Off-chain auth ratchet state.
        # _auth_ratchet_key: the last key written to key_event_log (init from K_n)
        self._auth_ratchet_key: dict | None = None  # {private_key, chain_code}
        self._auth_ratchet_pub: str = ""  # hex pub key of current ratchet tip
        self._auth_counter: int = 0  # off-chain events since last re-anchor
        # prev_public_key_hash for the next ratchet transaction (set when KEL is activated)
        self._auth_ratchet_prev_pkh: str = ""
        # Mutex ensuring advance_auth_ratchet is never entered concurrently.
        # Without this, two coroutines could both read self._auth_ratchet_key
        # before either writes the next key back, signing two different messages
        # with the same key.

        # Per-peer off-chain auth ratchet branches.
        #
        # Instead of a single global off-chain chain shared by every P2P peer
        # (which forces every handshake to replay/send the *entire* auth
        # history — including history that has nothing to do with the peer on
        # the other end of this specific connection — each peer relationship
        # gets its own independent branch, keyed by the peer's
        # ``username_signature`` (from their own K0/identity announcement).
        #
        # Branch root: Kp0 = derive_secure_path(K0, SECOND_FACTOR + peer_username_signature)
        #
        # Kp0 is deterministic and reproducible from K0 alone (no extra state
        # to persist beyond key_event_log), and is unique per peer since
        # username_signature is unique per identity.  The transition from K0
        # to Kp0 is recorded as an explicit signed KEL "bridge" entry — a
        # normal rotation transaction (public_key_hash=K0 address,
        # prerotated_key_hash=Kp0 address) signed by K0 — so any peer holding
        # our on-chain K0 (from our identity announcement) can verify the
        # branch is authorized by our real identity, without ever seeing the
        # off-chain history we use with anyone else.
        #
        # {peer_username_signature: {"ratchet_key", "ratchet_pub", "counter",
        #                             "prev_pkh", "branch_inception_public_key_hash",
        #                             "inception_public_key_hash", "epoch_len",
        #                             "branch_generation"}}
        self._peer_branches: dict = {}
        self._password_box_keys: dict = {}
        # Spam / growth monitor: recent advance timestamps per peer + last alert.
        # {peer_id: [unix_ts, ...]}  (trimmed to PEER_BRANCH_ADVANCE_WINDOW_S)
        self._peer_branch_advance_times: dict = {}
        self._peer_branch_last_alert: dict = {}
        self._peer_branch_monitor_stats: dict = {
            "advances_blocked": 0,
            "last_check": 0,
            "alerts": [],
        }
        self._peer_branch_doc_counts: dict = {}
        # Stash for the next mint after reroot_peer_branch (generation / link).
        self._peer_branch_next_generation: dict = {}
        self._peer_branch_supersedes: dict = {}

    # Max off-chain steps on one BranchAnnouncement root.  When exceeded we
    # mint a *new* on-chain BranchAnnouncement and abandon the old branch docs.
    PEER_BRANCH_EPOCH_STEPS = 100
    # Hard guards against buggy reconnect loops minting public keys forever.
    PEER_BRANCH_ADVANCE_WINDOW_S = 3600
    PEER_BRANCH_MAX_ADVANCES_PER_WINDOW = 120  # ~2/min sustained
    PEER_BRANCH_MAX_DOCS_PER_PEER = 400  # bridge + short epoch tail
    PEER_BRANCH_MAX_TOTAL_DOCS = 20000
    PEER_BRANCH_ALERT_COOLDOWN_S = 300

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    async def startup_check(self):
        """Run mandatory KEL startup checks.

        Called via ``IOLoop.run_sync`` from ``init_config_properties``.
        Exits the process with a fatal message if prerequisites are not met.
        """
        config = self.config
        config.kel_ready = False

        # 1. Require seed
        seed = getattr(config, "seed", "") or ""
        if not seed:
            _fatal(
                "\n"
                "═══════════════════════════════════════════════════════════════\n"
                "  FATAL: config.json is missing the 'seed' (BIP39 mnemonic).\n"
                "\n"
                "  Your node private key may have been compromised.\n"
                "  Please transfer ALL funds from address {} to a new wallet\n"
                "  before restarting, then add a 'seed' to config.json.\n"
                "═══════════════════════════════════════════════════════════════\n".format(
                    getattr(config, "address", "<unknown>")
                )
            )

        # 1b. Username is completed in the web setup flow, not at process start.
        username = getattr(config, "username", "") or ""
        if not username.strip():
            config.app_log.warning(
                "NodeKeyRotationManager: username is not set. "
                "Staying on the web setup flow."
            )
            return

        # 2. Require SECOND_FACTOR — via env var or file path
        #
        # Priority:
        #   1. SECOND_FACTOR_FILE  — path to a file containing the secret
        #                            (Docker secrets, Kubernetes, systemd credentials)
        #   2. SECOND_FACTOR       — plain environment variable
        #
        second_factor = ""
        sf_file = os.environ.get("SECOND_FACTOR_FILE", "")
        if sf_file:
            try:
                with open(sf_file, "r") as _f:
                    second_factor = _f.read().strip()
            except Exception as exc:
                _fatal(
                    "\n"
                    "═══════════════════════════════════════════════════════════════\n"
                    "  FATAL: could not read SECOND_FACTOR_FILE '{}':\n"
                    "  {}\n"
                    "═══════════════════════════════════════════════════════════════\n".format(
                        sf_file, exc
                    )
                )
        else:
            second_factor = os.environ.get("SECOND_FACTOR", "")

        if not second_factor:
            config.app_log.warning(
                "NodeKeyRotationManager: second factor is not set. "
                "Staying on the web setup flow."
            )
            return

        # 3. Derive K0 — inception signing key
        try:
            from bip32utils import BIP32Key
            from mnemonic import Mnemonic

            mn = Mnemonic("english")
            entropy = mn.to_entropy(seed)
            bip32_root = BIP32Key.fromEntropy(entropy)
            root_priv = bip32_root.PrivateKey()
            root_cc = bip32_root.ChainCode()
        except Exception as exc:
            _fatal("FATAL: could not derive root BIP32 key from seed: {}".format(exc))

        k0 = derive_secure_path(root_priv, root_cc, second_factor)
        k0_priv_obj = _CoincurvePrivateKey(k0["private_key"])
        k0_pub_bytes = k0_priv_obj.public_key.format(compressed=True)
        k0_pub_hex = k0_pub_bytes.hex()

        # Cache for reuse in background_kel_checker
        self._k0 = k0
        self._second_factor = second_factor

        # Post-quantum identity: derive the node's ML-DSA-65 keypair from the
        # same secrets (seed + SECOND_FACTOR) so no extra backup is needed.
        # The public key is published in key_event_log entries; private key
        # never leaves this process.
        try:
            from yadacoin.core import pqcrypto

            _pq_active = self._pq_protocol_active()
            if pqcrypto.mldsa_available():  # pragma: no cover - live node startup
                _pq_seed = pqcrypto.pq_seed_from_material(seed, second_factor)
                _pq_priv, _pq_pub = pqcrypto.pq_keypair_from_seed(_pq_seed)
                self._pq_seed = _pq_seed
                self._pq_private_key = _pq_priv
                self.pq_public_key = _pq_pub.hex()
                config.pq_public_key = self.pq_public_key
                if _pq_active:
                    pqcrypto.register_node_pq_key(_pq_priv, _pq_pub)
                    config.app_log.info(
                        "NodeKeyRotationManager: ML-DSA-65 post-quantum protocol active "
                        "(pub %s…).",
                        self.pq_public_key[:16],
                    )
                else:
                    config.app_log.info(
                        "NodeKeyRotationManager: ML-DSA-65 identity derived; "
                        "legacy compatibility remains until PQ_COMMITMENT_FORK."
                    )
            else:  # pragma: no cover - live node startup fallback
                self._pq_private_key = None
                self._pq_seed = None
                self.pq_public_key = ""
                try:
                    _fork_configured = int(CHAIN.KEL_MULTI_ROTATION_FORK) < int(
                        CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK
                    )
                except Exception:
                    _fork_configured = True
                if self._pq_commitments_active() or _fork_configured:
                    _fatal(
                        "FATAL: the v8/PQ fork is configured for this network, but "
                        "this OpenSSL build does not support ML-DSA. Upgrade OpenSSL "
                        "or the active cryptography package before starting the node."
                    )
                config.app_log.warning(
                    "NodeKeyRotationManager: ML-DSA not supported by this OpenSSL "
                    "build; remaining legacy-compatible until PQ activation."
                )
        except Exception as exc:  # pragma: no cover - live node startup fallback
            self._pq_private_key = None
            self._pq_seed = None
            self.pq_public_key = ""
            try:
                _fork_configured = int(CHAIN.KEL_MULTI_ROTATION_FORK) < int(
                    CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK
                )
            except Exception:
                _fork_configured = True
            if self._pq_protocol_active() or _fork_configured:
                _fatal(
                    f"FATAL: v8/PQ fork is configured but ML-DSA derivation failed: {exc}"
                )
            config.app_log.error(
                "NodeKeyRotationManager: ML-DSA key derivation failed (%s); "
                "continuing with secp256k1 signatures only.",
                exc,
            )

        # 3b. If a username-based identity announcement already exists on-chain,
        #     verify its public_key matches K0.  A mismatch means the
        #     seed/SECOND_FACTOR combination does not belong to this node.
        existing_identity = None
        username = getattr(config, "username", "") or ""
        if username.strip():
            from yadacoin.core.identityannouncement import IdentityAnnouncement

            existing_identity = await IdentityAnnouncement.get_by_username(
                username, include_mempool=True
            )
            if existing_identity and existing_identity.get("public_key") != k0_pub_hex:
                _fatal(
                    "\n"
                    "═══════════════════════════════════════════════════════════════\n"
                    "  FATAL: on-chain identity for username '{}' has\n"
                    "  public_key {} but derived K0 is {}.\n"
                    "\n"
                    "  The seed + SECOND_FACTOR combination does not match\n"
                    "  the on-chain identity announcement.  Verify your\n"
                    "  credentials or re-initialise.\n"
                    "═══════════════════════════════════════════════════════════════\n".format(
                        username, existing_identity["public_key"], k0_pub_hex
                    )
                )
            elif existing_identity:
                config.app_log.info(
                    "NodeKeyRotationManager: on-chain identity for '%s' verified (K0=%s).",
                    username,
                    k0_pub_hex,
                )

        # 4. Check for an existing KEL inception (on-chain or mempool)
        from yadacoin.core.keyeventlog import KeyEventLog

        try:
            inception = await KeyEventLog.get_inception(k0_pub_hex)
            latest = (
                await KeyEventLog.get_latest(k0_pub_hex)
                if inception is not None
                else None
            )
        except Exception as exc:
            config.app_log.error("NodeKeyRotationManager: error checking KEL: %s", exc)
            inception = None
            latest = None

        if inception is None and existing_identity and existing_identity.get("txn"):
            from yadacoin.core.transaction import Transaction

            try:
                inception = Transaction.from_dict(existing_identity["txn"])
                config.app_log.info(
                    "NodeKeyRotationManager: using existing identity announcement as inception "
                    "(get_inception miss, username=%s).",
                    username,
                )
            except Exception as exc:
                config.app_log.error(
                    "NodeKeyRotationManager: could not load existing identity txn: %s",
                    exc,
                )

        if inception is not None:
            self.config.inception = inception
            depth = (latest.counter + 1) if latest is not None else 1
            latest_pkh = (
                latest.public_key_hash
                if latest is not None
                else inception.public_key_hash
            )
            config.app_log.info(
                "NodeKeyRotationManager: KEL inception found (depth=%d, inception_id=%s)",
                depth,
                inception.transaction_signature,
            )
            self._inception_txn_id = inception.transaction_signature

            self.config.username = inception.relationship.username
            # Always align to derived K0 (not BIP32 master). Master pubkey +
            # K0 username_signature is the usual cause of
            # "invalid peer identity signature" on /websocket.
            try:
                import base64 as _b64

                k0_pub = k0_pub_hex
                self.config.public_key = k0_pub
                k0_addr = str(P2PKHBitcoinAddress.from_pubkey(k0_pub_bytes))
                self.config.address = k0_addr
                usig = getattr(inception.relationship, "username_signature", None) or ""
                uname = (self.config.username or "").strip()
                ok = False
                if usig and uname:
                    try:
                        from coincurve import verify_signature as _vs

                        ok = bool(
                            _vs(
                                _b64.b64decode(usig),
                                uname.encode("utf-8"),
                                bytes.fromhex(k0_pub),
                            )
                        )
                    except Exception:
                        ok = False
                if ok:
                    self.config.username_signature = usig
                else:
                    # Re-sign with K0 so get_identity / WS clients always verify
                    self.config.username_signature = _b64.b64encode(
                        _CoincurvePrivateKey(k0["private_key"]).sign(
                            uname.encode("utf-8")
                        )
                    ).decode("utf-8")
                    config.app_log.warning(
                        "NodeKeyRotationManager: realigned username_signature to K0 "
                        "(was not valid for derived K0 public key)"
                    )
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: could not align identity to K0: %s",
                    exc,
                )
                self.config.username_signature = (
                    getattr(inception.relationship, "username_signature", None)
                    or self.config.username_signature
                )

            # If already on-chain, finalise immediately
            inception_onchain = not getattr(inception, "mempool", False)
            if inception_onchain:
                await self._try_finalise(depth, latest_pkh, k0, second_factor)
            else:
                # Inception is mempool-only; derive K_n from depth-0 so
                # the node can start signing with it immediately.
                self._update_active_kel_key(depth, latest_pkh, k0, second_factor)
        else:
            config.app_log.warning(
                "NodeKeyRotationManager: no KEL inception found for derived key %s; "
                "creating inception transaction automatically.",
                k0_pub_hex,
            )
            inception = await self._create_inception(k0, second_factor, k0_pub_hex)
            self.config.inception = inception

        config.kel_ready = bool(
            self._k0
            and self._second_factor
            and getattr(config, "kel_anchor_private_key", None)
            and getattr(config, "kel_anchor_public_key", None)
            and getattr(config, "kel_anchor_chain_code", None)
        )

    async def background_kel_checker(self):
        """Periodic callback: poll for inception on-chain and finalise config."""
        config = self.config
        k0 = self._k0
        second_factor = self._second_factor
        if not k0 or not second_factor:
            return  # startup_check hasn't run yet

        k0_pub_hex = (
            _CoincurvePrivateKey(k0["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )

        from yadacoin.core.keyeventlog import KeyEventLog

        if not self._inception_complete:
            # Still waiting for inception to confirm on-chain
            try:
                latest = await KeyEventLog.get_latest(k0_pub_hex, onchain_only=True)
            except Exception as exc:
                config.app_log.debug(
                    "NodeKeyRotationManager: checker KEL error: %s", exc
                )
                return

            if latest is None:
                return  # inception not yet mined

            await self._try_finalise(
                latest.counter + 1, latest.public_key_hash, k0, second_factor
            )
            await self._check_and_sweep_legacy_funds(latest)
        else:
            # Inception confirmed — skip the expensive KEL build;
            # only check for legacy funds to sweep.
            try:
                latest = await KeyEventLog.get_latest(k0_pub_hex, onchain_only=True)
            except Exception as exc:
                config.app_log.debug(
                    "NodeKeyRotationManager: checker KEL error: %s", exc
                )
                return
            if latest is not None:
                await self._check_and_sweep_legacy_funds(latest)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Off-chain auth ratchet
    # ------------------------------------------------------------------

    async def _ensure_ratchet_ready(self):
        """Verify prerequisites and initialise the ratchet from the on-chain
        anchor + key_event_log tip if not yet set.

        Called once on the first call to either ``advance_auth_ratchet`` or
        ``advance_block_ratchet``.

        Returns (second_factor, prev_key dict, prev_pub_hex, prev_address).
        """
        config = self.config

        kel_priv = getattr(config, "kel_anchor_private_key", None)
        kel_pub = getattr(config, "kel_anchor_public_key", None)
        if not kel_priv or not kel_pub:
            _fatal(
                "\n"
                "═══════════════════════════════════════════════════════════════\n"
                "  FATAL: KEL signing key is not yet active.\n"
                "  The node cannot authenticate P2P connections without a KEL\n"
                "  inception confirmed on-chain or in the mempool.\n"
                "  Wait for startup_check to complete before connections are\n"
                "  accepted, or ensure SECOND_FACTOR is set correctly.\n"
                "═══════════════════════════════════════════════════════════════\n"
            )

        second_factor = self._second_factor or _read_second_factor()
        if not second_factor:
            _fatal(
                "\n"
                "═══════════════════════════════════════════════════════════════\n"
                "  FATAL: SECOND_FACTOR is required for P2P authentication but\n"
                "  is no longer available (was it unset after startup?).\n"
                "\n"
                "  Set SECOND_FACTOR or SECOND_FACTOR_FILE and restart.\n"
                "═══════════════════════════════════════════════════════════════\n"
            )

        if self._auth_ratchet_key is None:
            kel_cc = getattr(config, "kel_anchor_chain_code", None)
            if kel_cc:
                _base_ratchet = {
                    "private_key": bytes.fromhex(kel_priv),
                    "chain_code": bytes.fromhex(kel_cc),
                }
            else:
                _fatal(
                    "\n"
                    "═══════════════════════════════════════════════════════════\n"
                    "  FATAL: kel_anchor_chain_code missing. Cannot initialise ratchet.\n"
                    "═══════════════════════════════════════════════════════════\n"
                )
            _k0_pub_hex = (
                (
                    _CoincurvePrivateKey(self._k0["private_key"])
                    .public_key.format(compressed=True)
                    .hex()
                )
                if self._k0
                else kel_pub
            )
            _tip = await config.mongo.async_db.key_event_log.find_one(
                {"anchor_public_key": _k0_pub_hex},
                sort=[("counter", -1)],
            )
            _tip_counter = _tip.get("counter", 0) if _tip else 0
            _tip_pkh = _tip.get("public_key_hash", "") if _tip else ""
            _cur = _base_ratchet
            for _ in range(_tip_counter):
                _cur = derive_secure_path(
                    _cur["private_key"], _cur["chain_code"], second_factor
                )
            self._auth_ratchet_key = _cur
            self._auth_ratchet_pub = (
                kel_pub
                if not _tip_counter
                else (
                    _CoincurvePrivateKey(_cur["private_key"])
                    .public_key.format(compressed=True)
                    .hex()
                )
            )
            self._auth_counter = _tip_counter
            self._auth_ratchet_prev_pkh = _tip_pkh

        prev_key = self._auth_ratchet_key
        prev_pub_hex = self._auth_ratchet_pub
        prev_priv_obj = _CoincurvePrivateKey(prev_key["private_key"])
        prev_pub_bytes = prev_priv_obj.public_key.format(compressed=True)
        prev_address = str(P2PKHBitcoinAddress.from_pubkey(prev_pub_bytes))

        return second_factor, prev_key, prev_pub_hex, prev_address

    async def advance_auth_ratchet(self):
        """Advance the off-chain signing ratchet by one step for P2P
        authentication and return
        ``(current_priv_hex, current_pub_hex, next_priv_hex, next_pub_hex, twice_prerotated_key_hash)``.

        The caller must produce TWO signatures for authentication:
          1. current key signs the challenge  — proves possession of K_{n+i}
          2. next key signs the challenge     — proves knowledge of K_{n+i+1}

        An attacker who steals only K_{n+i} cannot produce the confirming
        signature without the SECOND_FACTOR needed to derive K_{n+i+1}.

        Each step:
        1. Derives K_{n+i+1} from K_{n+i} via ``derive_secure_path``
        2. Creates a zero-value KEL rotation transaction, stores it in
           ``key_event_log`` (off-chain record).  These are NOT mined;
           branch announcements place their own mempool KEL entries, and
           block generation parents coinbase off the live tip.
        3. Increments the counter.
        """
        config = self.config
        (
            second_factor,
            prev_key,
            prev_pub_hex,
            prev_address,
        ) = await self._ensure_ratchet_ready()

        next_key = derive_secure_path(
            prev_key["private_key"], prev_key["chain_code"], second_factor
        )
        next_priv_obj = _CoincurvePrivateKey(next_key["private_key"])
        next_pub_hex = next_priv_obj.public_key.format(compressed=True).hex()
        next_pub_bytes = next_priv_obj.public_key.format(compressed=True)
        next_address = str(P2PKHBitcoinAddress.from_pubkey(next_pub_bytes))

        two_ahead = derive_secure_path(
            next_key["private_key"], next_key["chain_code"], second_factor
        )
        two_ahead_pub = _CoincurvePrivateKey(
            two_ahead["private_key"]
        ).public_key.format(compressed=True)
        two_ahead_address = str(P2PKHBitcoinAddress.from_pubkey(two_ahead_pub))

        from yadacoin.core.transaction import Transaction

        anchor_pub = (
            (
                _CoincurvePrivateKey(self._k0["private_key"])
                .public_key.format(compressed=True)
                .hex()
            )
            if self._k0
            else (getattr(config, "kel_anchor_public_key", None) or prev_pub_hex)
        )

        ratchet_txn = Transaction(
            txn_time=int(time.time()),
            public_key=prev_pub_hex,
            outputs=[{"to": next_address, "value": 0.0}],
            inputs=[],
            fee=0.0,
            masternode_fee=0.0,
            version=7,
            prerotated_key_hash=next_address,
            twice_prerotated_key_hash=two_ahead_address,
            public_key_hash=prev_address,
            prev_public_key_hash=self._auth_ratchet_prev_pkh or "",
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
        )
        # Self-sign the rotation with the key it rotates *from* — without
        # this, txn.hash stays "" and any peer that receives this entry in a
        # ratchet_chain fails verify() (verify_hash != self.hash) on every
        # single off-chain entry, which is fatal in _process_ratchet_auth.
        ratchet_txn.hash = await ratchet_txn.generate_hash()
        ratchet_txn.transaction_signature = NodeKeyRotationManager._sign(
            prev_key["private_key"].hex(),
            ratchet_txn.hash,
            pq_keypair=False,
        )

        self._auth_counter += 1

        try:
            await config.mongo.async_db.key_event_log.replace_one(
                {"public_key_hash": prev_address},
                {
                    "counter": self._auth_counter,
                    "anchor_public_key": anchor_pub,
                    "id": ratchet_txn.transaction_signature,
                    "public_key": prev_pub_hex,
                    "public_key_hash": prev_address,
                    "prerotated_key_hash": next_address,
                    "txn": ratchet_txn.to_dict(),
                    "pq_public_key": (
                        getattr(self, "pq_public_key", "")
                        if self._pq_commitments_active()
                        else ""
                    ),
                    "pq_commitment_verified": bool(
                        self._pq_commitments_active()
                        and getattr(self, "pq_public_key", "")
                    ),
                    "timestamp": time.time(),
                },
                upsert=True,
            )
        except Exception as exc:
            config.app_log.debug(
                "NodeKeyRotationManager: key_event_log write error: %s", exc
            )

        self._auth_ratchet_key = next_key
        self._auth_ratchet_pub = next_pub_hex
        self._auth_ratchet_prev_pkh = prev_address

        return (
            prev_key["private_key"].hex(),
            prev_pub_hex,
            next_key["private_key"].hex(),
            next_pub_hex,
            two_ahead_address,
        )

    # ------------------------------------------------------------------
    # Per-peer off-chain auth ratchet branches
    # ------------------------------------------------------------------

    def _pq_commitments_active(self) -> bool:
        override = getattr(self.config, "pq_commitments_active", None)
        if isinstance(override, bool):
            return override
        if os.environ.get("YADACOIN_PQ_COMMITMENTS", "").strip() == "1":
            return True
        latest = getattr(self.config, "LatestBlock", None)
        try:
            height = int(getattr(getattr(latest, "block", None), "index", 0) or 0)
        except (TypeError, ValueError):
            height = 0
        return height >= CHAIN.PQ_COMMITMENT_FORK

    def _pq_protocol_active(self) -> bool:
        return self._pq_commitments_active() or self._pq_signatures_active()

    def _pq_signatures_active(self) -> bool:
        override = getattr(self.config, "pq_signatures_active", None)
        if isinstance(override, bool):
            return override
        if os.environ.get("YADACOIN_PQ_SIGNATURES", "").strip() == "1":
            return True
        latest = getattr(self.config, "LatestBlock", None)
        try:
            height = int(getattr(getattr(latest, "block", None), "index", 0) or 0)
        except (TypeError, ValueError):
            height = 0
        return height >= CHAIN.PQ_SIGNATURE_FORK

    def _pq_migration_key(self):
        """Return this node's PQ commitment when explicitly migrating."""
        if os.environ.get("YADACOIN_PQ_ENROLL", "").strip().lower() not in (
            "1",
            "true",
            "yes",
        ):
            return ""
        if not self._pq_commitments_active():
            _fatal(
                "FATAL: YADACOIN_PQ_ENROLL=1 before PQ_COMMITMENT_FORK. "
                "Upgrade the network through the commitment fork before enrolling."
            )
        if not self.pq_public_key:
            _fatal(
                "FATAL: YADACOIN_PQ_ENROLL=1 but no ML-DSA key is available. "
                "Upgrade the node/OpenSSL before enrolling."
            )
        return self.pq_public_key

    def _pq_migration_keypair(self):
        key = self._pq_migration_key()
        if not key or not self._pq_private_key:
            return False
        return self._pq_private_key, bytes.fromhex(key)

    def node_pq_keypair(self):
        """Return the node's derived ML-DSA keypair even before activation.

        Producers need it when constructing the first v8 block; registering the
        process-wide signing key still waits for ``_pq_protocol_active`` so v7
        signatures cannot accidentally become hybrid early.
        """
        if self._pq_private_key is None or not self.pq_public_key:
            return None
        return self._pq_private_key, bytes.fromhex(self.pq_public_key)

    def _main_pq_keypair_for_signing(self):
        if not self._pq_protocol_active():
            return False
        from yadacoin.core import pqcrypto

        pair = pqcrypto.node_pq_keypair()
        return pair if pair is not None else False

    def _branch_pq_keypair_for_signing(self, peer_username_signature: str):
        if not self._pq_commitments_active():
            return False
        pair = self._branch_pq_keypair(peer_username_signature)
        return pair if pair is not None else False

    def peer_branch_factor(self, peer_username_signature: str) -> str:
        """Return the per-peer derivation factor: SECOND_FACTOR + the peer's
        username_signature (unique per remote identity, taken from their own
        K0/identity announcement)."""
        second_factor = self._second_factor or _read_second_factor()
        return second_factor + (peer_username_signature or "")

    def pq_kel_keys_at(self, rotation_index: int, count: int = 3):
        """Return PQ KEL keys for the shared secp rotation counter.

        The same counter indexes both paths: secp rotation ``N`` and PQ KEL
        keys ``N .. N+count-1``.  Earlier PQ rotations need not exist; the
        transition entry commits this slice and the first v8 entry uses index
        ``N``.
        """
        if not self._pq_seed or rotation_index < 0 or count < 1:
            return []
        from yadacoin.core.pqkeychain import pq_kel_key

        return [
            pq_kel_key(
                self._pq_seed,
                self._second_factor or "",
                rotation_index + offset,
            )
            for offset in range(count)
        ]

    def _v8_kel_height_active(self) -> bool:
        try:
            index = int(
                getattr(getattr(self.config.LatestBlock, "block", None), "index", 0)
                or 0
            )
        except (TypeError, ValueError):
            return False
        return CHAIN.multi_rotation_fork_active(index)

    def pq_kel_keys_for_branch(
        self, peer_username_signature: str, rotation_index: int, count: int = 3
    ):
        """Branch-scoped parallel PQ keys at the shared rotation counter."""
        if not self._pq_seed or not peer_username_signature:
            return []
        from yadacoin.core.pqkeychain import pq_kel_key

        seed_material = (
            bytes(self._pq_seed) + b":branch:" + peer_username_signature.encode("utf-8")
        )
        return [
            pq_kel_key(
                seed_material,
                self._second_factor or "",
                rotation_index + offset,
            )
            for offset in range(count)
        ]

    async def build_v8_kel_rotation(
        self,
        *,
        secp_private_hex,
        secp_public_hex,
        secp_address,
        next_secp_private_hex,
        next_secp_public_hex,
        next_secp_address,
        prev_public_key_hash,
        inception_public_key_hash,
        rotation_index,
        outputs=None,
        relationship="",
        relationship_hash="",
        branch_peer="",
    ):
        """Build the height-gated secp transition plus its v8 PQ successor.

        The transition is a v7 secp transaction committing PQ(N)/PQ(N+1).
        The successor is v8 ML-DSA signed by PQ(N) and commits PQ(N+1)/PQ(N+2).
        No earlier PQ rotations are required.
        """
        if not self._v8_kel_height_active():
            raise RuntimeError("v8 KEL rotations require the activation fork")
        from yadacoin.core import pqcrypto as _pqc
        from yadacoin.core.dualrotation import KELRotationElement
        from yadacoin.core.transaction import Output, Transaction

        pq_keys = (
            self.pq_kel_keys_for_branch(branch_peer, rotation_index, 4)
            if branch_peer
            else self.pq_kel_keys_at(rotation_index, 4)
        )
        if len(pq_keys) < 4:
            raise RuntimeError("PQ KEL key derivation is unavailable")
        p0, p1, p2, p3 = pq_keys

        # Final secp pair.  U commits the last secp hop plus PQ(N) as its
        # twice-prerotated value; C is the confirming secp hop that commits
        # PQ(N) as next and PQ(N+1) as twice.  The v8 successor then starts
        # from PQ(N), so no earlier PQ rotations are consumed.
        unconfirmed = Transaction(
            txn_time=int(time.time()),
            version=7,
            public_key=secp_public_hex,
            public_key_hash=secp_address,
            prerotated_key_hash=next_secp_address,
            twice_prerotated_key_hash=p0[2],
            prev_public_key_hash=prev_public_key_hash,
            inception_public_key_hash=inception_public_key_hash,
            inputs=[],
            outputs=[
                Output(item["to"], float(item.get("value", 0.0)))
                for item in (outputs or [])
            ],
            relationship=relationship,
            relationship_hash=relationship_hash,
            counter=int(rotation_index),
        )
        unconfirmed.hash = await unconfirmed.generate_hash()
        unconfirmed.transaction_signature = self._sign(
            secp_private_hex, unconfirmed.hash
        )

        confirming = Transaction(
            txn_time=int(time.time()),
            version=7,
            public_key=next_secp_public_hex,
            public_key_hash=next_secp_address,
            prerotated_key_hash=p0[2],
            twice_prerotated_key_hash=p1[2],
            prev_public_key_hash=secp_address,
            inception_public_key_hash=inception_public_key_hash,
            inputs=[],
            outputs=[Output(p0[2], 0.0)],
            counter=int(rotation_index) + 1,
        )
        confirming.hash = await confirming.generate_hash()
        confirming.transaction_signature = self._sign(
            next_secp_private_hex, confirming.hash
        )

        rotations = [
            KELRotationElement(
                public_key_hash=p0[2],
                prerotated_key_hash=p1[2],
                twice_prerotated_key_hash=p2[2],
                prev_public_key_hash=next_secp_address,
            ),
            KELRotationElement(
                public_key_hash=p1[2],
                prerotated_key_hash=p2[2],
                twice_prerotated_key_hash=p3[2],
                public_key=p1[1].hex(),
                prev_public_key_hash=p0[2],
            ),
        ]
        successor = Transaction(
            txn_time=int(time.time()),
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=p0[1].hex(),
            pq_public_key=p0[1].hex(),
            inception_public_key_hash=inception_public_key_hash,
            inputs=[],
            outputs=[Output(p1[2], 0.0)],
            rotations=rotations,
            counter=int(rotation_index) + 2,
        )
        successor.hash = await successor.generate_hash()
        successor.transaction_signature = _pqc.mldsa_sign(
            successor.hash.encode("utf-8"), p0[0]
        )
        rotations[1].signature = _pqc.mldsa_sign(successor.hash.encode("utf-8"), p1[0])
        return {
            "scheme": "mldsa65",
            "rotation_index": int(rotation_index),
            "pq_keys": pq_keys,
            "transition": unconfirmed,
            "confirming": confirming,
            "successor": successor,
            "outputs": outputs or [],
        }

    async def advance_auth_ratchet_v8(self):
        """Height-gated PQ version of :meth:`advance_auth_ratchet`.

        It consumes the current secp tip, emits the final v7 U/C pair, and
        returns the fused v8 successor.  The successor is the PQ signer for
        subsequent handshakes; no earlier PQ rotation is required.
        """
        if not self._v8_kel_height_active():
            raise RuntimeError("v8 auth ratchet requires the activation fork")
        (
            second_factor,
            prev_key,
            prev_pub_hex,
            prev_address,
        ) = await self._ensure_ratchet_ready()
        next_key = derive_secure_path(
            prev_key["private_key"], prev_key["chain_code"], second_factor
        )
        two_ahead = derive_secure_path(
            next_key["private_key"], next_key["chain_code"], second_factor
        )
        next_priv_obj = _CoincurvePrivateKey(next_key["private_key"])
        next_pub_hex = next_priv_obj.public_key.format(compressed=True).hex()
        next_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                next_priv_obj.public_key.format(compressed=True)
            )
        )
        two_ahead_priv_obj = _CoincurvePrivateKey(two_ahead["private_key"])
        two_ahead_pub_hex = two_ahead_priv_obj.public_key.format(compressed=True).hex()
        two_ahead_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                two_ahead_priv_obj.public_key.format(compressed=True)
            )
        )
        if self._k0:
            anchor_pub = (
                _CoincurvePrivateKey(self._k0["private_key"])
                .public_key.format(compressed=True)
                .hex()
            )
            inception = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(anchor_pub)))
        else:
            inception = getattr(self.config, "kel_anchor_address", None) or prev_address
        rotation_index = int(self._auth_counter) + 1
        result = await self.build_v8_kel_rotation(
            secp_private_hex=next_key["private_key"].hex(),
            secp_public_hex=next_pub_hex,
            secp_address=next_address,
            next_secp_private_hex=two_ahead["private_key"].hex(),
            next_secp_public_hex=two_ahead_pub_hex,
            next_secp_address=two_ahead_address,
            prev_public_key_hash=prev_address,
            inception_public_key_hash=inception,
            rotation_index=rotation_index,
        )
        self._auth_counter += 3
        self._pq_kel_index = rotation_index
        return result

    def _branch_pq_keypair(self, peer_username_signature: str):
        """Return the stable, per-peer ML-DSA keypair for this branch.

        Branch PQ keys are derived from the node ML-DSA seed and the public
        peer identity string.  They are unlinkable from the node's main PQ
        identity and from other peer branches, while remaining reproducible on
        restart.
        """
        if not peer_username_signature:
            return None
        cached = self._branch_pq_keys.get(peer_username_signature)
        if cached is not None:
            return cached
        if not self._pq_seed:
            return None
        from yadacoin.core import pqcrypto

        pair = pqcrypto.branch_pq_keypair_from_seed(
            self._pq_seed, b"branch:" + peer_username_signature.encode("utf-8")
        )
        self._branch_pq_keys[peer_username_signature] = pair
        return pair

    @staticmethod
    def _branch_pq_public_key(pair) -> str:
        if not pair:
            return ""
        return pair[1].hex()

    async def _resolve_latest_kel_anchor(self):
        """Return ``({"private_key","chain_code"}, depth)`` for the most
        recent on-chain OR mempool KEL entry for our own identity (K0).

        Freshly resolved from the actual KEL every call — *not* the
        ``config.kel_anchor_*`` snapshot, which is only ever refreshed at
        startup/inception-confirmation and otherwise goes stale as later
        on-chain re-anchors get mined during a long-running process.  New
        peer branches must always root at our truly current position.
        ``depth`` is the number of derivation steps from K0 (i.e. the KEL
        length), recorded on the bridge entry so a *resumed* branch can
        reproduce this exact same root later without depending on whatever
        the "latest" anchor happens to be at resume time.
        """
        if not self._k0:
            return None, 0
        second_factor = self._second_factor or _read_second_factor()
        if not second_factor:
            return None, 0

        k0_pub_hex = (
            _CoincurvePrivateKey(self._k0["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )

        from yadacoin.core.keyeventlog import KeyEventLog

        try:
            latest = await KeyEventLog.get_latest(k0_pub_hex, onchain_only=False)
        except Exception as exc:
            self.config.app_log.debug(
                "NodeKeyRotationManager: latest KEL anchor lookup error: %s", exc
            )
            latest = None

        cur = self._k0
        depth = 0
        target = (
            getattr(latest, "prerotated_key_hash", None) if latest is not None else None
        )
        if isinstance(target, str) and target:
            while True:
                cur = derive_secure_path(
                    cur["private_key"], cur["chain_code"], second_factor
                )
                depth += 1
                cur_addr = str(
                    P2PKHBitcoinAddress.from_pubkey(
                        _CoincurvePrivateKey(cur["private_key"]).public_key.format(
                            compressed=True
                        )
                    )
                )
                if cur_addr == target:
                    break
                if depth >= DERIVE_TIP_SIGNER_MAX_STEPS:
                    raise KelMiningRatchetNotReady(
                        "cannot derive KEL anchor for tip prerotated={} "
                        "after {} steps".format(target, depth)
                    )
        else:
            depth = (latest.counter + 1) if latest is not None else 0
            for _ in range(depth):
                cur = derive_secure_path(
                    cur["private_key"], cur["chain_code"], second_factor
                )
        return cur, depth

    async def _active_peer_branch_bridge(self, identity_announcement: str):
        """Active (non-superseded) counter-0 bridge for *identity_announcement*."""
        if not identity_announcement:
            return None
        return await self.config.mongo.async_db.key_event_log.find_one(
            {
                "branch_peer": identity_announcement,
                "counter": 0,
                "superseded": {"$ne": True},
            },
            sort=[("branch_generation", -1), ("timestamp", -1)],
        )

    async def peer_branch_inception_public_key_hash(
        self, identity_announcement: str
    ) -> str:
        """Return addr(Kp0) for *peer_username_signature*, if a branch has
        already been established — read-only, never mints.  Checks the
        in-memory cache first, then the persistent ``branch_peer`` marker in
        ``key_event_log``.  Returns "" if this peer has no branch yet.

        ``branch_inception_public_key_hash`` is the P2PKH of the first public
        branch signer (Kp0), not the full public key.
        """
        cached = self._peer_branches.get(identity_announcement)
        if cached:
            return cached.get("branch_inception_public_key_hash") or ""
        if not identity_announcement:
            return ""
        bridge = await self._active_peer_branch_bridge(identity_announcement)
        if not bridge:
            return ""
        # Prefer new field; fall back to legacy full-pubkey anchor via pkh on doc
        return (
            bridge.get("branch_inception_public_key_hash")
            or _doc_kel_field(bridge, "public_key_hash")
            or ""
        )

    async def peer_branch_contains_pkh(
        self, branch_inception_pkh: str, pkh: str
    ) -> bool:
        """True if *pkh* appears on the active epoch of *branch_inception_pkh*."""
        if not branch_inception_pkh or not pkh:
            return False
        doc = await self.config.mongo.async_db.key_event_log.find_one(
            {
                "branch_inception_public_key_hash": branch_inception_pkh,
                "superseded": {"$ne": True},
                "$or": [
                    {"public_key_hash": pkh},
                    {"prerotated_key_hash": pkh},
                    {"txn.public_key_hash": pkh},
                    {"txn.prerotated_key_hash": pkh},
                ],
            },
            projection={"_id": 1},
        )
        return bool(doc)

    async def peer_branch_wire_bundle(self, identity_announcement: str) -> dict:
        """Handshake payload for our branch to *identity_announcement*.

        Includes on-chain BranchAnnouncement pair + bridge so a peer still on
        an old epoch can switch roots without waiting for block sync alone.
        """
        out = {
            "branch_inception_pkh": "",
            "branch_generation": 0,
            "supersedes_branch_inception_pkh": "",
            "announcement_txn": None,
            "confirming_txn": None,
            "bridge_txn": None,
        }
        if not identity_announcement:
            return out
        cached = self._peer_branches.get(identity_announcement) or {}
        bridge = await self._active_peer_branch_bridge(identity_announcement)
        if not bridge:
            inception = cached.get("branch_inception_public_key_hash") or ""
            out["branch_inception_pkh"] = inception
            return out
        out["branch_inception_pkh"] = (
            bridge.get("branch_inception_public_key_hash")
            or _doc_kel_field(bridge, "public_key_hash")
            or cached.get("branch_inception_public_key_hash")
            or ""
        )
        try:
            out["branch_generation"] = int(bridge.get("branch_generation") or 0)
        except (TypeError, ValueError):
            out["branch_generation"] = 0
        out["supersedes_branch_inception_pkh"] = (
            bridge.get("supersedes_branch_inception_pkh") or ""
        )
        out["announcement_txn"] = bridge.get("announcement_txn")
        out["confirming_txn"] = bridge.get("confirming_txn")
        out["bridge_txn"] = bridge.get("txn")
        return out

    async def _supersede_peer_branch(
        self, identity_announcement: str, old_inception_pkh: str
    ) -> None:
        """Mark *old_inception_pkh* inactive and drop its off-chain advances."""
        config = self.config
        if old_inception_pkh:
            try:
                await config.mongo.async_db.key_event_log.delete_many(
                    {
                        "branch_inception_public_key_hash": old_inception_pkh,
                        "counter": {"$gt": 0},
                    }
                )
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: reroot GC delete error " "(branch=%s): %s",
                    old_inception_pkh,
                    exc,
                )
            try:
                await config.mongo.async_db.key_event_log.update_many(
                    {"branch_inception_public_key_hash": old_inception_pkh},
                    {"$set": {"superseded": True}},
                )
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: reroot supersede mark error "
                    "(branch=%s): %s",
                    old_inception_pkh,
                    exc,
                )
        if identity_announcement:
            try:
                await config.mongo.async_db.key_event_log.update_many(
                    {"branch_peer": identity_announcement, "counter": 0},
                    {"$set": {"superseded": True}},
                )
            except Exception:
                pass

    async def reroot_peer_branch(
        self, identity_announcement: str, branch_type: str = ""
    ):
        """Mint a new on-chain BranchAnnouncement and abandon the prior epoch.

        Returns ``(state, True)`` — always a fresh branch from the caller's
        perspective (peer must receive announcement + bridge + delta).
        """
        if not identity_announcement:
            raise ValueError("reroot_peer_branch requires identity_announcement")
        old = await self._active_peer_branch_bridge(identity_announcement)
        old_inception = ""
        old_gen = 0
        if old:
            old_inception = (
                old.get("branch_inception_public_key_hash")
                or _doc_kel_field(old, "public_key_hash")
                or old.get("branch_commit")
                or ""
            )
            try:
                old_gen = int(old.get("branch_generation") or 0)
            except (TypeError, ValueError):
                old_gen = 0
            await self._supersede_peer_branch(identity_announcement, old_inception)
            self.forget_peer_branch_count(old_inception)
        self._peer_branches.pop(identity_announcement, None)
        self._peer_branch_advance_times.pop(identity_announcement, None)
        self._peer_branch_next_generation[identity_announcement] = old_gen + 1
        self._peer_branch_supersedes[identity_announcement] = old_inception
        state, _ = await self._ensure_peer_branch_ready(
            identity_announcement, branch_type=branch_type
        )
        self.config.app_log.info(
            "NodeKeyRotationManager: peer-branch epoch reroot "
            "peer=%s gen=%s old_branch=%s new_branch=%s",
            (identity_announcement or "")[:24],
            old_gen + 1,
            (old_inception or "")[:16],
            (state.get("branch_inception_public_key_hash") or "")[:16],
        )
        return state, True

    # Back-compat alias used by older call sites / tests during rollout
    async def peer_branch_anchor_pub(self, identity_announcement: str) -> str:
        return await self.peer_branch_inception_public_key_hash(identity_announcement)

    async def _peer_branch_tip_by_hash_link(self, branch_inception_pkh: str):
        """Return the tip key_event_log doc for a peer branch.

        Peer-branch advances often re-sign as Kp0 (same pkh as the bridge) so a
        pure prerotated walk from the bridge never reaches counter>0 rows and
        resume would stuck at counter=0, **overwriting counter=1 forever**
        (epoch_len stuck at 1).  Prefer hash-link walk; fall back to max
        reachable counter among counter>0; then bridge.
        """
        if not branch_inception_pkh:
            return None
        base = {
            "branch_inception_public_key_hash": branch_inception_pkh,
            "superseded": {"$ne": True},
        }

        cursor = self.config.mongo.async_db.key_event_log.find(base)
        all_docs = await cursor.to_list(length=None)
        if not all_docs:
            # Legacy rows without superseded flag
            cursor = self.config.mongo.async_db.key_event_log.find(
                {"branch_inception_public_key_hash": branch_inception_pkh}
            )
            all_docs = await cursor.to_list(length=None)
            all_docs = [d for d in all_docs if d.get("superseded") is not True]
        if not all_docs:
            return None

        def _pkh(d):
            return _doc_kel_field(d, "public_key_hash")

        def _pre(d):
            return _doc_kel_field(d, "prerotated_key_hash")

        def _prev(d):
            return _doc_kel_field(d, "prev_public_key_hash")

        def _ctr(d):
            try:
                return int(d.get("counter") or 0)
            except (TypeError, ValueError):
                return 0

        def _id(d):
            return d.get("id") or id(d)

        docs = all_docs
        bridge = next((d for d in docs if _ctr(d) == 0), None)
        advances = [d for d in docs if _ctr(d) > 0]

        by_pkh = {}
        for d in docs:
            p = _pkh(d)
            if p:
                by_pkh.setdefault(p, []).append(d)

        def _walk_from(root):
            cur, depth, seen = root, 0, set()
            while cur is not None:
                depth += 1
                cid = _id(cur)
                if cid in seen:
                    break
                seen.add(cid)
                nxt_pkh = _pre(cur)
                nxt = None
                if nxt_pkh and nxt_pkh in by_pkh:
                    cur_pkh = _pkh(cur)
                    cur_id = cur.get("id")
                    for cand in by_pkh[nxt_pkh]:
                        if cand is cur or (
                            cur_id and cand.get("id") and cand.get("id") == cur_id
                        ):
                            continue
                        if _prev(cand) == cur_pkh:
                            nxt = cand
                            break
                    if nxt is None:
                        others = [
                            c
                            for c in by_pkh[nxt_pkh]
                            if c is not cur
                            and not (cur_id and c.get("id") and c.get("id") == cur_id)
                        ]
                        if others:
                            nxt = max(others, key=_ctr)
                if nxt is None:
                    break
                cur = nxt
            return cur, depth

        # 1) Classic prerotated walk from bridge / roots (handles clean chains).
        roots = [d for d in docs if not _prev(d) or _ctr(d) == 0]
        if not roots and docs:
            roots = [min(docs, key=_ctr)]
        best, best_depth = None, -1
        for root in roots:
            tip, depth = _walk_from(root)
            if depth > best_depth or (
                depth == best_depth and best is not None and _ctr(tip) > _ctr(best)
            ):
                best_depth = depth
                best = tip
        if best is not None and _ctr(best) > 0:
            max_adv = max((_ctr(d) for d in advances), default=0)
            if _ctr(best) >= max_adv or best_depth > 1:
                return best

        # 2) Same-pkh re-sign as Kp0: reachability via prev from bridge.
        if advances:
            reachable = []
            frontier_pkhs = set()
            if bridge:
                frontier_pkhs.add(_pkh(bridge))
                frontier_pkhs.add(branch_inception_pkh)
            frontier_pkhs.add(branch_inception_pkh)
            for d in advances:
                prev = _prev(d)
                if not prev or prev == branch_inception_pkh or prev in frontier_pkhs:
                    reachable.append(d)
            changed = True
            seen_ids = {_id(d) for d in reachable}
            while changed:
                changed = False
                known_pkh = set(frontier_pkhs)
                for d in reachable:
                    known_pkh.add(_pkh(d))
                    if _pre(d):
                        known_pkh.add(_pre(d))
                for d in advances:
                    did = _id(d)
                    if did in seen_ids:
                        continue
                    prev = _prev(d)
                    if prev in known_pkh or _pkh(d) in known_pkh:
                        reachable.append(d)
                        seen_ids.add(did)
                        changed = True
            if reachable:
                return max(reachable, key=_ctr)
            return max(advances, key=_ctr)

        return bridge

    async def _ensure_peer_branch_ready(
        self, identity_announcement: str, branch_type: str = ""
    ) -> dict:
        """Return (initialising/resuming if needed) this peer's branch state.

        On first contact with a peer, roots the branch at our *current*
        on-chain/mempool KEL anchor (see ``_resolve_latest_kel_anchor``),
        submits a main-KEL BranchAnnouncement unconfirmed + confirming pair
        to the mempool (pre=addr(Kp0), twice=addr(Kp1)), and seeds local
        ``key_event_log`` with a Kp0-anchored branch root.  On
        subsequent calls (including across restarts), resumes from whatever
        this branch's current tip already is in ``key_event_log``,
        reproducing the *original* root exactly rather than re-resolving
        "latest" again (which may have moved on since the branch was created).

        Returns ``(state, is_new_branch)`` — ``is_new_branch`` is True only
        on the exact call that mints the on-chain announcement (i.e. genuinely
        the first-ever contact with this peer, not merely a process restart
        resuming an existing branch), so callers know whether the peer also
        needs the single KEL entry that establishes K_n alongside the
        branch/ratchet_chain.
        """
        if identity_announcement in self._peer_branches:
            return self._peer_branches[identity_announcement], False

        if not identity_announcement:
            # Without a peer-specific suffix, peer_factor degrades to the
            # plain SECOND_FACTOR, which would collide with the global chain.
            _fatal(
                "\n"
                "═══════════════════════════════════════════════════════════════\n"
                "  FATAL: cannot start a peer KEL branch without the peer's\n"
                "  username_signature.\n"
                "═══════════════════════════════════════════════════════════════\n"
            )

        config = self.config
        peer_factor = self.peer_branch_factor(identity_announcement)
        second_factor = self._second_factor or _read_second_factor()

        # Active bridge only — superseded epochs are abandoned after reroot.
        bridge_doc = await self._active_peer_branch_bridge(identity_announcement)

        if bridge_doc is None:
            # First contact with this peer — root at our current on-chain/
            # mempool anchor.  Dual-commit (Kp0/Kp1) on-chain via BranchAnnouncement;
            # local off-chain branch state starts at Kp0.
            kn, root_depth = await self._resolve_latest_kel_anchor()
            if not kn:
                _fatal(
                    "\n"
                    "═══════════════════════════════════════════════════════════════\n"
                    "  FATAL: cannot start a peer KEL branch — KEL signing key is\n"
                    "  not yet active.  Wait for startup_check to complete before\n"
                    "  accepting connections.\n"
                    "═══════════════════════════════════════════════════════════════\n"
                )

            kn_pub_bytes = _CoincurvePrivateKey(kn["private_key"]).public_key.format(
                compressed=True
            )
            kn_pub_hex = kn_pub_bytes.hex()
            kn_address = str(P2PKHBitcoinAddress.from_pubkey(kn_pub_bytes))

            # Main-line next keys (announcement consumes one main rotation)
            kn1 = derive_secure_path(kn["private_key"], kn["chain_code"], second_factor)
            kn1_pub_bytes = _CoincurvePrivateKey(kn1["private_key"]).public_key.format(
                compressed=True
            )
            kn1_pub_hex = kn1_pub_bytes.hex()
            kn1_address = str(P2PKHBitcoinAddress.from_pubkey(kn1_pub_bytes))

            kn2 = derive_secure_path(
                kn1["private_key"], kn1["chain_code"], second_factor
            )
            kn2_address = str(
                P2PKHBitcoinAddress.from_pubkey(
                    _CoincurvePrivateKey(kn2["private_key"]).public_key.format(
                        compressed=True
                    )
                )
            )
            kn3 = derive_secure_path(
                kn2["private_key"], kn2["chain_code"], second_factor
            )
            kn3_address = str(
                P2PKHBitcoinAddress.from_pubkey(
                    _CoincurvePrivateKey(kn3["private_key"]).public_key.format(
                        compressed=True
                    )
                )
            )

            # Peer factor: Kp0 = first public signer; Kp1 = next hop commit
            kp0 = derive_secure_path(kn["private_key"], kn["chain_code"], peer_factor)
            kp0_pub_bytes = _CoincurvePrivateKey(kp0["private_key"]).public_key.format(
                compressed=True
            )
            kp0_pub_hex = kp0_pub_bytes.hex()
            kp0_address = str(P2PKHBitcoinAddress.from_pubkey(kp0_pub_bytes))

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

            from yadacoin.core.branchannouncement import BranchAnnouncement
            from yadacoin.core.transaction import Transaction

            latest_kel = await KeyEventLog.get_latest(
                self.config.inception.public_key, onchain_only=False
            )
            prev_pkh = (
                latest_kel.public_key_hash if latest_kel is not None else kn_address
            )

            # Main-chain inception pkh — tag mempool announce/confirm so peers
            # can select our main KEL via inception_public_key_hash without
            # dumping every branch announcement in the mempool.
            main_inception_pkh = None
            if latest_kel is not None:
                main_inception_pkh = getattr(
                    latest_kel, "inception_public_key_hash", None
                )
            if not main_inception_pkh:
                try:
                    inception_pub = getattr(
                        getattr(self.config, "inception", None), "public_key", None
                    )
                    if inception_pub:
                        main_inception_pkh = str(
                            P2PKHBitcoinAddress.from_pubkey(
                                bytes.fromhex(inception_pub)
                            )
                        )
                except Exception:
                    main_inception_pkh = None
            if not main_inception_pkh:
                main_inception_pkh = kn_address

            identity_txn_id = await _peer_identity_announcement_txn_id(
                config, identity_announcement
            )
            if identity_txn_id and not _branch_identity_fork_active(config):
                identity_txn_id = ""
            _branch_pq_pair = self._branch_pq_keypair_for_signing(identity_announcement)
            branch_rel = BranchAnnouncement(
                prerotated_key_hash=kp0_address,
                twice_prerotated_key_hash=kp1_address,
                type=branch_type or "",
                identity_announcement=identity_txn_id,
                pq_public_key=(
                    _branch_pq_pair[1].hex()
                    if _branch_pq_pair not in (None, False)
                    else ""
                ),
            )
            branch_rel_str = branch_rel.to_string()

            # Main unconfirmed (BranchAnnouncement) signed by K_n
            unconfirmed_txn = Transaction(
                txn_time=int(time.time()),
                public_key=kn_pub_hex,
                outputs=[{"to": kn1_address, "value": 0.0}],
                inputs=[],
                fee=0.0,
                masternode_fee=0.0,
                version=7,
                prerotated_key_hash=kn1_address,
                twice_prerotated_key_hash=kn2_address,
                public_key_hash=kn_address,
                prev_public_key_hash=prev_pkh,
                relationship=branch_rel,
                relationship_hash=hashlib.sha256(branch_rel_str.encode("utf-8"))
                .digest()
                .hex(),
                rid="",
                dh_public_key="",
            )
            unconfirmed_txn.hash = await unconfirmed_txn.generate_hash()
            unconfirmed_txn.transaction_signature = NodeKeyRotationManager._sign(
                kn["private_key"].hex(),
                unconfirmed_txn.hash,
                pq_keypair=False,
            )

            # Main confirming signed by K_n+1
            confirming_txn = Transaction(
                txn_time=int(time.time()),
                public_key=kn1_pub_hex,
                outputs=[{"to": kn2_address, "value": 0.0}],
                inputs=[],
                fee=0.0,
                masternode_fee=0.0,
                version=7,
                prerotated_key_hash=kn2_address,
                twice_prerotated_key_hash=kn3_address,
                public_key_hash=kn1_address,
                prev_public_key_hash=kn_address,
                relationship="",
                relationship_hash="",
                rid="",
                dh_public_key="",
            )
            confirming_txn.hash = await confirming_txn.generate_hash()
            confirming_txn.transaction_signature = NodeKeyRotationManager._sign(
                kn1["private_key"].hex(),
                confirming_txn.hash,
                pq_keypair=False,
            )

            # Bookkeeping tags so get_latest / _latest_from_inception_tag can
            # order these mempool entries.  Match _walk_forward numbering:
            # next unconfirmed is tip.counter+1, confirming is +2.
            tip_counter = getattr(latest_kel, "counter", None)
            unconfirmed_counter = (tip_counter + 1) if tip_counter is not None else 0
            confirming_counter = unconfirmed_counter + 1
            unconfirmed_txn.counter = unconfirmed_counter
            unconfirmed_txn.inception_public_key_hash = main_inception_pkh
            confirming_txn.counter = confirming_counter
            confirming_txn.inception_public_key_hash = main_inception_pkh

            # Submit announce+confirm to mempool (on-chain source of truth).
            # Upsert by transaction id only — NOT by pkh/pre/twice $or.
            # Confirming.public_key_hash == unconfirmed.prerotated_key_hash, so
            # an $or filter would replace the BranchAnnouncement with the
            # confirming sibling and drop the on-chain commit from the mempool.
            if (
                latest_kel is not None
                and isinstance(getattr(latest_kel, "prerotated_key_hash", None), str)
                and (
                    kn_address != latest_kel.prerotated_key_hash
                    or unconfirmed_txn.prev_public_key_hash
                    != latest_kel.public_key_hash
                )
            ):
                raise KelMiningRatchetNotReady(
                    "refusing to publish branch announcement that does not extend "
                    "the current KEL tip (tip pkh={} pre={} signer={})".format(
                        latest_kel.public_key_hash,
                        latest_kel.prerotated_key_hash,
                        kn_address,
                    )
                )
            for txn in (unconfirmed_txn, confirming_txn):
                try:
                    doc = txn.to_dict()
                    doc["inception_public_key_hash"] = main_inception_pkh
                    doc["counter"] = txn.counter
                    await config.mongo.async_db.miner_transactions.replace_one(
                        {"id": txn.transaction_signature},
                        doc,
                        upsert=True,
                    )
                except Exception as exc:
                    config.app_log.warning(
                        "NodeKeyRotationManager: branch announcement mempool "
                        "write error: %s",
                        exc,
                    )

            config.app_log.info(
                "NodeKeyRotationManager: branch announcement queued "
                "(unconfirmed=%s, confirming=%s, commit=%s, commit_next=%s)",
                unconfirmed_txn.transaction_signature,
                confirming_txn.transaction_signature,
                kp0_address,
                kp1_address,
            )

            if "node" in getattr(config, "modes", []):
                try:
                    async for peer_stream in config.peer.get_sync_peers():
                        for txn in (unconfirmed_txn, confirming_txn):
                            await config.nodeShared.write_params(
                                peer_stream, "newtxn", {"transaction": txn.to_dict()}
                            )
                except Exception as exc:
                    config.app_log.debug(
                        "NodeKeyRotationManager: branch announcement broadcast "
                        "error: %s",
                        exc,
                    )

            # Off-chain first branch entry: pkh=addr(Kp0), pre=addr(Kp1)
            # Continuity:
            #   relationship.pre   == first.public_key_hash
            #   relationship.twice == first.prerotated_key_hash
            #   first.prev         == confirming.public_key_hash
            root_txn = Transaction(
                txn_time=int(time.time()),
                public_key=kp0_pub_hex,
                outputs=[{"to": kp1_address, "value": 0.0}],
                inputs=[],
                fee=0.0,
                masternode_fee=0.0,
                version=7,
                prerotated_key_hash=kp1_address,
                twice_prerotated_key_hash=kp2_address,
                public_key_hash=kp0_address,
                prev_public_key_hash=confirming_txn.public_key_hash,
                relationship="",
                relationship_hash="",
                rid="",
                dh_public_key="",
            )
            root_txn.hash = await root_txn.generate_hash()
            root_txn.transaction_signature = NodeKeyRotationManager._sign(
                kp0["private_key"].hex(),
                root_txn.hash,
                pq_keypair=False,
            )

            branch_generation = int(
                self._peer_branch_next_generation.pop(identity_announcement, 0) or 0
            )
            supersedes_branch = (
                self._peer_branch_supersedes.pop(identity_announcement, "") or ""
            )

            # main_inception_pkh already resolved above for mempool tagging.
            # Match only a live bridge — never revive a superseded epoch row
            # (same Kp0 can recur in tests / rare tip stalls).
            try:
                await config.mongo.async_db.key_event_log.replace_one(
                    {
                        "branch_peer": identity_announcement,
                        "counter": 0,
                        "branch_inception_public_key_hash": kp0_address,
                        "superseded": {"$ne": True},
                    },
                    {
                        "counter": 0,
                        "branch_inception_public_key_hash": kp0_address,
                        "inception_public_key_hash": main_inception_pkh,
                        "branch_peer": identity_announcement,
                        "root_depth": root_depth,
                        "branch_commit": kp0_address,
                        "branch_commit_next": kp1_address,
                        "confirming_public_key_hash": confirming_txn.public_key_hash,
                        "branch_generation": branch_generation,
                        "supersedes_branch_inception_pkh": supersedes_branch,
                        "superseded": False,
                        "id": root_txn.transaction_signature,
                        "public_key": kp0_pub_hex,
                        "public_key_hash": kp0_address,
                        "prerotated_key_hash": kp1_address,
                        "pq_public_key": getattr(branch_rel, "pq_public_key", ""),
                        "pq_commitment_verified": bool(
                            getattr(branch_rel, "pq_public_key", "")
                        ),
                        "txn": root_txn.to_dict(),
                        "announcement_txn": unconfirmed_txn.to_dict(),
                        "confirming_txn": confirming_txn.to_dict(),
                        "timestamp": time.time(),
                    },
                    upsert=True,
                )
            except Exception as exc:
                config.app_log.debug(
                    "NodeKeyRotationManager: peer branch root write error: %s", exc
                )

            # Local state starts at Kp0; first advance_peer_auth_ratchet signs as Kp0
            state = {
                "ratchet_key": kp0,
                "ratchet_pub": kp0_pub_hex,
                "counter": 0,
                "prev_pkh": confirming_txn.public_key_hash,
                "branch_inception_public_key_hash": kp0_address,
                "inception_public_key_hash": main_inception_pkh,
                "epoch_len": 0,
                "branch_generation": branch_generation,
                "supersedes_branch_inception_pkh": supersedes_branch,
            }
        else:
            # Resume: reproduce the *original* root exactly — replay
            # root_depth steps from K0 with the plain factor (not "latest",
            # which may have advanced since this branch was created) — then
            # re-derive Kp0 and fast-forward to the branch's current tip.
            root_depth = bridge_doc.get("root_depth", 0) or 0
            branch_inception_pkh = (
                bridge_doc.get("branch_inception_public_key_hash")
                or _doc_kel_field(bridge_doc, "public_key_hash")
                or bridge_doc.get("branch_commit")
                or ""
            )
            main_inception_pkh = bridge_doc.get("inception_public_key_hash") or ""

            cur_root = self._k0
            for _ in range(root_depth):
                cur_root = derive_secure_path(
                    cur_root["private_key"], cur_root["chain_code"], second_factor
                )
            kp0 = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], peer_factor
            )
            kp0_pub_hex = (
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
            if not branch_inception_pkh:
                branch_inception_pkh = kp0_address

            # Tip by hash-link walk — never max(counter).  Inflated counters
            # from peer re-import made resume derive thousands of wrong steps
            # so we signed with tip.prerotated without ever writing that tip
            # entry for the peer (sign == their tip_pre, entry missing).
            tip = await self._peer_branch_tip_by_hash_link(branch_inception_pkh)
            # Legacy resume: docs written with anchor_public_key = full pub
            if tip is None and bridge_doc.get("anchor_public_key"):
                tip = await config.mongo.async_db.key_event_log.find_one(
                    {"anchor_public_key": bridge_doc["anchor_public_key"]},
                    sort=[("counter", -1)],
                )
            if tip and not main_inception_pkh:
                main_inception_pkh = tip.get("inception_public_key_hash") or ""

            tip_pkh = _doc_kel_field(tip, "public_key_hash")
            tip_pre = _doc_kel_field(tip, "prerotated_key_hash")
            tip_counter = int((tip or {}).get("counter") or 0)
            epoch_len = await self.config.mongo.async_db.key_event_log.count_documents(
                {
                    "branch_inception_public_key_hash": branch_inception_pkh,
                    "counter": {"$gt": 0},
                    "superseded": {"$ne": True},
                }
            )

            def _addr(key_dict):
                return str(
                    P2PKHBitcoinAddress.from_pubkey(
                        _CoincurvePrivateKey(key_dict["private_key"]).public_key.format(
                            compressed=True
                        )
                    )
                )

            # Root-only (counter 0): next handshake signs as Kp0.
            # After an advance tip: state is the *next* hop (tip.prerotated).
            if not tip or tip_counter == 0 or not tip_pkh:
                cur = kp0
                counter = 0
                prev_pkh = (
                    (tip or {}).get("prev_pkh")
                    or _doc_kel_field(tip, "prev_public_key_hash")
                    or kp0_address
                )
                if tip and tip_pkh == kp0_address:
                    prev_pkh = tip_pkh
            else:
                cur = kp0
                matched = False
                for _ in range(10000):
                    if _addr(cur) == tip_pkh:
                        matched = True
                        break
                    cur = derive_secure_path(
                        cur["private_key"], cur["chain_code"], peer_factor
                    )
                if not matched:
                    config.app_log.warning(
                        "NodeKeyRotationManager: peer branch resume could not "
                        "match tip pkh=%s under branch=%s — starting at Kp0",
                        tip_pkh,
                        branch_inception_pkh,
                    )
                    cur = kp0
                    counter = 0
                    prev_pkh = kp0_address
                    epoch_len = 0
                else:
                    # One hop past tip signer = committed prerotated key.
                    cur = derive_secure_path(
                        cur["private_key"], cur["chain_code"], peer_factor
                    )
                    if tip_pre and _addr(cur) != tip_pre:
                        config.app_log.warning(
                            "NodeKeyRotationManager: resume next-hop addr %s "
                            "!= tip.prerotated %s (branch=%s)",
                            _addr(cur),
                            tip_pre,
                            branch_inception_pkh,
                        )
                    # Next write counter must exceed tip; prefer hash depth.
                    counter = tip_counter
                    prev_pkh = tip_pkh

            cur_pub_hex = (
                _CoincurvePrivateKey(cur["private_key"])
                .public_key.format(compressed=True)
                .hex()
            )
            try:
                branch_generation = int(bridge_doc.get("branch_generation") or 0)
            except (TypeError, ValueError):
                branch_generation = 0
            state = {
                "ratchet_key": cur,
                "ratchet_pub": cur_pub_hex,
                "counter": counter,
                "prev_pkh": prev_pkh,
                "branch_inception_public_key_hash": branch_inception_pkh,
                "inception_public_key_hash": main_inception_pkh,
                "epoch_len": epoch_len,
                "branch_generation": branch_generation,
                "supersedes_branch_inception_pkh": bridge_doc.get(
                    "supersedes_branch_inception_pkh"
                )
                or "",
            }

        is_new_branch = bridge_doc is None
        self._peer_branches[identity_announcement] = state
        return state, is_new_branch

    @staticmethod
    def _peer_branch_key_addr(key_dict) -> str:
        return str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(key_dict["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )

    @staticmethod
    def _peer_branch_key_pub_hex(key_dict) -> str:
        return (
            _CoincurvePrivateKey(key_dict["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )

    async def _peer_branch_kp0_key(self, identity_announcement: str, state: dict):
        """Re-derive Kp0 for *identity_announcement* from the bridge root."""
        second_factor = self._second_factor or _read_second_factor()
        self._second_factor = second_factor
        peer_factor = self.peer_branch_factor(identity_announcement)
        bridge_doc = await self._active_peer_branch_bridge(identity_announcement)
        root_depth = int((bridge_doc or {}).get("root_depth", 0) or 0)
        cur_root = self._k0
        if cur_root is None:
            raise RuntimeError("NodeKeyRotationManager: K0 not initialized")
        for _ in range(root_depth):
            cur_root = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], second_factor
            )
        return derive_secure_path(
            cur_root["private_key"], cur_root["chain_code"], peer_factor
        )

    async def get_peer_auth_keys(
        self, identity_announcement: str, branch_type: str = "", rotate: bool = False
    ):
        """Return peer-branch signing keys.

        **Handshake / P2P auth must use** :meth:`advance_peer_auth_ratchet`
        so each key is one-time-use (sign-once).  Do not call this with
        ``rotate=False`` for connect/request_sig.

        ``rotate=True``: same as :meth:`advance_peer_auth_ratchet`.

        ``rotate=False``: read-only tip keys (diagnostics / non-auth use only).

        Returns the same 6-tuple as :meth:`advance_peer_auth_ratchet`:
        ``(sign_priv_hex, sign_pub_hex, conf_priv_hex, conf_pub_hex,
        twice_prerotated_key_hash, is_new_branch)``.
        """
        if rotate:
            return await self.advance_peer_auth_ratchet(
                identity_announcement, branch_type=branch_type
            )

        peer_factor = self.peer_branch_factor(identity_announcement)
        state, is_new_branch = await self._ensure_peer_branch_ready(
            identity_announcement, branch_type=branch_type
        )
        branch_inception_pkh = state.get("branch_inception_public_key_hash") or ""
        tip = await self._peer_branch_tip_by_hash_link(branch_inception_pkh)
        tip_pkh = _doc_kel_field(tip, "public_key_hash")
        tip_pre = _doc_kel_field(tip, "prerotated_key_hash")
        try:
            tip_counter = int((tip or {}).get("counter") or 0)
        except (TypeError, ValueError):
            tip_counter = 0

        # New branch or root-only tip: sign as Kp0 (state after ensure).
        if is_new_branch or tip is None or tip_counter == 0:
            sign_key = state["ratchet_key"]
            if tip_pkh and self._peer_branch_key_addr(sign_key) != tip_pkh:
                kp0 = await self._peer_branch_kp0_key(identity_announcement, state)
                sign_key = kp0
            conf_key = derive_secure_path(
                sign_key["private_key"], sign_key["chain_code"], peer_factor
            )
            two_ahead = derive_secure_path(
                conf_key["private_key"], conf_key["chain_code"], peer_factor
            )
            return (
                sign_key["private_key"].hex(),
                self._peer_branch_key_pub_hex(sign_key),
                conf_key["private_key"].hex(),
                self._peer_branch_key_pub_hex(conf_key),
                self._peer_branch_key_addr(two_ahead),
                is_new_branch,
            )

        # Existing tip: derive the tip signer (not the next hop held in state).
        kp0 = await self._peer_branch_kp0_key(identity_announcement, state)
        sign_key = kp0
        matched = False
        for _ in range(10000):
            if self._peer_branch_key_addr(sign_key) == tip_pkh:
                matched = True
                break
            sign_key = derive_secure_path(
                sign_key["private_key"], sign_key["chain_code"], peer_factor
            )
        if not matched:
            self.config.app_log.warning(
                "NodeKeyRotationManager: get_peer_auth_keys could not match "
                "tip pkh=%s under branch=%s — refusing rotate-less auth",
                tip_pkh,
                branch_inception_pkh,
            )
            # Last resort: explicit rotate so handshake can proceed with a
            # fresh step rather than signing with an unknown key.
            return await self.advance_peer_auth_ratchet(
                identity_announcement, branch_type=branch_type
            )

        conf_key = derive_secure_path(
            sign_key["private_key"], sign_key["chain_code"], peer_factor
        )
        if tip_pre and self._peer_branch_key_addr(conf_key) != tip_pre:
            self.config.app_log.warning(
                "NodeKeyRotationManager: get_peer_auth_keys confirming addr %s "
                "!= tip.prerotated %s (branch=%s)",
                self._peer_branch_key_addr(conf_key),
                tip_pre,
                branch_inception_pkh,
            )
        two_ahead = derive_secure_path(
            conf_key["private_key"], conf_key["chain_code"], peer_factor
        )
        return (
            sign_key["private_key"].hex(),
            self._peer_branch_key_pub_hex(sign_key),
            conf_key["private_key"].hex(),
            self._peer_branch_key_pub_hex(conf_key),
            self._peer_branch_key_addr(two_ahead),
            False,
        )

    async def peer_password_box_keys(self, username_signature: str):
        """(priv_hex, pub_hex) for sealing a site password to this peer.

        Never mints a KEL branch and never exits the process. Uses an existing
        peer-branch tip when one is already on disk; otherwise Kp0 derived from
        K0, which is stable and needs no announcement.
        """
        sig = (username_signature or "").strip()
        if not sig:
            return None
        cached = self._password_box_keys.get(sig)
        if cached:
            return cached
        if self._is_own_identity(sig):
            pair = self._own_password_box_keys()
            if pair:
                self._password_box_keys[sig] = pair
            return pair
        if self._k0 is None:
            return None
        second_factor = self._second_factor or _read_second_factor()
        if not second_factor:
            return None
        try:
            peer_factor = self.peer_branch_factor(sig)
            bridge = await self._active_peer_branch_bridge(sig)
            root_depth = int((bridge or {}).get("root_depth", 0) or 0)
            cur = self._k0
            for _ in range(root_depth):
                cur = derive_secure_path(
                    cur["private_key"], cur["chain_code"], second_factor
                )
            sign_key = derive_secure_path(
                cur["private_key"], cur["chain_code"], peer_factor
            )
            if bridge:
                inception = (
                    bridge.get("branch_inception_public_key_hash")
                    or _doc_kel_field(bridge, "public_key_hash")
                    or ""
                )
                tip = (
                    await self._peer_branch_tip_by_hash_link(inception)
                    if inception
                    else None
                )
                tip_pkh = _doc_kel_field(tip, "public_key_hash")
                try:
                    tip_counter = int((tip or {}).get("counter") or 0)
                except (TypeError, ValueError):
                    tip_counter = 0
                if tip_pkh and tip_counter > 0:
                    walked = sign_key
                    matched = False
                    for _ in range(10000):
                        if self._peer_branch_key_addr(walked) == tip_pkh:
                            matched = True
                            break
                        walked = derive_secure_path(
                            walked["private_key"], walked["chain_code"], peer_factor
                        )
                    if matched:
                        sign_key = walked
            pair = (
                sign_key["private_key"].hex(),
                self._peer_branch_key_pub_hex(sign_key),
            )
            self._password_box_keys[sig] = pair
            return pair
        except Exception as exc:
            self.config.app_log.warning(
                "NodeKeyRotationManager: peer password box key failed: %s", exc
            )
            return None

    def _is_own_identity(self, username_signature: str) -> bool:
        sig = (username_signature or "").strip()
        own = (getattr(self.config, "username_signature", None) or "").strip()
        if own and sig == own:
            return True
        uname = (getattr(self.config, "username", None) or "").strip()
        pub = (getattr(self.config, "public_key", None) or "").strip()
        if not sig or not uname or not pub:
            return False
        try:
            import base64

            from coincurve import verify_signature

            return bool(
                verify_signature(
                    base64.b64decode(sig),
                    uname.encode("utf-8"),
                    bytes.fromhex(pub),
                )
            )
        except Exception:
            return False

    def _own_password_box_keys(self):
        """Node's own ratchet. Operator unlock is this identity, not a peer branch."""
        if self._auth_ratchet_key and self._auth_ratchet_pub:
            priv = self._auth_ratchet_key.get("private_key")
            priv_hex = priv.hex() if isinstance(priv, bytes) else priv
            if priv_hex and self._auth_ratchet_pub:
                return priv_hex, self._auth_ratchet_pub
        if not self._k0 or not self._k0.get("private_key"):
            return None
        priv = self._k0["private_key"]
        priv_hex = priv.hex() if isinstance(priv, bytes) else priv
        pub = (
            _CoincurvePrivateKey(
                priv if isinstance(priv, bytes) else bytes.fromhex(priv)
            )
            .public_key.format(compressed=True)
            .hex()
        )
        return priv_hex, pub

    async def advance_peer_auth_ratchet_v8(
        self, identity_announcement: str, branch_type: str = ""
    ):
        """Height-gated PQ peer-branch ratchet.

        Returns the U/C transition pair and fused v8 successor for the
        handshake chain.  Branch PQ keys are derived from the branch-scoped
        seed and the shared branch counter, so they do not collide with the
        main KEL or other peers.
        """
        if not self._v8_kel_height_active():
            raise RuntimeError("v8 peer ratchet requires the activation fork")
        state, _is_new_branch = await self._ensure_peer_branch_ready(
            identity_announcement, branch_type=branch_type
        )
        peer_factor = self.peer_branch_factor(identity_announcement)
        prev_key = state["ratchet_key"]
        prev_pub_hex = state["ratchet_pub"]
        prev_pub = _CoincurvePrivateKey(prev_key["private_key"]).public_key.format(
            compressed=True
        )
        prev_address = str(P2PKHBitcoinAddress.from_pubkey(prev_pub))
        next_key = derive_secure_path(
            prev_key["private_key"], prev_key["chain_code"], peer_factor
        )
        next_priv_obj = _CoincurvePrivateKey(next_key["private_key"])
        next_pub_hex = next_priv_obj.public_key.format(compressed=True).hex()
        next_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                next_priv_obj.public_key.format(compressed=True)
            )
        )
        rotation_index = int(state.get("counter") or 0)
        built = await self.build_v8_kel_rotation(
            secp_private_hex=prev_key["private_key"].hex(),
            secp_public_hex=prev_pub_hex,
            secp_address=prev_address,
            next_secp_private_hex=next_key["private_key"].hex(),
            next_secp_public_hex=next_pub_hex,
            next_secp_address=next_address,
            prev_public_key_hash=state.get("prev_pkh") or "",
            inception_public_key_hash=(
                state.get("inception_public_key_hash")
                or state.get("branch_inception_public_key_hash")
                or ""
            ),
            rotation_index=rotation_index,
            branch_peer=identity_announcement,
        )
        txns = [
            (built["transition"], rotation_index),
            (built["confirming"], rotation_index + 1),
            (built["successor"], rotation_index + 2),
        ]
        p0 = built["pq_keys"][0]
        for txn, counter in txns:
            entry = {
                "counter": counter,
                "branch_inception_public_key_hash": state.get(
                    "branch_inception_public_key_hash", ""
                ),
                "inception_public_key_hash": state.get("inception_public_key_hash", ""),
                "branch_peer": identity_announcement,
                "id": txn.transaction_signature,
                "public_key": txn.public_key,
                "public_key_hash": txn.public_key_hash,
                "prerotated_key_hash": txn.prerotated_key_hash,
                "txn": txn.to_dict(),
                "pq_public_key": (p0[1].hex() if txn is built["successor"] else ""),
                "pq_commitment_verified": txn is built["successor"],
                "timestamp": time.time(),
            }
            await self.config.mongo.async_db.key_event_log.replace_one(
                {
                    "branch_inception_public_key_hash": state.get(
                        "branch_inception_public_key_hash", ""
                    ),
                    "counter": counter,
                },
                entry,
                upsert=True,
            )
        state["counter"] = rotation_index + 3
        built["state"] = state
        built["is_new_branch"] = bool(_is_new_branch)
        return built

    async def advance_peer_auth_ratchet(
        self, identity_announcement: str, branch_type: str = ""
    ):
        """Advance the off-chain signing ratchet by one step *within this
        peer's own branch* and return a 6-tuple:
        ``(current_priv_hex, current_pub_hex, next_priv_hex, next_pub_hex, twice_prerotated_key_hash, is_new_branch)``.

        Unlike ``advance_auth_ratchet`` (one global chain shared by every
        peer), each peer gets an isolated branch rooted at
        ``Kp0 = derive(K_n, peer_factor)`` (first public signer; Kp1 is the next hop), so
        the ratchet_chain delta sent to a given peer only ever contains
        entries that were generated for connections with *that* peer —
        never the history accumulated talking to anyone else.

        **Required for P2P handshake** (sign-once: one new step per auth).
        Growth is bounded by on-chain BranchAnnouncement epoch re-roots
        (``PEER_BRANCH_EPOCH_STEPS`` steps per root) and tip/delta wire
        payloads — not by skipping advance.

        ``is_new_branch`` is True on first contact *or* after an epoch reroot
        (new BranchAnnouncement).  Callers must send announcement + confirming
        + bridge/delta so the peer leaves the old ratchet (see
        NodeRPC handshake in tcpsocket/node.py).
        """
        config = self.config
        peer_factor = self.peer_branch_factor(identity_announcement)
        is_new_branch = False

        # Refuse spam advances; oversize epochs trigger reroot instead of
        # permanent lockout so fleets with bloated legacy branches can recover.
        try:
            await self._peer_branch_advance_guard(identity_announcement)
        except self.PeerBranchNeedsReroot:
            state, is_new_branch = await self.reroot_peer_branch(
                identity_announcement, branch_type=branch_type
            )
        else:
            state, is_new_branch = await self._ensure_peer_branch_ready(
                identity_announcement, branch_type=branch_type
            )

        try:
            epoch_len = int(state.get("epoch_len") or 0)
        except (TypeError, ValueError):
            epoch_len = 0
            state["epoch_len"] = 0

        # Epoch full → new on-chain BranchAnnouncement.
        if epoch_len >= self.PEER_BRANCH_EPOCH_STEPS:
            state, is_new_branch = await self.reroot_peer_branch(
                identity_announcement, branch_type=branch_type
            )
            try:
                epoch_len = int(state.get("epoch_len") or 0)
            except (TypeError, ValueError):
                epoch_len = 0

        prev_key = state["ratchet_key"]
        prev_pub_hex = state["ratchet_pub"]
        prev_priv_obj = _CoincurvePrivateKey(prev_key["private_key"])
        prev_pub_bytes = prev_priv_obj.public_key.format(compressed=True)
        prev_address = str(P2PKHBitcoinAddress.from_pubkey(prev_pub_bytes))

        next_key = derive_secure_path(
            prev_key["private_key"], prev_key["chain_code"], peer_factor
        )
        next_priv_obj = _CoincurvePrivateKey(next_key["private_key"])
        next_pub_hex = next_priv_obj.public_key.format(compressed=True).hex()
        next_pub_bytes = next_priv_obj.public_key.format(compressed=True)
        next_address = str(P2PKHBitcoinAddress.from_pubkey(next_pub_bytes))

        two_ahead = derive_secure_path(
            next_key["private_key"], next_key["chain_code"], peer_factor
        )
        two_ahead_pub = _CoincurvePrivateKey(
            two_ahead["private_key"]
        ).public_key.format(compressed=True)
        two_ahead_address = str(P2PKHBitcoinAddress.from_pubkey(two_ahead_pub))

        from yadacoin.core.transaction import Transaction

        branch_inception_pkh = state["branch_inception_public_key_hash"]
        main_inception_pkh = state.get("inception_public_key_hash") or ""
        prev_pkh_for_txn = state.get("prev_pkh") or ""

        ratchet_txn = Transaction(
            txn_time=int(time.time()),
            public_key=prev_pub_hex,
            outputs=[{"to": next_address, "value": 0.0}],
            inputs=[],
            fee=0.0,
            masternode_fee=0.0,
            version=7,
            prerotated_key_hash=next_address,
            twice_prerotated_key_hash=two_ahead_address,
            public_key_hash=prev_address,
            prev_public_key_hash=prev_pkh_for_txn,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
        )
        ratchet_txn.hash = await ratchet_txn.generate_hash()
        ratchet_txn.transaction_signature = NodeKeyRotationManager._sign(
            prev_key["private_key"].hex(),
            ratchet_txn.hash,
            pq_keypair=False,
        )

        next_counter = state["counter"] + 1

        txn_dict = ratchet_txn.to_dict()

        entry_filter = {
            "branch_inception_public_key_hash": branch_inception_pkh,
            "counter": next_counter,
        }
        entry_doc = {
            "counter": next_counter,
            "branch_inception_public_key_hash": branch_inception_pkh,
            "inception_public_key_hash": main_inception_pkh,
            "branch_peer": identity_announcement,
            "id": ratchet_txn.transaction_signature,
            "public_key": prev_pub_hex,
            "public_key_hash": prev_address,
            "prerotated_key_hash": next_address,
            "txn": txn_dict,
            "pq_public_key": (
                self._branch_pq_keypair(identity_announcement)[1].hex()
                if self._branch_pq_keypair(identity_announcement) is not None
                else ""
            ),
            "pq_commitment_verified": bool(
                self._branch_pq_keypair(identity_announcement) is not None
            ),
            "timestamp": time.time(),
        }
        # Include counter so the Kp0 root (counter 0) is not overwritten when
        # the first advance also signs as addr(Kp0).  Both docs share
        # public_key_hash=addr(Kp0); __kel_pkh must be non-unique.
        try:
            await config.mongo.async_db.key_event_log.replace_one(
                entry_filter, entry_doc, upsert=True
            )
        except Exception as exc:
            if _is_kel_pkh_unique_violation(exc):
                await _repair_kel_pkh_unique_index(config)
                try:
                    await config.mongo.async_db.key_event_log.replace_one(
                        entry_filter, entry_doc, upsert=True
                    )
                except Exception as retry_exc:
                    config.app_log.warning(
                        "NodeKeyRotationManager: peer branch key_event_log write "
                        "error after __kel_pkh repair (branch=%s counter=%s pkh=%s): %s",
                        branch_inception_pkh,
                        next_counter,
                        prev_address,
                        retry_exc,
                    )
                    raise
            else:
                config.app_log.warning(
                    "NodeKeyRotationManager: peer branch key_event_log write error "
                    "(branch=%s counter=%s pkh=%s): %s",
                    branch_inception_pkh,
                    next_counter,
                    prev_address,
                    exc,
                )
                # Do not advance in-memory tip if the durable log write failed —
                # otherwise ratchet_chain deltas omit the step the peer must verify.
                raise

        branch_state = {
            "ratchet_key": next_key,
            "ratchet_pub": next_pub_hex,
            "counter": next_counter,
            "prev_pkh": prev_address,
            "branch_inception_public_key_hash": branch_inception_pkh,
            "inception_public_key_hash": main_inception_pkh,
            "epoch_len": epoch_len + 1,
            "branch_generation": state.get("branch_generation") or 0,
            "supersedes_branch_inception_pkh": state.get(
                "supersedes_branch_inception_pkh"
            )
            or "",
        }
        self._peer_branches[identity_announcement] = branch_state

        return (
            prev_key["private_key"].hex(),
            prev_pub_hex,
            next_key["private_key"].hex(),
            next_pub_hex,
            two_ahead_address,
            is_new_branch,
        )

    class PeerBranchAdvanceRateLimited(Exception):
        """Raised when peer-branch advance rate or size limits are exceeded."""

    class PeerBranchNeedsReroot(PeerBranchAdvanceRateLimited):
        """Branch is oversize / stuck — mint a new BranchAnnouncement epoch."""

    async def _peer_branch_advance_guard(self, identity_announcement: str) -> None:
        """Block / alert on pathological peer-branch growth (key spam)."""
        now = time.time()
        window = float(self.PEER_BRANCH_ADVANCE_WINDOW_S)
        max_adv = int(self.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW)
        times = [
            t
            for t in self._peer_branch_advance_times.get(identity_announcement, [])
            if now - t < window
        ]
        times.append(now)
        self._peer_branch_advance_times[identity_announcement] = times

        if len(times) > max_adv:
            self._peer_branch_monitor_stats["advances_blocked"] = (
                int(self._peer_branch_monitor_stats.get("advances_blocked") or 0) + 1
            )
            self._peer_branch_alert(
                identity_announcement,
                f"peer-branch advance rate limited: {len(times)} advances "
                f"in {int(window)}s (max {max_adv}) — refusing to mint another key",
            )
            raise self.PeerBranchAdvanceRateLimited(
                f"peer-branch advance rate limited for {identity_announcement[:32]}"
            )

        # Periodic size checks (cheap when under limit).
        branch = await self.peer_branch_inception_public_key_hash(identity_announcement)
        if branch:
            n_docs = await self.config.mongo.async_db.key_event_log.count_documents(
                {
                    "branch_inception_public_key_hash": branch,
                    "superseded": {"$ne": True},
                }
            )
            self.remember_peer_branch_count(branch, identity_announcement, n_docs)
            if n_docs > self.PEER_BRANCH_MAX_DOCS_PER_PEER:
                self._peer_branch_alert(
                    identity_announcement,
                    f"peer-branch doc count {n_docs} > "
                    f"{self.PEER_BRANCH_MAX_DOCS_PER_PEER} "
                    f"(branch={branch[:16]}…) — reroot required",
                )
                raise self.PeerBranchNeedsReroot(
                    f"peer-branch size limit exceeded ({n_docs} docs)"
                )

    def _peer_branch_alert(self, peer_id: str, message: str) -> None:
        now = time.time()
        last = float(self._peer_branch_last_alert.get(peer_id) or 0)
        if now - last < self.PEER_BRANCH_ALERT_COOLDOWN_S:
            return
        self._peer_branch_last_alert[peer_id] = now
        alerts = self._peer_branch_monitor_stats.setdefault("alerts", [])
        alerts.append({"t": now, "peer": (peer_id or "")[:48], "msg": message})
        if len(alerts) > 50:
            del alerts[:-50]
        self.config.app_log.error("PeerBranchMonitor: %s", message)

    def remember_peer_branch_count(self, branch: str, peer: str, n: int) -> None:
        branch = (branch or "").strip()
        if not branch:
            return
        self._peer_branch_doc_counts[branch] = {
            "docs": int(n),
            "peer": (peer or "")[:48],
        }

    def note_peer_branch_added(self, branch: str, peer: str = "", n: int = 1) -> None:
        branch = (branch or "").strip()
        if not branch or int(n) <= 0:
            return
        cur = dict(self._peer_branch_doc_counts.get(branch) or {})
        cur["docs"] = int(cur.get("docs") or 0) + int(n)
        if peer:
            cur["peer"] = (peer or "")[:48]
        self._peer_branch_doc_counts[branch] = cur

    def forget_peer_branch_count(self, branch: str) -> None:
        self._peer_branch_doc_counts.pop((branch or "").strip(), None)

    def peer_branch_cached_snapshot(self) -> dict:
        """In-memory counts from connect and branch_sync writes. No collection scan."""
        oversize = []
        total = 0
        max_docs = 0
        for branch, row in self._peer_branch_doc_counts.items():
            n = int((row or {}).get("docs") or 0)
            total += n
            if n > max_docs:
                max_docs = n
            if n > self.PEER_BRANCH_MAX_DOCS_PER_PEER:
                oversize.append(
                    {
                        "branch": (branch or "")[:24],
                        "peer": ((row or {}).get("peer") or "")[:32],
                        "docs": n,
                    }
                )
        oversize.sort(key=lambda item: item["docs"], reverse=True)
        return {
            "total_peer_branch_docs": total,
            "peers": len(self._peer_branch_doc_counts),
            "max_docs_peer": max_docs,
            "oversize_peers": oversize[:5],
            "advances_blocked": int(
                self._peer_branch_monitor_stats.get("advances_blocked") or 0
            ),
            "recent_alerts": list(self._peer_branch_monitor_stats.get("alerts") or [])[
                -10:
            ],
            "limits": {
                "max_advances_per_window": self.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW,
                "advance_window_s": self.PEER_BRANCH_ADVANCE_WINDOW_S,
                "max_docs_per_peer": self.PEER_BRANCH_MAX_DOCS_PER_PEER,
                "epoch_steps": self.PEER_BRANCH_EPOCH_STEPS,
                "max_total_docs": self.PEER_BRANCH_MAX_TOTAL_DOCS,
            },
            "cached": True,
        }

    async def peer_branch_monitor_snapshot(self, refresh: bool = False) -> dict:
        """Peer-branch sizes for health. Default is the connect/sync cache.

        Pass refresh=True to aggregate key_event_log. The status loop must not.
        """
        if not refresh:
            self._peer_branch_monitor_stats["last_check"] = time.time()
            return self.peer_branch_cached_snapshot()
        stats = {
            "total_peer_branch_docs": 0,
            "peers": 0,
            "max_docs_peer": 0,
            "oversize_peers": [],
            "advances_blocked": int(
                self._peer_branch_monitor_stats.get("advances_blocked") or 0
            ),
            "recent_alerts": list(self._peer_branch_monitor_stats.get("alerts") or [])[
                -10:
            ],
            "limits": {
                "max_advances_per_window": self.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW,
                "advance_window_s": self.PEER_BRANCH_ADVANCE_WINDOW_S,
                "max_docs_per_peer": self.PEER_BRANCH_MAX_DOCS_PER_PEER,
                "epoch_steps": self.PEER_BRANCH_EPOCH_STEPS,
                "max_total_docs": self.PEER_BRANCH_MAX_TOTAL_DOCS,
            },
        }
        try:
            pipeline = [
                {
                    "$match": {
                        "branch_inception_public_key_hash": {
                            "$exists": True,
                            "$ne": "",
                        },
                        "superseded": {"$ne": True},
                    }
                },
                {
                    "$group": {
                        "_id": "$branch_inception_public_key_hash",
                        "n": {"$sum": 1},
                        "peer": {"$first": "$branch_peer"},
                    }
                },
                {"$sort": {"n": -1}},
                {"$limit": 50},
            ]
            rows = await self.config.mongo.async_db.key_event_log.aggregate(
                pipeline
            ).to_list(50)
        except Exception as exc:
            # Fallback without aggregate (tests / limited mongo mocks).
            stats["error"] = str(exc)
            try:
                n = await self.config.mongo.async_db.key_event_log.count_documents(
                    {
                        "branch_inception_public_key_hash": {
                            "$exists": True,
                            "$ne": "",
                        }
                    }
                )
                stats["total_peer_branch_docs"] = n
            except Exception:
                pass
            self._peer_branch_monitor_stats["last_check"] = time.time()
            return stats

        total = 0
        for row in rows:
            n = int(row.get("n") or 0)
            total += n
            stats["peers"] += 1
            if n > stats["max_docs_peer"]:
                stats["max_docs_peer"] = n
            if n > self.PEER_BRANCH_MAX_DOCS_PER_PEER:
                stats["oversize_peers"].append(
                    {
                        "branch": (row.get("_id") or "")[:24],
                        "peer": (row.get("peer") or "")[:32],
                        "docs": n,
                    }
                )
        stats["total_peer_branch_docs"] = total
        # total from top-50 only — also count globally if possible
        try:
            stats["total_peer_branch_docs"] = (
                await self.config.mongo.async_db.key_event_log.count_documents(
                    {
                        "branch_inception_public_key_hash": {
                            "$exists": True,
                            "$ne": "",
                        }
                    }
                )
            )
        except Exception:
            pass
        self._peer_branch_monitor_stats["last_check"] = time.time()
        return stats

    async def advance_block_ratchet(self, block):
        """Build coinbase KEL material for block generation.

        Resolves the main-KEL tip (on-chain hash-link preferred; live/mempool
        fallback for bootstrap), sets ``block.public_key`` /
        ``block.private_key``, and returns a full :class:`ReanchorTriplet`
        with template-only ``coinbase_confirming``.

        Raises :class:`KelMiningRatchetNotReady` when no real tip exists —
        never returns an empty triplet with ``coinbase_prerotated=None``.
        """
        (
            second_factor,
            prev_key,
            prev_pub_hex,
            prev_address,
        ) = await self._ensure_ratchet_ready()

        _CoincurvePrivateKey(prev_key["private_key"])

        return await self._queue_reanchor(block=block)

    async def _resolve_mining_kel_tip(self, k0_pub_hex: str, block_index=None):
        """Return ``(tip_txn, source)`` for coinbase parenting.

        Prefer on-chain hash-link tip (canonical for peers; avoids max-counter
        skips).  If missing (e.g. inception still mempool-only), fall back to
        :meth:`KeyEventLog.get_latest` with mempool allowed — matching the
        module contract that block generation parents off the **live** main
        KEL tip.  A unique complete mempool chain extending that tip (file
        announcements and other operator U/C pairs) is then followed so the
        coinbase does not fork the same slot and discard those transactions.
        Auth/branch tips are not used (lookup is by K0 public key).
        """
        from yadacoin.core.keyeventlog import KeyEventLog, mempool_confirming_extension

        config = self.config
        latest = None
        source = None

        try:
            latest = await KeyEventLog.get_onchain_hashlink_tip(k0_pub_hex)
            if latest is not None:
                source = "onchain_hashlink"
        except Exception as exc:
            config.app_log.error(
                "NodeKeyRotationManager: on-chain hashlink tip error for %s: %s",
                k0_pub_hex[:16],
                exc,
                exc_info=True,
            )

        if latest is None:
            try:
                latest = await KeyEventLog.get_latest(k0_pub_hex, onchain_only=False)
            except Exception as exc:
                raise KelMiningRatchetNotReady(
                    "main-KEL tip lookup failed: {}".format(exc)
                ) from exc
            if latest is not None:
                source = "live_get_latest"
                config.app_log.warning(
                    "NodeKeyRotationManager: no on-chain hashlink tip for %s; "
                    "using live main-KEL tip pkh=%s counter=%s",
                    k0_pub_hex[:16],
                    getattr(latest, "public_key_hash", ""),
                    getattr(latest, "counter", None),
                )

        if latest is None:
            raise KelMiningRatchetNotReady(
                "no main-KEL tip for mining (K0={}): inception missing "
                "on-chain and in mempool — check seed/SECOND_FACTOR and "
                "that startup_check created/found inception".format(k0_pub_hex[:16])
            )

        try:
            extended = await mempool_confirming_extension(
                latest, config=config, block_index=block_index
            )
        except Exception as exc:
            config.app_log.warning(
                "NodeKeyRotationManager: mempool KEL extension lookup failed: %s",
                exc,
            )
            extended = None
        if extended is not None:
            config.app_log.info(
                "NodeKeyRotationManager: parenting coinbase after mempool KEL "
                "extension pkh=%s counter=%s (base=%s)",
                getattr(extended, "public_key_hash", ""),
                getattr(extended, "counter", None),
                source,
            )
            latest = extended
            source = "{}+mempool_extension".format(source)
        return latest, source

    async def _queue_reanchor(self, block=None):
        """Build the coinbase KEL package for a mining template.

        Requires ``block``.  Does not write to ``miner_transactions``.
        Always returns a complete :class:`ReanchorTriplet` or raises
        :class:`KelMiningRatchetNotReady`.  Never returns an empty triplet.
        """
        if block is None:
            return None

        config = self.config
        k0 = self._k0
        second_factor = self._second_factor or _read_second_factor()

        if not k0 or not second_factor:
            raise KelMiningRatchetNotReady(
                "KEL manager has no K0/second_factor — startup_check did not complete"
            )

        from yadacoin.core.transaction import Transaction

        kel_pub = getattr(config, "kel_anchor_public_key", None)
        if not kel_pub:
            raise KelMiningRatchetNotReady(
                "kel_anchor_public_key not set — KEL inception not activated"
            )

        k0_pub_hex = (
            _CoincurvePrivateKey(k0["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )
        latest, tip_source = await self._resolve_mining_kel_tip(
            k0_pub_hex, block_index=getattr(block, "index", None)
        )
        config.app_log.debug(
            "NodeKeyRotationManager: mining tip source=%s pkh=%s counter=%s",
            tip_source,
            getattr(latest, "public_key_hash", ""),
            getattr(latest, "counter", None),
        )

        # Walk derivation to latest.prerotated_key_hash (next unused signer).
        # Guard against runaway loops if tip.prerotated is not on our path.
        tip_prerotated = getattr(latest, "prerotated_key_hash", None) or ""
        if not tip_prerotated:
            raise KelMiningRatchetNotReady(
                "main-KEL tip has empty prerotated_key_hash (pkh={})".format(
                    getattr(latest, "public_key_hash", "")
                )
            )

        cur = k0
        cur = derive_secure_path(cur["private_key"], cur["chain_code"], second_factor)
        cur_priv_obj = _CoincurvePrivateKey(cur["private_key"])
        cur_pub_bytes = cur_priv_obj.public_key.format(compressed=True)
        cur_address = str(P2PKHBitcoinAddress.from_pubkey(cur_pub_bytes))
        guard = 0
        while tip_prerotated != cur_address:
            cur = derive_secure_path(
                cur["private_key"], cur["chain_code"], second_factor
            )
            cur_priv_obj = _CoincurvePrivateKey(cur["private_key"])
            cur_pub_bytes = cur_priv_obj.public_key.format(compressed=True)
            cur_address = str(P2PKHBitcoinAddress.from_pubkey(cur_pub_bytes))
            guard += 1
            if tip_prerotated == cur_address:
                break
            if guard >= DERIVE_TIP_SIGNER_MAX_STEPS:
                raise KelMiningRatchetNotReady(
                    "cannot derive coinbase signer for tip prerotated={} "
                    "after {} steps (seed/SECOND_FACTOR mismatch or foreign tip)".format(
                        tip_prerotated, guard
                    )
                )

        kn = cur
        kn_address = cur_address
        kn_pub_hex = (
            _CoincurvePrivateKey(kn["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )
        tip_prev_pkh = latest.public_key_hash

        kn1 = derive_secure_path(kn["private_key"], kn["chain_code"], second_factor)
        kn1_pub_bytes = _CoincurvePrivateKey(kn1["private_key"]).public_key.format(
            compressed=True
        )
        kn1_pub_hex = kn1_pub_bytes.hex()
        kn1_address = str(P2PKHBitcoinAddress.from_pubkey(kn1_pub_bytes))

        kn2 = derive_secure_path(kn1["private_key"], kn1["chain_code"], second_factor)
        kn2_pub_bytes = _CoincurvePrivateKey(kn2["private_key"]).public_key.format(
            compressed=True
        )
        kn2_pub_hex = kn2_pub_bytes.hex()
        kn2_address = str(P2PKHBitcoinAddress.from_pubkey(kn2_pub_bytes))
        kn3 = derive_secure_path(kn2["private_key"], kn2["chain_code"], second_factor)
        kn3_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kn3["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )

        # Coinbase = unconfirmed KEL step from on-chain tip; coinbase_confirming
        # = its confirming sibling (template-only).  Counters continue the tip
        # so peers and get_latest never see a skipped KEL index.
        tip_counter = getattr(latest, "counter", None)
        tip_inception = getattr(latest, "inception_public_key_hash", None) or ""
        coinbase_counter = (tip_counter + 1) if tip_counter is not None else None
        confirming_counter = (tip_counter + 2) if tip_counter is not None else None

        # Use block.time so template assembly delay cannot push confirming
        # past TIME_TOLERANCE relative to the block header.
        confirming_time = int(getattr(block, "time", 0) or time.time())
        coinbase_confirming_txn = Transaction(
            txn_time=confirming_time,
            public_key=kn1_pub_hex,
            outputs=[{"to": kn2_address, "value": 0.0}],
            inputs=[],
            fee=0.0,
            masternode_fee=0.0,
            version=7,
            prerotated_key_hash=kn2_address,
            twice_prerotated_key_hash=kn3_address,
            public_key_hash=kn1_address,
            prev_public_key_hash=kn_address,
            relationship="",
            relationship_hash="",
            rid="",
            dh_public_key="",
            counter=confirming_counter,
            inception_public_key_hash=tip_inception or None,
        )
        coinbase_confirming_txn.hash = await coinbase_confirming_txn.generate_hash()
        coinbase_confirming_txn.transaction_signature = NodeKeyRotationManager._sign(
            kn1["private_key"].hex(),
            coinbase_confirming_txn.hash,
            pq_keypair=False,
        )
        # Template-only sibling of the coinbase.  Not coinbase=True (that would
        # reclassify it as UNCONFIRMED).  select_kel_chains must not discard it.
        coinbase_confirming_txn.template_kel = True

        block.private_key = kn["private_key"].hex()
        block.public_key = kn_pub_hex
        return ReanchorTriplet(
            coinbase_confirming=coinbase_confirming_txn,
            signer_private_key=kn["private_key"].hex(),
            signer_public_key=kn_pub_hex,
            coinbase_prerotated=kn1_address,
            coinbase_twice_prerotated=kn2_address,
            coinbase_public_key_hash=kn_address,
            coinbase_prev_public_key_hash=tip_prev_pkh,
            coinbase_counter=coinbase_counter,
            coinbase_inception_public_key_hash=tip_inception,
            kn1_private_key=kn1["private_key"].hex(),
            kn1_public_key=kn1_pub_hex,
            kn2_private_key=kn2["private_key"].hex(),
            kn2_public_key=kn2_pub_hex,
            kn2_chain_code=kn2["chain_code"].hex(),
            kn2_address=kn2_address,
        )

    async def _create_pq_inception(self, k0: dict, second_factor: str):
        """Build a post-fork v8 PQ KEL inception (no secp predecessor)."""
        from yadacoin.core import pqcrypto as _pqc
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.dualrotation import KELRotationElement
        from yadacoin.core.transaction import Output, Transaction

        config = self.config
        config.kel_anchor_private_key = k0["private_key"].hex()
        config.kel_anchor_chain_code = k0["chain_code"].hex()
        keys = self.pq_kel_keys_at(0, 4)
        if len(keys) < 4:
            raise RuntimeError("PQ KEL seed is unavailable for inception")
        p0, p1, p2, p3 = keys
        self._pq_private_key = p0[0]
        self.pq_public_key = p0[1].hex()
        config.pq_public_key = p0[1].hex()
        config.kel_anchor_public_key = p0[1].hex()
        config.kel_anchor_address = p0[2]

        username = getattr(config, "username", "") or ""
        announcement = None
        relationship_hash = ""
        if username.strip():
            username_sig = _pqc.mldsa_sign(username.encode("utf-8"), p0[0])
            announcement = IdentityAnnouncement(
                username=username,
                username_signature=username_sig,
                pq_public_key=p0[1].hex(),
            )
            relationship_hash = hashlib.sha256(
                announcement.to_string().encode("utf-8")
            ).hexdigest()

        rotations = [
            KELRotationElement(
                public_key_hash=p0[2],
                prerotated_key_hash=p1[2],
                twice_prerotated_key_hash=p2[2],
                prev_public_key_hash="",
            ),
            KELRotationElement(
                public_key_hash=p1[2],
                prerotated_key_hash=p2[2],
                twice_prerotated_key_hash=p3[2],
                public_key=p1[1].hex(),
                prev_public_key_hash=p0[2],
            ),
        ]
        txn = Transaction(
            txn_time=int(time.time()),
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=p0[1].hex(),
            pq_public_key=p0[1].hex(),
            inception_public_key_hash=p0[2],
            relationship=announcement or "",
            relationship_hash=relationship_hash,
            inputs=[],
            outputs=[Output(p1[2], 0.0)],
            rotations=rotations,
        )
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = _pqc.mldsa_sign(txn.hash.encode("utf-8"), p0[0])
        rotations[1].signature = _pqc.mldsa_sign(txn.hash.encode("utf-8"), p1[0])
        await txn.verify(
            block=getattr(config.LatestBlock, "block", None),
            check_kel=True,
            mempool=True,
            check_input_spent=False,
            check_multi_rotation=True,
        )
        await config.mongo.async_db.miner_transactions.replace_one(
            {"id": txn.transaction_signature},
            txn.to_dict(),
            upsert=True,
        )
        self._inception_txn_id = txn.transaction_signature
        config.app_log.info(
            "NodeKeyRotationManager: PQ inception created (txn_id=%s, address=%s).",
            txn.transaction_signature,
            p0[2],
        )
        if "node" in config.modes and getattr(config, "peer", None):
            try:
                async for peer_stream in config.peer.get_sync_peers():
                    await config.nodeShared.write_params(
                        peer_stream, "newtxn", {"transaction": txn.to_dict()}
                    )
                    if peer_stream.peer.protocol_version > 1:
                        config.nodeClient.retry_messages[
                            (
                                peer_stream.peer.rid,
                                "newtxn",
                                txn.transaction_signature,
                            )
                        ] = {"transaction": txn.to_dict()}
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: PQ inception broadcast error: %s", exc
                )
        return txn

    async def _create_inception(self, k0: dict, second_factor: str, k0_pub_hex: str):
        """Build and broadcast a zero-fee KEL inception transaction for K0.

        The node's identity (username, username_signature, host, port, peer_type)
        is embedded in the relationship field as an IdentityAnnouncement so that
        other nodes can resolve ``username → K0 public_key`` from the chain.
        """
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.transaction import Transaction

        config = self.config
        height = int(
            getattr(
                getattr(getattr(config, "LatestBlock", None), "block", None),
                "index",
                0,
            )
            or 0
        )
        if CHAIN.multi_rotation_fork_active(height):
            return await self._create_pq_inception(k0, second_factor)

        k0_priv_obj = _CoincurvePrivateKey(k0["private_key"])
        k0_pub_bytes = k0_priv_obj.public_key.format(compressed=True)
        k0_address = str(P2PKHBitcoinAddress.from_pubkey(k0_pub_bytes))

        # Anchor the active KEL signing key to K0 at inception time so all
        # signing operations and my_peer() present K0 immediately.
        config.kel_anchor_private_key = k0["private_key"].hex()
        config.kel_anchor_chain_code = k0["chain_code"].hex()
        config.kel_anchor_public_key = k0_pub_bytes.hex()
        config.kel_anchor_address = k0_address

        prerotated = derive_secure_path(
            k0["private_key"], k0["chain_code"], second_factor
        )
        pre_priv_obj = _CoincurvePrivateKey(prerotated["private_key"])
        pre_pub_bytes = pre_priv_obj.public_key.format(compressed=True)
        pre_address = str(P2PKHBitcoinAddress.from_pubkey(pre_pub_bytes))

        twice_prerot = derive_secure_path(
            prerotated["private_key"], prerotated["chain_code"], second_factor
        )
        twice_priv_obj = _CoincurvePrivateKey(twice_prerot["private_key"])
        twice_pub_bytes = twice_priv_obj.public_key.format(compressed=True)
        twice_address = str(P2PKHBitcoinAddress.from_pubkey(twice_pub_bytes))

        # Build the identity announcement to embed in the relationship field.
        # username_signature is computed once here with K0 and stored on-chain.
        config = self.config
        username = getattr(config, "username", "") or ""
        identity_rel_hash = ""
        announcement = None
        if username.strip():
            username_sig = NodeKeyRotationManager.generate_deterministic_signature(
                username
            )
            peer_type = (
                getattr(config, "peer_type", "service_provider") or "service_provider"
            )
            getattr(config, "serve_port", 443)
            http_protocol = (
                "https"
                if getattr(config, "ssl", None) and getattr(config.ssl, "port", None)
                else "http"
            )
            try:
                announcement = IdentityAnnouncement(
                    username=username,
                    username_signature=username_sig,
                    pq_public_key=(
                        self.pq_public_key if self._pq_commitments_active() else ""
                    ),
                )
                identity_rel_str = announcement.to_string()
                identity_rel_hash = (
                    hashlib.sha256(identity_rel_str.encode("utf-8")).digest().hex()
                )
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: could not build identity announcement: %s",
                    exc,
                )

        txn = Transaction(
            txn_time=int(time.time()),
            public_key=k0_pub_hex,
            outputs=[{"to": pre_address, "value": 0.0}],
            inputs=[],
            fee=0.0,
            masternode_fee=0.0,
            version=7,
            prerotated_key_hash=pre_address,
            twice_prerotated_key_hash=twice_address,
            public_key_hash=k0_address,
            prev_public_key_hash="",
            relationship=announcement or "",
            relationship_hash=identity_rel_hash,
            rid="",
            dh_public_key="",
        )
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(
            k0["private_key"].hex(),
            txn.hash,
            pq_keypair=False,
        )

        try:
            check_multi_rotation = CHAIN.multi_rotation_fork_active(
                getattr(
                    getattr(getattr(config, "LatestBlock", None), "block", None),
                    "index",
                    None,
                )
            )
            await txn.verify(
                check_kel=True,
                mempool=True,
                check_input_spent=False,
                check_multi_rotation=check_multi_rotation,
            )
        except Exception as exc:
            config.app_log.error(
                "NodeKeyRotationManager: inception failed verification, not submitting: %s",
                exc,
            )
            raise

        await config.mongo.async_db.miner_transactions.replace_one(
            {"id": txn.transaction_signature},
            txn.to_dict(),
            upsert=True,
        )

        self._inception_txn_id = txn.transaction_signature
        config.app_log.info(
            "NodeKeyRotationManager: inception transaction created and submitted to mempool "
            "(txn_id=%s, signing_address=%s).",
            txn.transaction_signature,
            k0_address,
        )

        if "node" in config.modes and getattr(config, "peer", None):
            try:
                async for peer_stream in config.peer.get_sync_peers():
                    await config.nodeShared.write_params(
                        peer_stream, "newtxn", {"transaction": txn.to_dict()}
                    )
                    if peer_stream.peer.protocol_version > 1:
                        config.nodeClient.retry_messages[
                            (peer_stream.peer.rid, "newtxn", txn.transaction_signature)
                        ] = {"transaction": txn.to_dict()}
            except Exception as exc:
                config.app_log.warning(
                    "NodeKeyRotationManager: inception broadcast error: %s", exc
                )
        return txn

    async def _try_finalise(
        self, depth: int, latest_pkh: str, k0: dict, second_factor: str
    ):
        """Update the active KEL signing key on config once the inception is
        confirmed on-chain.  The on-chain identity announcement is the
        canonical anchor.
        """
        self._update_active_kel_key(depth, latest_pkh, k0, second_factor)
        self._inception_complete = True

    def _update_active_kel_key(
        self, depth: int, latest_pkh: str, k0: dict, second_factor: str
    ):
        """Derive K_n (one step past the last on-chain KEL entry) and store it
        on config so all signing operations can use it immediately.

        *depth* is the total number of entries in the KEL (i.e. what
        ``len(kel)`` used to be — now derived from the tagged ``counter`` via
        ``get_latest`` without walking the whole chain), and *latest_pkh* is
        the latest entry's own ``public_key_hash`` (what ``kel[-1].public_key_hash``
        used to be).
        """
        config = self.config
        cur = k0
        for _ in range(depth):
            cur = derive_secure_path(
                cur["private_key"], cur["chain_code"], second_factor
            )

        kn_priv_obj = _CoincurvePrivateKey(cur["private_key"])
        kn_pub_bytes = kn_priv_obj.public_key.format(compressed=True)
        kn_pub_hex = kn_pub_bytes.hex()
        kn_address = str(P2PKHBitcoinAddress.from_pubkey(kn_pub_bytes))

        config.kel_anchor_private_key = cur["private_key"].hex()
        config.kel_anchor_chain_code = cur["chain_code"].hex()
        config.kel_anchor_public_key = kn_pub_hex
        config.kel_anchor_address = kn_address

        # Compute the KEL username_signature signed with K_n's private key so
        # that my_peer() can present the KEL key as the authoritative identity.
        # This must be recomputed each time K_n advances (re-anchor).
        username = getattr(config, "username", "") or ""
        if username.strip():
            try:
                config.kel_username_signature = (
                    NodeKeyRotationManager.generate_deterministic_signature(username)
                )
            except Exception as _exc:
                config.app_log.debug(
                    "NodeKeyRotationManager: could not compute kel_username_signature: %s",
                    _exc,
                )

        # Track the previous KEL entry's public_key_hash so ratchet
        # transactions can set prev_public_key_hash correctly.
        if latest_pkh:
            self._auth_ratchet_prev_pkh = latest_pkh

        config.app_log.info(
            "NodeKeyRotationManager: active KEL signing key updated "
            "(depth=%d, address=%s)",
            depth,
            kn_address,
        )

    async def _check_and_sweep_legacy_funds(self, latest):
        """Consolidate legacy-address UTXOs only when at the input limit.

        Funds may remain on the legacy node address.  A sweep to
        ``latest.prerotated_key_hash`` runs only when spendable UTXO count
        reaches ``CHAIN.MAX_INPUTS`` (100), so further spends would otherwise
        be blocked.  Below that threshold no automatic move is performed.

        UTXO selection includes mempool spends (``inc_mempool=True``) so a
        pending consolidation is not re-submitted.  A lock prevents concurrent
        PeriodicCallback runs from double-building the same spend.
        """
        config = self.config
        legacy_address = config.address
        sweep_target = latest.prerotated_key_hash
        max_inputs = CHAIN.MAX_INPUTS

        if legacy_address == sweep_target:
            return  # nothing to move

        if self._legacy_sweep_lock is None:
            self._legacy_sweep_lock = asyncio.Lock()

        if self._legacy_sweep_lock.locked():
            return  # another sweep attempt is already in progress

        async with self._legacy_sweep_lock:
            try:
                current_height = config.LatestBlock.block.index
                current_hash = config.LatestBlock.block.hash
            except Exception:
                return

            cached = self._kel_balance_cache.get(legacy_address)
            cache_valid = (
                cached is not None
                and cached["block_height"] == current_height
                and cached["block_hash"] == current_hash
            )

            if not cache_valid:
                utxos = []
                try:
                    async for (
                        utxo
                    ) in config.BU.get_wallet_unspent_transactions_for_spending(
                        legacy_address, inc_mempool=True
                    ):
                        utxos.append(utxo)
                        if len(utxos) >= max_inputs:
                            break
                except Exception as exc:
                    config.app_log.debug(
                        "NodeKeyRotationManager: legacy UTXO fetch error: %s", exc
                    )
                self._kel_balance_cache[legacy_address] = {
                    "utxos": utxos,
                    "block_height": current_height,
                    "block_hash": current_hash,
                }
            else:
                utxos = cached["utxos"]

            # Only consolidate when the wallet is at the chain input limit.
            if len(utxos) < max_inputs:
                return

            total = sum(
                sum(o["value"] for o in u["outputs"] if o["to"] == legacy_address)
                for u in utxos
            )

            if total <= 0:
                return

            if config.peer_type == PEER_TYPES.POOL.value:
                config.app_log.info(
                    "NodeKeyRotationManager: skipping legacy sweep for pool node."
                )
                return

            config.app_log.info(
                "NodeKeyRotationManager: consolidating %d UTXOs (%.8f YDA) from "
                "legacy address %s to KEL address %s",
                len(utxos),
                total,
                legacy_address,
                sweep_target,
            )
            submitted = await self._sweep_legacy_to_kel(
                sweep_target=sweep_target, total=total
            )
            # Keep an empty cache for this tip so the next poll does not re-log
            # and re-attempt while the mempool spend is still pending.  Tip
            # advance invalidates the cache and re-checks with inc_mempool=True.
            if submitted:
                self._kel_balance_cache[legacy_address] = {
                    "utxos": [],
                    "block_height": current_height,
                    "block_hash": current_hash,
                }
            else:
                self._kel_balance_cache.pop(legacy_address, None)

    async def _sweep_legacy_to_kel(self, sweep_target: str, total: float) -> bool:
        """Build and broadcast a transaction sweeping legacy address UTXOs to
        ``sweep_target``, signed by the derived K0 private key.

        Returns True when a txn was written to the mempool, False on failure.
        """
        from yadacoin.core.transaction import Transaction

        config = self.config
        k0 = getattr(self, "_k0", None) or {}
        k0_priv = k0.get("private_key")
        if not k0_priv:
            config.app_log.warning(
                "NodeKeyRotationManager: legacy sweep skipped — K0 private key unavailable"
            )
            return False
        k0_priv_hex = (
            k0_priv.hex() if isinstance(k0_priv, (bytes, bytearray)) else str(k0_priv)
        )
        k0_pub_hex = (
            _CoincurvePrivateKey.from_hex(k0_priv_hex)
            .public_key.format(compressed=True)
            .hex()
        )
        k0_addr = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(k0_pub_hex)))
        if config.address != k0_addr:
            config.app_log.warning(
                "NodeKeyRotationManager: legacy sweep skipped — config.address %s "
                "does not match derived K0 address %s",
                config.address,
                k0_addr,
            )
            return False
        try:
            txn = Transaction(
                txn_time=int(time.time()),
                public_key=k0_pub_hex,
                outputs=[{"to": sweep_target, "value": total}],
                inputs=[],
                fee=0.0,
                masternode_fee=0.0,
                version=7,
                prerotated_key_hash="",
                twice_prerotated_key_hash="",
                public_key_hash="",
                prev_public_key_hash="",
                relationship="",
                relationship_hash="",
                rid="",
                dh_public_key="",
            )
            await txn.do_money()

            if not txn.inputs:
                config.app_log.debug(
                    "NodeKeyRotationManager: legacy sweep skipped — no spendable inputs "
                    "(likely already reserved in mempool)"
                )
                return False

            txn.hash = await txn.generate_hash()
            txn.transaction_signature = NodeKeyRotationManager._sign(
                k0_priv_hex, txn.hash
            )
            try:
                txn.verify_signature(k0_addr)
            except Exception as exc:
                config.app_log.error(
                    "NodeKeyRotationManager: legacy sweep signature does not match K0; "
                    "refusing to submit: %s",
                    exc,
                )
                return False

            await config.mongo.async_db.miner_transactions.replace_one(
                {"id": txn.transaction_signature},
                txn.to_dict(),
                upsert=True,
            )

            config.app_log.info(
                "NodeKeyRotationManager: legacy sweep txn submitted (id=%s, to=%s, amount=%.8f)",
                txn.transaction_signature,
                sweep_target,
                total,
            )

            if "node" in config.modes:
                try:
                    async for peer_stream in config.peer.get_sync_peers():
                        await config.nodeShared.write_params(
                            peer_stream, "newtxn", {"transaction": txn.to_dict()}
                        )
                        if peer_stream.peer.protocol_version > 1:
                            config.nodeClient.retry_messages[
                                (
                                    peer_stream.peer.rid,
                                    "newtxn",
                                    txn.transaction_signature,
                                )
                            ] = {"transaction": txn.to_dict()}
                except Exception as exc:
                    config.app_log.warning(
                        "NodeKeyRotationManager: legacy sweep broadcast error: %s", exc
                    )
            return True
        except Exception as exc:
            config.app_log.error("NodeKeyRotationManager: legacy sweep failed: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Signing
    # ------------------------------------------------------------------

    @classmethod
    def generate_deterministic_signature(cls, message: str):
        config = Config()
        if not hasattr(config, "kel_anchor_private_key"):
            return ""
        key = PrivateKey.from_hex(config.kel_anchor_private_key)
        signature = key.sign(message.encode("utf-8"))
        return base64.b64encode(signature).decode("utf-8")

    @staticmethod
    def _sign(private_key: str, message: str, pq_keypair=None) -> str:
        """Sign with secp256k1 only (hedged RFC 6979 + OS entropy).

        v7 transactions and blocks are secp-only; v8 uses ML-DSA directly.
        ``pq_keypair`` is accepted for compatibility with older callers but is
        intentionally ignored: hybrid signatures are never emitted.
        """
        nonce_data = _ffi.from_buffer(os.urandom(32))
        key = _CoincurvePrivateKey.from_hex(private_key)
        signature = key.sign(
            message.encode("utf-8"), custom_nonce=(_ffi.NULL, nonce_data)
        )
        return base64.b64encode(signature).decode("utf-8")

    async def generate_signature(self, message: str) -> str:
        """Sign *message* with the node's current KEL tip key.

        Delegates to ``advance_auth_ratchet``, which already maintains
        ``self._auth_ratchet_key`` as the authoritative next-unused key by
        tracking all three collections (blocks, miner_transactions,
        key_event_log) at init time and advancing in memory from there.
        No redundant DB derivation needed here.
        """
        if self._v8_kel_height_active():
            from yadacoin.core import pqcrypto as _pqc

            built = await self.advance_auth_ratchet_v8()
            p0 = built["pq_keys"][0]
            return p0[1].hex(), _pqc.mldsa_sign(message.encode("utf-8"), p0[0])
        priv, _pub, _conf_priv, _conf_pub, tpkh = await self.advance_auth_ratchet()
        return _pub, self._sign(priv, message, pq_keypair=False)


# ---------------------------------------------------------------------------
# Internal utilities
# ---------------------------------------------------------------------------


def _fatal(message: str) -> None:
    """Print message to stderr and exit the process.

    If NodeKeyRotationManager._TEST_MODE is set, raises RuntimeError
    instead of exiting so test harnesses can assert on the message.
    """
    print(message, file=sys.stderr)
    if getattr(NodeKeyRotationManager, "_TEST_MODE", False):
        raise RuntimeError(message)
    sys.exit(1)
