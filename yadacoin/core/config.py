"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import binascii
import hashlib
import json
import secrets
from time import time

import base58
import requests
from bip32utils import BIP32Key
from bitcoin import core
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey, PublicKey
from mnemonic import Mnemonic

from yadacoin import min_version, version
from yadacoin.core.crypt import RIPEMD160
from yadacoin.enums.modes import MODES

core.Hash160 = RIPEMD160.ripemd160
hashlib.ripemd160 = RIPEMD160.ripemd160


class Config:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(Config, cls).__new__(cls)
        return cls._instance

    def __init__(self, config=None):
        if hasattr(self, "initialized"):
            return
        self.initialized = True
        self.start_time = int(time())
        # Operator cookie/JWT issued before this process started is invalid.
        self.operator_session_epoch = time()
        # Process-local grant for operator routes before wallet sign-in.
        self.operator_access_code = secrets.token_urlsafe(32)
        self.modes = config.get(
            "modes",
            [
                MODES.NODE.value,
                MODES.WEB.value,
            ],
        )
        self.root_app = config.get("root_app", "")
        self.disabled_plugins = config.get("disabled_plugins", []) or []
        self.seed = config.get("seed", "")
        self.xprv = config.get("xprv", "")
        self.username = config.get("username", "")
        self.keymanager_context_allowlist = (
            config.get("keymanager_context_allowlist", []) or []
        )
        self.sia_app_key = config.get("sia_app_key", "") or ""
        self.sia_indexer_url = config.get("sia_indexer_url", "") or ""
        self.second_factor_file = config.get("second_factor_file", "") or ""
        self.username_signature = config.get("username_signature", "")
        self.network = config.get("network", "mainnet")
        self.ssl = SSLConfig.from_dict(config.get("ssl"))
        self.origin = config.get("origin", False)
        self.max_inbound = config.get("max_inbound", 10)
        self.max_outbound = config.get("max_outbound", 10)
        self.public_key = config["public_key"]
        self.address = str(
            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(self.public_key))
        )

        self.private_key = config["private_key"]
        self.wif = self.to_wif(self.private_key)

        self.mongodb_host = config["mongodb_host"]
        self.database = config["database"]
        self.site_database = config["site_database"]
        if config["peer_host"] == "0.0.0.0" or config["peer_host"] == "localhost":
            raise Exception(
                "Cannot use localhost or 0.0.0.0, must specify public ipv4 address"
            )
        if config["peer_host"] == "[my public ip]":
            raise Exception(
                "Please configure your peer_post to your public ipv4 address"
            )
        if ":" in config["peer_host"]:
            raise Exception(
                "IPv6 addresses are not supported for peer_host, must specify a public IPv4 address"
            )
        self.peer_host = config["peer_host"]
        self.peer_port = config["peer_port"]
        self.peer_type = config.get("peer_type", "user")
        self.serve_host = config["serve_host"]
        self.serve_port = config["serve_port"]
        self.callbackurl = config["callbackurl"]
        self.sia_api_key = config.get("sia_api_key")
        self.jwt_public_key = config.get("jwt_public_key")
        self.post_peer = config.get("post_peer", True)
        self.extended_status = config.get("extended_status", False)
        self.peers_seed = config.get(
            "peers_seed", []
        )  # not used, superceeded by config/seed.json
        self.api_whitelist = config.get("api_whitelist", [])
        self.force_broadcast_to = config.get("force_broadcast_to", [])
        self.outgoing_blacklist = config.get("outgoing_blacklist", [])
        # Do not try to test or connect to ourselves.
        self.outgoing_blacklist.append(self.serve_host)
        self.outgoing_blacklist.append("{}:{}".format(self.peer_host, self.peer_port))
        self.protocol_version = 5
        self.node_version = version
        self.min_supported_version = min_version
        # Config also serves as backbone storage for all singleton helpers used by the components.
        self.mongo = None
        self.consensus = None
        self.peers = None
        self.BU = None
        self.GU = None
        self.SIO = None
        self.debug = False
        self.log_level = config.get("log_level", "INFO")
        self.mp = None
        self.pp = None
        self.stratum_pool_port = config.get("stratum_pool_port", 3333)
        self.stratum_pool_tls = config.get("stratum_pool_tls", False)
        self.stratum_pool_tls_certfile = config.get("stratum_pool_tls_certfile", "")
        self.stratum_pool_tls_keyfile = config.get("stratum_pool_tls_keyfile", "")
        self.stratum_pool_tls_cafile = config.get("stratum_pool_tls_cafile", "")
        self.proxy_port = config.get("proxy_port", 8080)
        self.wallet_host_port = config.get(
            "wallet_host_port", "http://localhost:{}".format(config["serve_port"])
        )
        self.websocket_host_port = config.get(
            "websocket_host_port", "ws://localhost:{}".format(config["serve_port"])
        )
        self.credits_per_share = config.get("credits_per_share", 5)
        self.shares_required = config.get("shares_required", False)
        self.pool_payout = config.get("pool_payout", False)
        self.pool_take = config.get("pool_take", 0.01)
        self.payout_frequency = config.get("payout_frequency", 6)
        self.max_payout_batches_per_block = config.get(
            "max_payout_batches_per_block", 20
        )
        self.max_miners = config.get("max_miners", 100)
        self.max_peers = config.get("max_peers", 20)
        self.pool_diff = config.get("pool_diff", 100000)

        self.transactions_combining_wait = config.get(
            "transactions_combining_wait", 3600
        )
        self.combined_address = config.get("combined_address", self.address)

        self.restrict_graph_api = config.get("restrict_graph_api", False)

        self.skynet_url = config.get("skynet_url", "")
        self.skynet_api_key = config.get("skynet_api_key", "")

        self.web_jwt_expiry = config.get("web_jwt_expiry", 23040)

        self.email = EmailConfig.from_dict(config.get("email"))

        from yadacoin.core.notifications import LocalNotifier, NotificationConfig

        self._notification_cfg = NotificationConfig.from_dict(
            config.get("notifications")
        )
        # LocalNotifier is wired up after address is finalised (already set above)
        self.notifier = LocalNotifier(self._notification_cfg, self.address)

        self.dns_resolvers = config.get("dns_resolvers", [])
        self.dns_bypass_ips = config.get("dns_bypass_ips", [])

        self.peers_wait = config.get("peers_wait", 30)
        self.status_wait = config.get("status_wait", 10)
        self.txn_queue_processor_wait = config.get("txn_queue_processor_wait", 1)
        self.block_queue_processor_wait = config.get("block_queue_processor_wait", 1)
        self.block_checker_wait = config.get("block_checker_wait", 1)
        self.message_sender_wait = config.get("message_sender_wait", 40)
        self.pool_payer_wait = config.get("pool_payer_wait", 110)
        self.cache_validator_wait = config.get("cache_validator_wait", 3550)
        self.mempool_cleaner_wait = config.get("mempool_cleaner_wait", 1200)
        self.mempool_sender_wait = config.get("mempool_sender_wait", 180)
        self.nonce_processor_wait = config.get("nonce_processor_wait", 1)

        self.mongo_query_timeout = config.get("mongo_query_timeout") or None
        self.http_request_timeout = config.get("http_request_timeout", 3000)

        self.masternode_fee_minimum = config.get("masternode_fee_minimum", 1)
        self.balance_min_utxo = config.get("balance_min_utxo", 1)

        # ── Content Takedown Policy ────────────────────────────────────────────
        # Controls how this node responds to ContentTakedownAnnouncement txns.
        #
        # auto_comply      : clear the relationship field immediately when any
        #                    of these reason codes is encountered.  Defaults to
        #                    ALL known reason codes — nodes comply by default.
        # comply_and_save  : clear the relationship field AND archive the
        #                    original value in content_takedown_archive for
        #                    later human review.  Empty by default — operators
        #                    must explicitly opt in via config.json.
        # no_comply        : ignore the request for these reason codes.
        #                    Empty by default — operators must explicitly opt
        #                    out of compliance via config.json.  A code listed
        #                    here takes precedence over auto_comply and
        #                    comply_and_save.
        from yadacoin.core.contenttakedown import (
            DEFAULT_AUTO_COMPLY,
            DEFAULT_COMPLY_AND_SAVE,
            DEFAULT_NO_COMPLY,
        )

        _policy = config.get("content_takedown_policy", {})
        self.content_takedown_auto_comply: frozenset = frozenset(
            _policy.get("auto_comply", list(DEFAULT_AUTO_COMPLY))
        )
        self.content_takedown_comply_and_save: frozenset = frozenset(
            _policy.get("comply_and_save", list(DEFAULT_COMPLY_AND_SAVE))
        )
        self.content_takedown_no_comply: frozenset = frozenset(
            _policy.get("no_comply", list(DEFAULT_NO_COMPLY))
        )

        self.livestream_ingest_url = config.get("livestream_ingest_url", "") or ""
        self.livestream_playback_url = config.get("livestream_playback_url", "") or ""
        self.age_credential_issuers = list(config.get("age_credential_issuers") or [])
        self.obs_websocket_host = (
            config.get("obs_websocket_host", "127.0.0.1") or "127.0.0.1"
        )
        self.obs_websocket_port = int(config.get("obs_websocket_port", 4455) or 4455)
        self.obs_websocket_password = config.get("obs_websocket_password", "") or ""
        self.capabilities = config.get("capabilities") or {}

        for key, val in config.items():
            if not hasattr(self, key):
                setattr(self, key, val)

    async def on_new_block(self, block):
        """Dispatcher for the new bloc event
        This is called with a block object when we insert a new one in the chain."""
        # A newly accepted block can change any key event log (new rotation,
        # confirming, or recovery entries).  KEL tagging in Mongo is the
        # source of truth now; no in-memory cache to clear.
        # Update BU
        # We can either invalidate, or directly set the block as cached one.
        # self.BU.invalidate_last_block()
        block_dict = block.to_dict()
        self.BU.set_latest_block(block_dict)  # Warning, this is a dict, not a Block!
        if self.mp:
            await self.mp.refresh()
        await self.notifier.notify_new_block(block)

    async def get_status(self):
        pool_status = "N/A"
        if hasattr(self, "pool_server"):
            pool_status = await self.pool_server.status()
        m, s = divmod(int(time() - self.start_time), 60)
        h, m = divmod(m, 60)
        wsinbound_num_peers = 0
        for y in list(self.websocketServer.inbound_streams.values()):
            wsinbound_num_peers += len(y)
        wsinbound_num_peers_pending = 0
        for y in list(self.websocketServer.inbound_pending.values()):
            wsinbound_num_peers_pending += len(y)
        inbound_num_peers = 0
        for y in list(self.nodeServer.inbound_streams.values()):
            inbound_num_peers += len(y)
        inbound_num_peers_pending = 0
        for y in list(self.nodeServer.inbound_pending.values()):
            inbound_num_peers_pending += len(y)
        outbound_num_peers = 0
        for y in list(self.nodeClient.outbound_streams.values()):
            outbound_num_peers += len(y)
        outbound_num_peers_ignored = 0
        for y in list(self.nodeClient.outbound_ignore.values()):
            outbound_num_peers_ignored += len(y)
        outbound_num_peers_pending = 0
        for y in list(self.nodeClient.outbound_pending.values()):
            outbound_num_peers_pending += len(y)
        status = {
            "version": ".".join([str(x) for x in self.node_version]),
            "protocol_version": self.protocol_version,
            "network": self.network,
            "peer_type": self.peer_type,
            "username": self.username,
            "websocket_inbound_peers": wsinbound_num_peers,
            "websocket_inbound_pending": wsinbound_num_peers_pending,
            "inbound_peers": inbound_num_peers,
            "inbound_pending": inbound_num_peers_pending,
            "outbound_peers": outbound_num_peers,
            "outbound_ignore": outbound_num_peers_ignored,
            "outbound_pending": outbound_num_peers_pending,
            "pool": pool_status,
            "uptime": "{:d}:{:02d}:{:02d}".format(h, m, s),
            "height": self.LatestBlock.block.index,
            "capabilities": getattr(self, "capabilities", None) or {},
        }
        return status

    def get_identity(self):
        """Stable public identity for clients / WebSocket connect.

        Must be a verifying (username, username_signature, public_key) tuple.
        Prefer KEL K0 when available; never mix BIP32 master pubkey with a
        K0-signed username_signature (that breaks /websocket connect).
        """
        import base64

        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CcPrivateKey
        from coincurve import verify_signature

        username = (self.username or "").strip()
        username_signature = self.username_signature or ""
        public_key = self.public_key or ""
        address = self.address or ""

        inception = getattr(self, "inception", None)
        if inception is not None:
            rel = getattr(inception, "relationship", None)
            if rel is not None:
                uname = getattr(rel, "username", None) or (
                    rel.get("username") if isinstance(rel, dict) else None
                )
                usig = getattr(rel, "username_signature", None) or (
                    rel.get("username_signature") if isinstance(rel, dict) else None
                )
                if uname:
                    username = uname
                if usig:
                    username_signature = usig
            ipub = getattr(inception, "public_key", None)
            if ipub:
                public_key = ipub
            ipkh = getattr(inception, "public_key_hash", None)
            if ipkh:
                address = ipkh

        # Prefer derived K0 from kel_manager when present (authoritative)
        kel_manager = getattr(self, "kel_manager", None)
        k0 = getattr(kel_manager, "_k0", None) if kel_manager is not None else None
        if isinstance(k0, dict) and k0.get("private_key") is not None:
            try:
                pk = CcPrivateKey(k0["private_key"])
                k0_pub = pk.public_key.format(compressed=True).hex()
                public_key = k0_pub
                address = str(
                    P2PKHBitcoinAddress.from_pubkey(
                        pk.public_key.format(compressed=True)
                    )
                )
                # Ensure signature verifies against K0; re-sign if stale/mismatched
                ok = False
                if username and username_signature:
                    try:
                        ok = bool(
                            verify_signature(
                                base64.b64decode(username_signature),
                                username.encode("utf-8"),
                                bytes.fromhex(k0_pub),
                            )
                        )
                    except Exception:
                        ok = False
                if not ok and username:
                    username_signature = base64.b64encode(
                        pk.sign(username.encode("utf-8"))
                    ).decode("utf-8")
            except Exception:
                pass

        return {
            "username": username,
            "username_signature": username_signature,
            "public_key": public_key,
            "address": address,
        }

    @classmethod
    def generate(
        cls,
        xprv=None,
        prv=None,
        seed=None,
        child=None,
        username=None,
        mongodb_host=None,
        db_name=None,
    ):
        mnemonic = Mnemonic("english")
        # generate 12 word mnemonic seed
        if not seed and not xprv and not prv:
            seed = mnemonic.generate(256)
        private_key = None
        if seed:
            # create new wallet
            entropy = mnemonic.to_entropy(seed)
            key = BIP32Key.fromEntropy(entropy)
            private_key = key.PrivateKey().hex()
            extended_key = key.ExtendedKey()
            public_key = (
                PublicKey.from_point(key.K.pubkey.point.x(), key.K.pubkey.point.y())
                .format()
                .hex()
            )
            address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))

        if prv:
            key = PrivateKey.from_hex(prv)
            private_key = key.to_hex()
            extended_key = ""
            public_key = key.public_key.format().hex()
            address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))

        if xprv:
            key = BIP32Key.fromExtendedKey(xprv)
            private_key = key.PrivateKey().hex()
            extended_key = key.ExtendedKey()
            public_key = (
                PublicKey.from_point(key.K.pubkey.point.x(), key.K.pubkey.point.y())
                .format()
                .hex()
            )
            address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))

        if xprv and child:
            for x in child:
                key = key.ChildKey(int(x))
                private_key = key.PrivateKey().hex()
                public_key = (
                    PublicKey.from_point(key.K.pubkey.point.x(), key.K.pubkey.point.y())
                    .format()
                    .hex()
                )
                address = str(
                    P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key))
                )

        if not private_key:
            raise Exception("No key")

        try:
            import ipaddress
            import urllib.request

            raw = (
                urllib.request.urlopen("https://4.ident.me", timeout=5)
                .read()
                .decode("utf8")
                .strip()
            )
            # Validate that the response is a valid IPv4 address only
            addr = ipaddress.ip_address(raw)
            if addr.version != 4 or addr.is_private or addr.is_loopback:
                raise ValueError(f"Unexpected IP from ident.me: {raw!r}")
            peer_host = str(addr)
        except:
            peer_host = ""

        return cls(
            {
                "modes": ["node", "web", "pool"],
                "root_app": "",
                "seed": seed or "",
                "xprv": extended_key or "",
                "private_key": private_key,
                "wif": cls.generate_wif(private_key),
                "public_key": public_key,
                "address": address,
                "api_whitelist": [],
                "serve_host": "0.0.0.0",
                "serve_port": 8001,
                "ssl": SSLConfig().to_dict(),
                "origin": "",
                "sia_api_key": "",
                "post_peer": False,
                "peer_host": peer_host,
                "peer_port": 8000,
                "peer_type": "user",
                "peer": "http://localhost:8000",
                "callbackurl": "http://0.0.0.0:8001/create-relationship",
                "jwt_public_key": None,
                "database": db_name or "yadacoin",
                "site_database": db_name + "site" if db_name else "yadacoinsite",
                "mongodb_host": mongodb_host or "localhost",
                "mixpanel": "",
                "username": username or "",
                "network": "mainnet",
                "wallet_host_port": "http://localhost:8001",
                "websocket_host_port": "ws://localhost:8001",
                "credits_per_share": 5,
                "shares_required": False,
                "pool_payout": False,
                "pool_take": 0.01,
                "payout_frequency": 6,
                "max_payout_batches_per_block": 20,
                "max_miners": 100,
                "max_peers": 20,
                "pool_diff": 100000,
                "restrict_graph_api": False,
                "email": EmailConfig().to_dict(),
                "skynet_url": "",
                "skynet_api_key": "",
                "web_jwt_expiry": 23040,
                "proxy_port": 8080,
                "stratum_pool_tls": False,
                "stratum_pool_tls_certfile": "",
                "stratum_pool_tls_keyfile": "",
                "stratum_pool_tls_cafile": "",
                "dns_resolvers": [],
                "dns_bypass_ips": [],
                "masternode_fee_minimum": 1,
                "balance_min_utxo": 1,
                "log_level": "INFO",
            }
        )

    @classmethod
    def from_dict(cls, config):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cls.modes = config.get("modes", ["node", "web", "pool"])
        cls.root_app = config.get("root_app", "")
        cls.seed = config.get("seed", "")
        cls.xprv = config.get("xprv", "")
        cls.username = config.get("username", "")
        cls.second_factor_file = config.get("second_factor_file", "") or ""
        cls.ssl = SSLConfig.from_dict(config.get("ssl"))
        cls.origin = config.get("origin", True)
        cls.network = config.get("network", "mainnet")
        cls.public_key = config["public_key"]
        cls.address = str(
            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(cls.public_key))
        )

        cls.private_key = config["private_key"]
        cls.wif = cls.generate_wif(cls.private_key)
        cls.username_signature = (
            NodeKeyRotationManager.generate_deterministic_signature(cls.username)
        )

        cls.api_whitelist = config.get("api_whitelist", [])
        cls.mongodb_host = config["mongodb_host"]
        cls.database = config["database"]
        cls.site_database = config["site_database"]
        if config["peer_host"] == "0.0.0.0" or config["peer_host"] == "localhost":
            raise Exception(
                "cannot use localhost or 0.0.0.0, must specify public ipv4 address"
            )
        if config["peer_host"] == "[my public ip]":
            raise Exception(
                "please configure your peer_post to your public ipv4 address"
            )
        if ":" in config["peer_host"]:
            raise Exception(
                "IPv6 addresses are not supported for peer_host, must specify a public IPv4 address"
            )
        cls.peer_host = config["peer_host"]
        cls.peer_port = config["peer_port"]
        cls.peer_type = config.get("peer_type")
        cls.serve_host = config["serve_host"]
        cls.serve_port = config["serve_port"]
        cls.callbackurl = config["callbackurl"]
        cls.jwt_public_key = config.get("jwt_public_key")
        cls.sia_api_key = config.get("sia_api_key")
        cls.wallet_host_port = config.get("wallet_host_port")
        cls.websocket_host_port = config.get("websocket_host_port")
        cls.credits_per_share = config.get("credits_per_share", 5)
        cls.shares_required = config.get("shares_required", False)
        cls.pool_payout = config.get("pool_payout", False)
        cls.pool_take = config.get("pool_take", 0.01)
        cls.payout_frequency = config.get("payout_frequency", 6)
        cls.max_payout_batches_per_block = config.get(
            "max_payout_batches_per_block", 20
        )
        cls.max_miners = config.get("max_miners", 100)
        cls.max_peers = config.get("max_peers", 20)
        cls.pool_diff = config.get("pool_diff", 100000)
        cls.stratum_pool_port = config.get("stratum_pool_port", 3333)
        cls.stratum_pool_tls = config.get("stratum_pool_tls", False)
        cls.stratum_pool_tls_certfile = config.get("stratum_pool_tls_certfile", "")
        cls.stratum_pool_tls_keyfile = config.get("stratum_pool_tls_keyfile", "")
        cls.stratum_pool_tls_cafile = config.get("stratum_pool_tls_cafile", "")

        cls.transactions_combining_wait = config.get(
            "transactions_combining_wait", 3600
        )
        cls.combined_address = config.get("combined_address", cls.address)

        cls.restrict_graph_api = config.get("restrict_graph_api", False)

        cls.skynet_url = config.get("skynet_url", "")
        cls.skynet_api_key = config.get("skynet_api_key", "")

        cls.web_jwt_expiry = config.get("web_jwt_expiry", 23040)

        email = config.get("email", False)
        if email:
            cls.email = EmailConfig.from_dict(email)

        cls.proxy_port = config.get("proxy_port", 8080)
        cls.dns_resolvers = config.get("dns_resolvers", [])
        cls.dns_bypass_ips = config.get("dns_bypass_ips", [])

        cls.peers_wait = config.get("peers_wait", 30)
        cls.status_wait = config.get("status_wait", 10)
        cls.txn_queue_processor_wait = config.get("txn_queue_processor_wait", 1)
        cls.block_queue_processor_wait = config.get("block_queue_processor_wait", 1)
        cls.block_checker_wait = config.get("block_checker_wait", 1)
        cls.message_sender_wait = config.get("message_sender_wait", 40)
        cls.pool_payer_wait = config.get("pool_payer_wait", 110)
        cls.cache_validator_wait = config.get("cache_validator_wait", 3550)
        cls.mempool_cleaner_wait = config.get("mempool_cleaner_wait", 1200)
        cls.mempool_sender_wait = config.get("mempool_sender_wait", 180)
        cls.nonce_processor_wait = config.get("nonce_processor_wait", 1)

        cls.mongo_query_timeout = config.get("mongo_query_timeout") or None
        cls.http_request_timeout = config.get("http_request_timeout", 3000)

        cls.masternode_fee_minimum = config.get("masternode_fee_minimum", 1)
        cls.balance_min_utxo = config.get("balance_min_utxo", 1)
        cls.log_level = config.get("log_level", "INFO")

    @staticmethod
    def address_is_valid(address):
        if isinstance(address, str) and address.lower().startswith("yada1"):
            from yadacoin.core.pqaddress import is_pq_address

            if is_pq_address(address):
                return True
        try:
            decoded = base58.b58decode(address)
            if len(decoded) < 4:
                return False
            payload = decoded[:-4]
            checksum = decoded[-4:]
            # Double SHA-256 hash
            hash1 = hashlib.sha256(payload).digest()
            hash2 = hashlib.sha256(hash1).digest()
            calculated_checksum = hash2[:4]
            return checksum == calculated_checksum
        except Exception:
            return False

    def get_username_signature(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        return NodeKeyRotationManager.generate_deterministic_signature(self.username)

    def to_wif(self, private_key):
        private_key_static = private_key
        extended_key = "80" + private_key_static + "01"
        first_sha256 = hashlib.sha256(binascii.unhexlify(extended_key)).hexdigest()
        second_sha256 = hashlib.sha256(binascii.unhexlify(first_sha256)).hexdigest()
        final_key = extended_key + second_sha256[:8]
        wif = base58.b58encode(binascii.unhexlify(final_key)).decode("utf-8")
        return wif

    @classmethod
    def generate_wif(cls, private_key):
        private_key_static = private_key
        extended_key = "80" + private_key_static + "01"
        first_sha256 = hashlib.sha256(binascii.unhexlify(extended_key)).hexdigest()
        second_sha256 = hashlib.sha256(binascii.unhexlify(first_sha256)).hexdigest()
        final_key = extended_key + second_sha256[:8]
        wif = base58.b58encode(binascii.unhexlify(final_key)).decode("utf-8")
        return wif

    async def get_price_at_time(self, txn_time, coin="yadacoin"):
        lte = await self.mongo.async_site_db.coingecko_spot_rates.find_one(
            {"time": {"$lte": txn_time}, coin: {"$exists": True}}, sort=[("time", -1)]
        )
        gte = await self.mongo.async_site_db.coingecko_spot_rates.find_one(
            {"time": {"$gte": txn_time}, coin: {"$exists": True}}, sort=[("time", 1)]
        )
        return lte[coin]["usd"], gte[coin]["usd"]

    async def get_highest_price(self, coin="yadacoin"):
        highest = None
        async for x in self.mongo.async_site_db.coingecko_spot_rates.find(
            {"time": {"$gte": time() - (3600 * 4)}, coin: {"$exists": True}}
        ):
            if highest is None or x[coin]["usd"] > highest:
                highest = x[coin]["usd"]
        return highest

    async def get_lowest_price(self, coin="yadacoin"):
        lowest = None
        async for x in self.mongo.async_site_db.coingecko_spot_rates.find(
            {"time": {"$gte": time() - (3600 * 4)}, coin: {"$exists": True}}
        ):
            if lowest is None or x[coin]["usd"] < lowest:
                lowest = x[coin]["usd"]
        return lowest

    async def refresh_price(self, coin="yadacoin"):
        async def get_ticker():
            r = requests.get(
                f"https://api.coingecko.com/api/v3/simple/price?ids={coin}&vs_currencies=usd"
            )
            if r.status_code == 200:
                result = r.json()
                result["time"] = time()
                await self.mongo.async_site_db.coingecko_spot_rates.insert_one(result)

        if not hasattr(self, "ticker"):
            await get_ticker()
            self.last_update = time()

        if (time() - self.last_update) > (600 * 6):
            await get_ticker()
            self.last_update = time()

    def to_json(self, include_sensitive=False):
        return json.dumps(self.to_dict(include_sensitive=include_sensitive), indent=4)

    def to_dict(self, include_sensitive=False):
        d = {
            "modes": self.modes,
            "root_app": self.root_app,
            "public_key": self.public_key,
            "address": self.address,
            "username_signature": self.username_signature,
            "mongodb_host": self.mongodb_host,
            "api_whitelist": self.api_whitelist,
            "username": self.username,
            "second_factor_file": getattr(self, "second_factor_file", "") or "",
            "network": self.network,
            "database": self.database,
            "site_database": self.site_database,
            "peer_host": self.peer_host,
            "peer_port": self.peer_port,
            "peer_type": self.peer_type,
            "serve_host": self.serve_host,
            "serve_port": self.serve_port,
            "ssl": self.ssl.to_dict(),
            "origin": self.origin,
            "sia_api_key": self.sia_api_key,
            "jwt_public_key": self.jwt_public_key,
            "callbackurl": self.callbackurl,
            "wallet_host_port": self.wallet_host_port,
            "websocket_host_port": self.websocket_host_port,
            "credits_per_share": self.credits_per_share,
            "shares_required": self.shares_required,
            "pool_payout": self.pool_payout,
            "pool_take": self.pool_take,
            "payout_frequency": self.payout_frequency,
            "max_payout_batches_per_block": getattr(
                self, "max_payout_batches_per_block", 20
            ),
            "max_miners": self.max_miners,
            "max_peers": self.max_peers,
            "restrict_graph_api": self.restrict_graph_api,
            "email": self.email.to_dict(),
            "skynet_url": self.skynet_url,
            "skynet_api_key": self.skynet_api_key,
            "web_jwt_expiry": self.web_jwt_expiry,
            "stratum_pool_port": self.stratum_pool_port,
            "stratum_pool_tls": self.stratum_pool_tls,
            "stratum_pool_tls_certfile": self.stratum_pool_tls_certfile,
            "stratum_pool_tls_keyfile": self.stratum_pool_tls_keyfile,
            "stratum_pool_tls_cafile": self.stratum_pool_tls_cafile,
            "proxy_port": self.proxy_port,
            "dns_resolvers": self.dns_resolvers,
            "dns_bypass_ips": self.dns_bypass_ips,
            "masternode_fee_minimum": self.masternode_fee_minimum,
            "balance_min_utxo": self.balance_min_utxo,
            "log_level": self.log_level,
        }
        if include_sensitive:
            d.update(
                {
                    "private_key": self.private_key,
                    "wif": self.wif,
                    "seed": getattr(self, "seed", ""),
                    "xprv": getattr(self, "xprv", ""),
                }
            )
        return d


class EmailConfig:
    username = ""
    password = ""
    smtp_server = ""
    smtp_port = 587

    def is_valid(self):
        return self.username and self.password and self.smtp_server and self.smtp_port

    @staticmethod
    def from_dict(email_config):
        if not isinstance(email_config, dict):
            email_config = {}
        inst = EmailConfig()
        inst.username = email_config.get("username")
        inst.password = email_config.get("password")
        inst.smtp_server = email_config.get("smtp_server")
        inst.smtp_port = email_config.get("smtp_port")
        return inst

    def to_dict(self):
        return {
            "username": self.username,
            "password": self.password,
            "smtp_server": self.smtp_server,
            "smtp_port": self.smtp_port,
        }


class SSLConfig:
    ca_file = ""
    cert_file = ""
    key_file = ""
    port = 443
    common_name = ""

    def is_valid(self):
        return self.ca_file and self.key_file and self.cert_file and self.port

    @staticmethod
    def from_dict(ssl_config):
        if not isinstance(ssl_config, dict):
            ssl_config = {}
        inst = SSLConfig()
        inst.ca_file = ssl_config.get("cafile")
        inst.cert_file = ssl_config.get("certfile")
        inst.key_file = ssl_config.get("keyfile")
        inst.port = ssl_config.get("port")
        inst.common_name = ssl_config.get("common_name")
        inst.email = ssl_config.get("email") or ""
        return inst

    def to_dict(self):
        return {
            "cafile": self.ca_file,
            "certfile": self.cert_file,
            "keyfile": self.key_file,
            "port": self.port,
            "common_name": self.common_name,
            "email": getattr(self, "email", "") or "",
        }


# Module-level CONFIG reference, set by the application or tests before use.
CONFIG = None
