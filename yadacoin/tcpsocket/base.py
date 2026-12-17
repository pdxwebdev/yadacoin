"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""
from __future__ import annotations


import asyncio
import base64
import contextvars
import json
import logging
import socket
import time
import zlib
from datetime import timedelta
from traceback import format_exc
from uuid import uuid4

from coincurve import verify_signature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import mlkem as _mlkem
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from tornado.iostream import StreamClosedError
from tornado.log import LogFormatter
from tornado.tcpclient import TCPClient
from tornado.tcpserver import TCPServer
from tornado.util import TimeoutError

from yadacoin.core.config import Config


class ProtocolVersionTooLowError(Exception):
    """Raised when a peer announces a protocol version below the minimum."""


# ---------------------------------------------------------------------------
# Peer-aware logging
# ---------------------------------------------------------------------------
#
# The Tornado pretty logger prefix looks like ``[I 260712 03:19:57 node:1026]``.
# To attribute log lines to the peer they belong to, the tcpsocket server and
# client loops set a context-local label (the peer's username, falling back to
# its host, then ``(blank)``).  Only these loops set it, so log lines emitted
# from other modules keep the default empty label.

peer_label_var = contextvars.ContextVar("peer_label", default="")


def peer_label_for(stream_or_peer) -> str:
    """Return a short label for a peer: username, else host, else ``(blank)``."""
    peer = getattr(stream_or_peer, "peer", stream_or_peer)
    if not peer:
        return "(blank)"
    identity = getattr(peer, "identity", None)
    username = getattr(identity, "username", None) or ""
    if username:
        return username
    host = getattr(peer, "host", None) or ""
    if host:
        return host
    return "(blank)"


class PeerContextFilter(logging.Filter):
    """Inject the current peer label into every log record."""

    def filter(self, record):
        record.peer_label = peer_label_var.get()
        return True


class PeerLogFormatter(LogFormatter):
    """Tornado-style prefix that appends the peer label to the bracket.

    Only used by the console (pretty) handler; the rotating file handler keeps
    its own one-line format.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._fmt = (
            "%(color)s[%(levelname)1.1s %(asctime)s "
            "%(module)s:%(lineno)d %(peer_label)s]%(end_color)s %(message)s"
        )


# ---------------------------------------------------------------------------
# Session encryption (X25519 ECDH + AES-256-GCM)
# ---------------------------------------------------------------------------

#: Methods sent before the session cipher is established — always plain.
PRE_AUTH_METHODS = frozenset({"connect", "challenge", "login"})
POST_AUTH_METHODS = frozenset(
    {
        "getblock",
        "getblocks",
        "keepalive",
        "newblock",
        "newtxn",
        "paid_media",
        "paid_media_result",
        "blockresponse",
        "blocksresponse",
        "blockresponse_confirmed",
        "blocksresponse_confirmed",
        "newblock_confirmed",
        "newtxn_confirmed",
    }
)


class SessionCipher:
    """Symmetric AES-256-GCM cipher for an established P2P session.

    Key is derived once via X25519 ECDH + HKDF at the end of the
    challenge/authenticate handshake.  Separate monotonic counters are kept
    for each direction so the nonces never collide.
    """

    NONCE_SIZE = 12  # 96-bit nonce required by AES-GCM
    _HKDF_INFO = b"yadacoin-p2p-session-v5"
    _HKDF_INFO_HYBRID = b"yadacoin-p2p-session-v6"
    KEM_ALGORITHM = "ML-KEM-768"

    @staticmethod
    def kem_available() -> bool:
        return _mlkem is not None

    @staticmethod
    def generate_kem_keypair():
        """Return ``(MLKEM768PrivateKey, b64_public_key_str)``."""
        priv = _mlkem.MLKEM768PrivateKey.generate()
        pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode()
        return priv, pub_b64

    @staticmethod
    def encapsulate(peer_kem_pub_b64: str):
        """Return ``(b64_ciphertext, shared_secret)`` for a peer KEM key."""
        public_key = _mlkem.MLKEM768PublicKey.from_public_bytes(
            base64.b64decode(peer_kem_pub_b64)
        )
        shared_secret, ciphertext = public_key.encapsulate()
        return base64.b64encode(ciphertext).decode(), shared_secret

    @staticmethod
    def decapsulate(kem_priv, kem_ciphertext_b64: str) -> bytes:
        return kem_priv.decapsulate(base64.b64decode(kem_ciphertext_b64))

    def __init__(self, session_key: bytes, hybrid: bool = False):
        self._aes = AESGCM(session_key)
        self._send_counter = 0
        self._recv_counter = 0
        self.hybrid = hybrid

    def encrypt(self, plaintext: bytes) -> bytes:
        nonce = self._send_counter.to_bytes(self.NONCE_SIZE, "big")
        self._send_counter += 1
        return nonce + self._aes.encrypt(nonce, plaintext, None)

    def decrypt(self, data: bytes) -> bytes:
        nonce, ct = data[: self.NONCE_SIZE], data[self.NONCE_SIZE :]
        return self._aes.decrypt(nonce, ct, None)

    # ------------------------------------------------------------------
    # ECDH helpers
    # ------------------------------------------------------------------

    @staticmethod
    def generate_keypair() -> tuple:
        """Return ``(X25519PrivateKey, b64_public_key_str)``."""
        priv = X25519PrivateKey.generate()
        pub_b64 = base64.b64encode(
            priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode()
        return priv, pub_b64

    @staticmethod
    def derive(
        my_priv: X25519PrivateKey,
        peer_pub_b64: str,
        token: str,
        kem_shared: bytes | None = None,
    ) -> "SessionCipher":
        """Perform ECDH (optionally hybrid with ML-KEM) and derive the key.

        ``token`` (the challenge token) is used as the HKDF salt so the
        session key is bound to a specific authenticated exchange.  When
        ``kem_shared`` is supplied the IKM is ``X25519 || ML-KEM`` and a
        distinct HKDF info label prevents cross-protocol key reuse.
        """
        peer_pub_bytes = base64.b64decode(peer_pub_b64)
        peer_pub = X25519PublicKey.from_public_bytes(peer_pub_bytes)
        shared = my_priv.exchange(peer_pub)
        if kem_shared is not None:
            shared = shared + kem_shared
            info = SessionCipher._HKDF_INFO_HYBRID
        else:
            info = SessionCipher._HKDF_INFO
        session_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=token.encode("utf-8"),
            info=info,
        ).derive(shared)
        return SessionCipher(session_key, hybrid=kem_shared is not None)


REQUEST_RESPONSE_MAP = {
    "blockresponse": "getblock",
    "blocksresponse": "getblocks",
    "keepalive": "keepalive",
    "connect": "connect",
    "newtxn_confirmed": "newtxn",
    "newblock_confirmed": "newblock",
    "blockresponse_confirmed": "blockresponse",
    "blocksresponse_confirmed": "blocksresponse",
    "authenticated": "sig_response",
}

REQUEST_ONLY = [
    "connect",
    "challenge",
    "authenticate",
    "newblock",
    "blockresponse_confirmed",
    "blocksresponse_confirmed",
    "newblock_confirmed",
    "newtxn_confirmed",
    "disconnect",
    "authenticated",
]


class BaseRPC:
    def __init__(self):
        self.config = Config()

    async def write_result(self, stream, method, data, req_id):
        await self.write_as_json(stream, method, data, "result", req_id)

    async def write_params(self, stream, method, data):
        await self.write_as_json(stream, method, data, "params")

    async def write_as_json(self, stream, method, data, rpc_type, req_id=None):
        if isinstance(stream, DummyStream):
            self.config.app_log.warning(
                "Stream is an instance of DummyStream, cannot send data."
            )
            return

        if getattr(stream, "_removing", False) is True:
            return

        closed_fn = getattr(stream, "closed", None)
        if callable(closed_fn) and closed_fn() is True:
            await self.remove_peer(stream, close=False)
            return

        if not hasattr(stream, "peer"):
            self.config.app_log.warning("Stream has no peer, closing connection.")
            stream.close()
            return

        peer_host = getattr(stream.peer, "host", "Unknown")

        rpc_data = {
            "id": req_id if req_id else str(uuid4()),
            "method": method,
            "jsonrpc": 2.0,
            rpc_type: data,
        }

        if rpc_type == "params":
            if method not in stream.message_queue:
                stream.message_queue[method] = {}
            stream.message_queue[method][rpc_data["id"]] = rpc_data

        try:
            cipher = getattr(stream, "session_cipher", None)
            # Every message is deflate-compressed before it hits the wire —
            # transparent to callers/handlers, applied uniformly whether the
            # message ends up encrypted or plaintext (pre-auth). KEL/ratchet
            # payloads in particular are large, highly repetitive JSON and
            # compress very well; small messages (keepalive, etc.) pay a
            # negligible ~6-byte zlib header/checksum overhead.
            plain = json.dumps(rpc_data).encode("utf-8")
            compressed = zlib.compress(plain)
            # PRE_AUTH_METHODS stay plaintext; encrypt everything else once the
            # session cipher is active (request_sig, sig_response, gossip, …).
            if cipher and method not in PRE_AUTH_METHODS:
                ct = cipher.encrypt(compressed)
                line = (
                    json.dumps({"enc": base64.b64encode(ct).decode()}) + "\n"
                ).encode()
            else:
                line = (
                    json.dumps({"z": base64.b64encode(compressed).decode()}) + "\n"
                ).encode()
            await asyncio.wait_for(stream.write(line), timeout=5)

        except asyncio.TimeoutError:
            self.config.app_log.warning(
                f"Timeout! Stream {peer_host} is unresponsive. Removing peer..."
            )
            await self.remove_peer(stream)
            return

        except StreamClosedError:
            # Expected race: peer dropped while concurrent writes were in flight.
            self.config.app_log.debug(
                f"StreamClosedError: Peer {peer_host} is already disconnected."
            )
            await self.remove_peer(stream)
            return

        except Exception as e:
            self.config.app_log.warning(f"Exception in write_as_json(): {e}")
            await self.remove_peer(stream)
            return

        if hasattr(self.config, "tcp_traffic_debug") and self.config.tcp_traffic_debug:
            self.config.app_log.debug(
                f"SENT {peer_host} {method} {data} {rpc_type} {req_id}"
            )

    async def remove_peer(self, stream, close=True, reason=None):
        if getattr(stream, "_removing", False) is True:
            return
        stream._removing = True
        closed_fn = getattr(stream, "closed", None)
        already_closed = callable(closed_fn) and closed_fn() is True
        peer_host = getattr(getattr(stream, "peer", None), "host", "Unknown")
        if reason:
            self.config.app_log.warning("remove_peer %s: %s", peer_host, reason)
        if reason and not already_closed:
            try:
                await self.write_params(stream, "disconnect", {"reason": reason})
            except Exception:
                pass
        if close:
            try:
                stream.close()
            except Exception:
                pass
        if not hasattr(stream, "peer"):
            return
        id_attr = _stream_peer_key(stream)
        peer_cls = stream.peer.__class__.__name__
        if id_attr in self.config.nodeServer.inbound_streams.get(peer_cls, {}):
            del self.config.nodeServer.inbound_streams[peer_cls][id_attr]

        if id_attr in self.config.nodeServer.inbound_pending.get(peer_cls, {}):
            del self.config.nodeServer.inbound_pending[peer_cls][id_attr]

        if id_attr in self.config.nodeClient.outbound_streams.get(peer_cls, {}):
            del self.config.nodeClient.outbound_streams[peer_cls][id_attr]

        if id_attr in self.config.nodeClient.outbound_pending.get(peer_cls, {}):
            del self.config.nodeClient.outbound_pending[peer_cls][id_attr]
        try:
            for y in self.config.nodeServer.retry_messages.copy():
                if y[0] == id_attr:
                    del self.config.nodeServer.retry_messages[y]
        except:
            pass
        try:
            for y in self.config.nodeClient.retry_messages.copy():
                if y[0] == id_attr:
                    del self.config.nodeClient.retry_messages[y]
        except:
            pass


def _stream_peer_key(stream):
    """Stable map key for a stream's peer.

    ``Peer.rid`` is derived from ``identity.username_signature``.  Handshake
    handlers may replace ``stream.peer.identity`` after the stream is already
    registered under the pre-handshake rid; always prefer the key captured at
    registration time so remove/reconnect cannot leave zombie entries.
    """
    key = getattr(stream, "_peer_key", None)
    if key is not None:
        return key
    peer = getattr(stream, "peer", None)
    if peer is None:
        return None
    return getattr(peer, getattr(peer, "id_attribute", "rid"), None)


class RPCSocketServer(TCPServer, BaseRPC):
    inbound_streams = {}
    inbound_pending = {}
    config = None

    async def handle_stream(self, stream, address):
        stream.socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

        # OPTIONAL: Adjust keepalive settings if needed
        if hasattr(socket, "TCP_KEEPIDLE"):
            stream.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
        if hasattr(socket, "TCP_KEEPINTVL"):
            stream.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
        if hasattr(socket, "TCP_KEEPCNT"):
            stream.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)

        stream.synced = False
        stream.syncing = False
        stream.authenticated = False
        stream.message_queue = {}
        while True:
            peer_label_var.set(peer_label_for(stream))
            try:
                data = await stream.read_until(b"\n")
            except StreamClosedError:
                self.config.app_log.debug(
                    f"Stream closed: {getattr(getattr(stream, 'peer', None), 'host', 'Unknown')}"
                )
                await self.remove_peer(stream, close=False)
                break
            stream.last_activity = int(time.time())
            self.config.health.tcp_server.last_activity = time.time()
            try:
                # Decrypt if the peer has an established session cipher
                raw = data.strip()
                cipher = getattr(stream, "session_cipher", None)
                if cipher and raw.startswith(b'{"enc":'):
                    enc_obj = json.loads(raw)
                    ct = base64.b64decode(enc_obj["enc"])
                    raw = cipher.decrypt(ct)
                    # Plaintext behind the cipher is deflate-compressed by
                    # write_as_json; fall back to treating it as raw JSON
                    # for peers running an older, uncompressed build.
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        pass
                elif raw.startswith(b'{"z":'):
                    z_obj = json.loads(raw)
                    raw = zlib.decompress(base64.b64decode(z_obj["z"]))
                body = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError, zlib.error):
                self.config.app_log.warning(
                    f"Invalid data from peer, skipping message: {data[:200]}"
                )
                continue
            method = body.get("method")
            if not stream.authenticated and method in POST_AUTH_METHODS:
                continue
            if "result" in body:
                if method in REQUEST_RESPONSE_MAP:
                    if body["id"] in stream.message_queue.get(
                        REQUEST_RESPONSE_MAP[method], {}
                    ):
                        del stream.message_queue[REQUEST_RESPONSE_MAP[method]][
                            body["id"]
                        ]
            elif method in {"connected", "sig_response"}:
                stream.message_queue.pop(
                    {"connected": "connect", "sig_response": "request_sig"}.get(
                        method, method
                    ),
                    None,
                )
            if not hasattr(self, method):
                continue
            if (
                hasattr(self.config, "tcp_traffic_debug")
                and self.config.tcp_traffic_debug == True
            ):
                _peer_addr = (
                    getattr(getattr(stream, "peer", None), "host", None)
                    or getattr(getattr(stream, "peer", None), "address", None)
                    or getattr(stream, "socket", None)
                    or "unknown"
                )
                self.config.app_log.debug(
                    f"SERVER RECEIVED {_peer_addr} {method} {body}"
                )
            # if hasattr(stream, "peer"):
            #     id_attr = getattr(stream.peer, stream.peer.id_attribute)
            #     if (
            #         id_attr
            #         not in self.config.nodeServer.inbound_streams[
            #             stream.peer.__class__.__name__
            #         ]
            #     ):
            #         await self.remove_peer(
            #             stream,
            #             reason=f"{id_attr} not in nodeServer.inbound_streams",
            #         )
            if not hasattr(stream, "peer") and method not in ["login", "connect"]:
                await self.remove_peer(stream)
                break
            await getattr(self, method)(body, stream)

    async def keepalive(self, body, stream):
        """
        Handles incoming KeepAlive messages to confirm connection status.

        When a KeepAlive message is received, this method updates the last activity timestamp
        for both the stream and the TCP server health tracker. It then responds with an
        acknowledgment message, ensuring that the peer also updates its connection status.
        """
        stream.last_activity = int(time.time())
        self.config.health.tcp_server.last_activity = time.time()
        self.config.app_log.debug(
            f"KeepAlive received from {stream.peer.host}. Connection is active."
        )

        await self.write_result(stream, "keepalive", {"ok": True}, body["id"])

    async def remove_peer(self, stream, close=True, reason=None):
        if getattr(stream, "_removing", False) is True:
            return
        stream._removing = True
        closed_fn = getattr(stream, "closed", None)
        already_closed = callable(closed_fn) and closed_fn() is True
        peer_host = getattr(getattr(stream, "peer", None), "host", "Unknown")
        if reason:
            self.config.app_log.warning("remove_peer %s: %s", peer_host, reason)
        if reason and not already_closed:
            try:
                await self.write_params(stream, "disconnect", {"reason": reason})
            except Exception:
                pass
        if close:
            try:
                stream.close()
            except Exception:
                pass
        if not hasattr(stream, "peer"):
            return
        id_attr = _stream_peer_key(stream)
        peer_cls = stream.peer.__class__.__name__
        if id_attr in self.config.nodeServer.inbound_streams.get(peer_cls, {}):
            del self.config.nodeServer.inbound_streams[peer_cls][id_attr]
        if id_attr in self.config.nodeServer.inbound_pending.get(peer_cls, {}):
            del self.config.nodeServer.inbound_pending[peer_cls][id_attr]
        try:
            for y in self.config.nodeServer.retry_messages.copy():
                if y[0] == id_attr:
                    del self.config.nodeServer.retry_messages[y]
        except:
            pass


class DummyStream:
    peer = None

    def __init__(self, peer):
        self.peer = peer
        self._closed = True

    def closed(self):
        return self._closed

    def close(self):
        self._closed = True
        return


# Seconds a peer stays in outbound_ignore after disconnect/timeout/capacity.
OUTBOUND_IGNORE_TTL = 120


def is_outbound_ignored(ignore_map, key, now=None, ttl=OUTBOUND_IGNORE_TTL):
    """Return True if key is still ignored; drop expired entries in place."""
    if key is None or key not in ignore_map:
        return False
    ts = ignore_map[key]
    now = time.time() if now is None else now
    try:
        age = now - float(ts)
    except (TypeError, ValueError):
        return True
    if age >= ttl:
        del ignore_map[key]
        return False
    return True


class RPCSocketClient(TCPClient):
    outbound_streams = {}
    outbound_pending = {}
    outbound_ignore = {}
    config = None

    async def connect(self, peer):
        token = peer_label_var.set(peer_label_for(peer))
        try:
            stream = None
            id_attr = getattr(peer, peer.id_attribute)
            ignore_map = self.outbound_ignore[peer.__class__.__name__]
            usig = (
                peer.identity.username_signature if peer.identity is not None else None
            )
            # outbound_ignore is keyed by username_signature (see exception
            # paths / capacity); also accept rid for callers that store that.
            # Entries expire after OUTBOUND_IGNORE_TTL (same as ensure_peers_connected).
            if is_outbound_ignored(ignore_map, id_attr) or is_outbound_ignored(
                ignore_map, usig
            ):
                self.config.app_log.info(
                    "connect: skipping %s %s — in outbound_ignore",
                    peer.__class__.__name__,
                    id_attr,
                )
                return
            if id_attr in self.outbound_pending[peer.__class__.__name__]:
                self.config.app_log.info(
                    "connect: skipping %s %s — already outbound_pending",
                    peer.__class__.__name__,
                    id_attr,
                )
                return
            if id_attr in self.outbound_streams[peer.__class__.__name__]:
                self.config.app_log.info(
                    "connect: skipping %s %s — already outbound_streams",
                    peer.__class__.__name__,
                    id_attr,
                )
                return
            if (
                id_attr
                in self.config.nodeServer.inbound_pending[peer.__class__.__name__]
            ):
                self.config.app_log.info(
                    "connect: skipping %s %s — already inbound_pending",
                    peer.__class__.__name__,
                    id_attr,
                )
                return
            if (
                id_attr
                in self.config.nodeServer.inbound_streams[peer.__class__.__name__]
            ):
                self.config.app_log.info(
                    "connect: skipping %s %s — already inbound_streams",
                    peer.__class__.__name__,
                    id_attr,
                )
                return
            if peer.identity is not None and (
                self.config.peer.identity.public_key == peer.identity.public_key
            ):
                self.config.app_log.info(
                    "connect: skipping %s %s — same public_key as self (self=%s, peer=%s, host=%s:%s)",
                    peer.__class__.__name__,
                    id_attr,
                    self.config.peer.identity.public_key[:16],
                    peer.identity.public_key[:16],
                    peer.host,
                    peer.port,
                )
                return
            if (self.config.peer.host, self.config.peer.port) == (peer.host, peer.port):
                self.config.app_log.info(
                    "connect: skipping %s %s — same host/port as self (%s:%s)",
                    peer.__class__.__name__,
                    id_attr,
                    peer.host,
                    peer.port,
                )
                return
            stream = DummyStream(peer)
            stream.last_activity = int(time.time())
            stream._peer_key = id_attr
            self.outbound_pending[peer.__class__.__name__][id_attr] = stream
            stream = await super(RPCSocketClient, self).connect(
                peer.host, peer.port, timeout=timedelta(seconds=3)
            )
            stream.authenticated = False
            stream.synced = False
            stream.syncing = False
            stream.message_queue = {}
            stream.peer = peer
            stream._peer_key = id_attr
            self.config.health.tcp_client.last_activity = time.time()
            stream.last_activity = int(time.time())
            try:
                if stream.peer.identity is not None:
                    result = verify_signature(
                        base64.b64decode(stream.peer.identity.username_signature),
                        stream.peer.identity.username.encode(),
                        bytes.fromhex(stream.peer.identity.public_key),
                    )
                    if not result:
                        self.config.app_log.warning(
                            "new {} peer signature is invalid".format(
                                peer.__class__.__name__
                            )
                        )
                        await self.remove_peer(
                            stream,
                            reason="RPCSocketClient: invalid peer identity signature",
                        )
                        return
                    self.config.app_log.info(
                        "new {} peer is valid".format(peer.__class__.__name__)
                    )
            except Exception as exc:
                self.config.app_log.warning("invalid peer identity signature: %s", exc)
                await self.remove_peer(
                    stream, reason="RPCSocketClient: invalid peer identity signature"
                )
                return
            if id_attr in self.outbound_pending[peer.__class__.__name__]:
                del self.outbound_pending[peer.__class__.__name__][id_attr]
            self.outbound_streams[peer.__class__.__name__][id_attr] = stream
            self.config.app_log.info(
                "Connected to {}: {}".format(
                    stream.peer.host,
                    stream.peer.port,
                )
            )
            return stream
        except StreamClosedError:
            if not stream:
                stream = DummyStream(peer)
                stream._peer_key = id_attr

            await self.remove_peer(stream)
            self.config.app_log.warning(
                "Stream closed for {}: {}".format(
                    peer.__class__.__name__, peer.to_json()
                )
            )
            if peer.identity is not None:
                self.outbound_ignore[peer.__class__.__name__][
                    peer.identity.username_signature
                ] = time.time()
        except TimeoutError:
            if not stream:
                stream = DummyStream(peer)
                stream._peer_key = id_attr

            await self.remove_peer(
                stream, reason="RPCSocketClient: unhandled exception 1"
            )
            self.config.app_log.warning(
                "Timeout connecting to {}: {}".format(
                    peer.__class__.__name__, peer.to_json()
                )
            )
            if peer.identity is not None:
                self.outbound_ignore[peer.__class__.__name__][
                    peer.identity.username_signature
                ] = time.time()
        except socket.gaierror:
            if not stream:
                stream = DummyStream(peer)
                stream._peer_key = id_attr

            await self.remove_peer(
                stream, reason="RPCSocketClient: unhandled exception 1"
            )
            self.config.app_log.warning(
                "Timeout connecting to {}: {}".format(
                    peer.__class__.__name__, peer.to_json()
                )
            )
            if peer.identity is not None:
                self.outbound_ignore[peer.__class__.__name__][
                    peer.identity.username_signature
                ] = time.time()
        except:
            if stream is not None and hasattr(stream, "peer"):
                self.config.app_log.warning(
                    "Unhandled exception from {}: {}".format(
                        stream.peer.__class__.__name__, stream.peer.to_json()
                    )
                )

            if stream is not None:
                await self.remove_peer(
                    stream, reason=f"RPCSocketClient: {format_exc()}"
                )
            self.config.app_log.warning("{}".format(format_exc()))
        finally:
            peer_label_var.reset(token)

    async def wait_for_data(self, stream):
        while True:
            token = peer_label_var.set(peer_label_for(stream))
            try:
                raw = (await stream.read_until(b"\n")).strip()
                # Decrypt if the peer has an established session cipher
                cipher = getattr(stream, "session_cipher", None)
                if cipher and raw.startswith(b'{"enc":'):
                    try:
                        enc_obj = json.loads(raw)
                        ct = base64.b64decode(enc_obj["enc"])
                        raw = cipher.decrypt(ct)
                        # Plaintext behind the cipher is deflate-compressed;
                        # fall back to raw JSON for older, uncompressed peers.
                        try:
                            raw = zlib.decompress(raw)
                        except zlib.error:
                            pass
                    except Exception:
                        self.config.app_log.warning(
                            "wait_for_data: decryption failed, skipping message"
                        )
                        continue
                elif raw.startswith(b'{"z":'):
                    try:
                        z_obj = json.loads(raw)
                        raw = zlib.decompress(base64.b64decode(z_obj["z"]))
                    except Exception:
                        self.config.app_log.warning(
                            "wait_for_data: decompression failed, skipping message"
                        )
                        continue
                body = json.loads(raw)

                if body.get("method") == "keepalive":
                    self.config.health.tcp_client.last_activity = time.time()
                    stream.last_activity = int(time.time())
                    self.config.app_log.debug(
                        f"KeepAlive response received from {stream.peer.host}"
                    )
                    continue

                if "result" in body:
                    if body["method"] in REQUEST_RESPONSE_MAP:
                        if body["id"] in stream.message_queue.get(
                            REQUEST_RESPONSE_MAP[body["method"]], {}
                        ):
                            del stream.message_queue[
                                REQUEST_RESPONSE_MAP[body["method"]]
                            ][body["id"]]
                _param_resp = {"connected": "connect", "sig_response": "request_sig"}
                if "result" not in body and body.get("method") in _param_resp:
                    stream.message_queue.pop(_param_resp[body["method"]], None)
                if hasattr(stream, "peer"):
                    if (
                        hasattr(self.config, "tcp_traffic_debug")
                        and self.config.tcp_traffic_debug == True
                    ):
                        self.config.app_log.debug(
                            f'CLIENT RECEIVED {stream.peer.host} {body["method"]} {body}'
                        )
                else:
                    stream.close()
                self.config.health.tcp_client.last_activity = time.time()
                stream.last_activity = int(time.time())

                method = body.get("method")
                if not stream.authenticated and method in POST_AUTH_METHODS:
                    continue
                await getattr(self, method)(body, stream)
            except StreamClosedError:
                await self.remove_peer(stream)
                break
            except ProtocolVersionTooLowError as e:
                await self.remove_peer(stream, reason=str(e))
                break
            except Exception:
                if hasattr(stream, "peer"):
                    self.config.app_log.warning(
                        "Unhandled exception from {}: {}".format(
                            stream.peer.__class__.__name__, stream.peer.to_json()
                        )
                    )

                await self.remove_peer(
                    stream, reason="RPCSocketClient: unhandled exception 3"
                )
                self.config.app_log.warning("{}".format(format_exc()))
                break
            finally:
                peer_label_var.reset(token)

    async def send_keepalive(self, stream):
        """
        Periodically sends KeepAlive messages to maintain an active connection.

        This method runs in an infinite loop, sending a KeepAlive message every 90 seconds
        to the connected peer. It helps prevent unnecessary disconnections due to inactivity
        by ensuring regular communication. If sending fails, the loop terminates, assuming
        the connection is lost.
        """
        while True:
            await asyncio.sleep(90)

            if stream.closed():
                self.config.app_log.warning(
                    f"Stream to {stream.peer.host} is closed. Stopping KeepAlive."
                )
                break

            try:
                self.config.app_log.debug(f"Sending KeepAlive to {stream.peer.host}")
                await self.write_params(
                    stream, "keepalive", {"timestamp": int(time.time())}
                )

            except Exception as e:
                self.config.app_log.warning(
                    f"Failed to send KeepAlive to {stream.peer.host}: {e}"
                )
                break

    async def remove_peer(self, stream, close=True, reason=None):
        if getattr(stream, "_removing", False) is True:
            return
        stream._removing = True
        closed_fn = getattr(stream, "closed", None)
        already_closed = callable(closed_fn) and closed_fn() is True
        peer_host = getattr(getattr(stream, "peer", None), "host", "Unknown")
        if reason:
            self.config.app_log.warning("remove_peer %s: %s", peer_host, reason)
        if reason and not already_closed:
            try:
                await self.write_params(stream, "disconnect", {"reason": reason})
            except Exception:
                pass
        if close:
            try:
                stream.close()
            except Exception:
                pass
        if not hasattr(stream, "peer"):
            return
        id_attr = _stream_peer_key(stream)
        peer_cls = stream.peer.__class__.__name__
        if id_attr in self.outbound_streams.get(peer_cls, {}):
            del self.outbound_streams[peer_cls][id_attr]
        if id_attr in self.outbound_pending.get(peer_cls, {}):
            del self.outbound_pending[peer_cls][id_attr]
        try:
            for y in self.config.nodeClient.retry_messages.copy():
                if y[0] == id_attr:
                    del self.config.nodeClient.retry_messages[y]
        except:
            pass
