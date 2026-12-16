import asyncio
from types import SimpleNamespace

import pytest
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.keyeventlog import KeyEvent, KeyEventException
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.pqaddress import validate_upgrade_sequence
from yadacoin.core.pqkeychain import pq_kel_key
from yadacoin.core.transaction import Output, Transaction


def _secp(index):
    private = PrivateKey(bytes([index]) * 32)
    public = private.public_key.format(compressed=True)
    return private, public.hex(), str(P2PKHBitcoinAddress.from_pubkey(public))


def _pq(index):
    private, public, address = pq_kel_key("kel-transition", "sf", index)
    return private, public.hex(), address


def _base(version, pub, public_key_hash, pre, twice, prev, inception, to):
    return Transaction(
        txn_time=1700000000,
        version=version,
        public_key=pub,
        pq_public_key=pub if version == 8 else "",
        public_key_hash=public_key_hash,
        prerotated_key_hash=pre,
        twice_prerotated_key_hash=twice,
        prev_public_key_hash=prev,
        inception_public_key_hash=inception,
        inputs=[],
        outputs=[Output(to, 0)],
    )


def test_masternode_kel_secp_to_pq_transition_on_same_kel():
    k0 = _secp(1)
    k1 = _secp(2)
    k2 = _secp(3)
    k3 = _secp(4)
    p0 = _pq(0)
    p1 = _pq(1)
    p2 = _pq(2)
    p3 = _pq(3)

    # Final secp pair. U commits the last secp hop and PQ(N) as twice.
    unconfirmed = _base(7, k2[1], k2[2], k3[2], p0[2], k1[2], k0[2], k3[2])
    unconfirmed.hash = asyncio.run(unconfirmed.generate_hash())
    unconfirmed.transaction_signature = NodeKeyRotationManager._sign(
        k2[0].to_hex(), unconfirmed.hash
    )
    KeyEvent(unconfirmed).verify_fields()

    # C is the confirming secp hop: PQ(N) next, PQ(N+1) twice.
    confirming = _base(7, k3[1], k3[2], p0[2], p1[2], k2[2], k0[2], p0[2])
    confirming.hash = asyncio.run(confirming.generate_hash())
    confirming.transaction_signature = NodeKeyRotationManager._sign(
        k3[0].to_hex(), confirming.hash
    )
    KeyEvent(confirming).verify_fields()
    assert validate_upgrade_sequence([k3[2], p0[2], p1[2]]) is True

    # The following v8 entry is PQ(N), extending the confirming secp tip.
    pq_entry = _base(8, p0[1], p0[2], p1[2], p2[2], k3[2], k0[2], p1[2])
    pq_entry.hash = asyncio.run(pq_entry.generate_hash())
    pq_entry.transaction_signature = pqcrypto.mldsa_sign(
        pq_entry.hash.encode("utf-8"), p0[0]
    )
    KeyEvent(pq_entry).verify_fields()
    KeyEvent(pq_entry).enforce_key_type_transition()

    next_entry = _base(8, p1[1], p1[2], p2[2], p3[2], p0[2], k0[2], p2[2])
    next_entry.hash = asyncio.run(next_entry.generate_hash())
    next_entry.transaction_signature = pqcrypto.mldsa_sign(
        next_entry.hash.encode("utf-8"), p1[0]
    )
    KeyEvent(next_entry).verify_fields()
    KeyEvent(next_entry).enforce_key_type_transition()

    downgrade = _base(7, k2[1], k2[2], k1[2], k0[2], p0[2], k0[2], k1[2])
    with pytest.raises(KeyEventException, match="must remain a yada1 PQ address"):
        KeyEvent(downgrade).enforce_key_type_transition()


def test_parallel_rotation_counter_transition_uses_shared_index():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    k0 = _secp(1)
    k1 = _secp(2)
    current = _secp(9)
    counter = 5

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x5A]) * 32
    manager._second_factor = "sf"
    pq = manager.pq_kel_keys_at(counter, 3)
    assert len(pq) == 3
    assert pq[0][2] == pq_kel_key(bytes([0x5A]) * 32, "sf", counter)[2]
    assert pq[1][2] == pq_kel_key(bytes([0x5A]) * 32, "sf", counter + 1)[2]
    assert pq[0][2] != pq_kel_key(bytes([0x5A]) * 32, "sf", counter - 1)[2]

    transition = _base(
        7, current[1], current[2], pq[0][2], pq[1][2], k1[2], k0[2], pq[0][2]
    )
    transition.hash = asyncio.run(transition.generate_hash())
    transition.transaction_signature = NodeKeyRotationManager._sign(
        current[0].to_hex(), transition.hash
    )
    KeyEvent(transition).verify_fields()

    successor = _base(
        8,
        pq[0][1].hex(),
        pq[0][2],
        pq[1][2],
        pq[2][2],
        current[2],
        k0[2],
        pq[1][2],
    )
    successor.hash = asyncio.run(successor.generate_hash())
    successor.transaction_signature = pqcrypto.mldsa_sign(
        successor.hash.encode("utf-8"), pq[0][0]
    )
    KeyEvent(successor).verify_fields()
    KeyEvent(successor).enforce_key_type_transition()


def test_height_aware_v8_kel_builder_and_branch_parallel_keys():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    current = _secp(11)
    next_secp = _secp(12)
    k0 = _secp(1)
    k1 = _secp(2)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x6B]) * 32
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )

    built = asyncio.run(
        manager.build_v8_kel_rotation(
            secp_private_hex=current[0].to_hex(),
            secp_public_hex=current[1],
            secp_address=current[2],
            next_secp_private_hex=next_secp[0].to_hex(),
            next_secp_public_hex=next_secp[1],
            next_secp_address=next_secp[2],
            prev_public_key_hash=k1[2],
            inception_public_key_hash=k0[2],
            rotation_index=5,
            outputs=[{"to": next_secp[2], "value": 1.5}],
            relationship="node-announcement",
            relationship_hash=__import__("hashlib")
            .sha256(b"node-announcement")
            .hexdigest(),
        )
    )
    assert built["rotation_index"] == 5
    assert built["transition"].relationship == "node-announcement"
    assert (
        built["transition"].relationship_hash
        == __import__("hashlib").sha256(b"node-announcement").hexdigest()
    )
    assert built["transition"].outputs[0].value == 1.5
    assert built["transition"].counter == 5
    assert built["confirming"].counter == 6
    assert built["successor"].counter == 7
    assert built["transition"].version == 7
    assert built["successor"].version == 8
    assert built["transition"].prerotated_key_hash == next_secp[2]
    assert built["transition"].twice_prerotated_key_hash == built["pq_keys"][0][2]
    assert built["confirming"].prerotated_key_hash == built["pq_keys"][0][2]
    assert built["successor"].public_key_hash == built["pq_keys"][0][2]
    KeyEvent(built["transition"]).verify_fields()
    KeyEvent(built["confirming"]).verify_fields()
    KeyEvent(built["successor"]).verify_fields()
    assert pqcrypto.mldsa_verify(
        built["successor"].transaction_signature,
        built["successor"].hash.encode("utf-8"),
        built["pq_keys"][0][1],
    )

    branch = asyncio.run(
        manager.build_v8_kel_rotation(
            secp_private_hex=current[0].to_hex(),
            secp_public_hex=current[1],
            secp_address=current[2],
            next_secp_private_hex=next_secp[0].to_hex(),
            next_secp_public_hex=next_secp[1],
            next_secp_address=next_secp[2],
            prev_public_key_hash=k1[2],
            inception_public_key_hash=k0[2],
            rotation_index=5,
            branch_peer="peer-branch",
        )
    )
    assert branch["pq_keys"][0][2] != built["pq_keys"][0][2]

    manager.config.LatestBlock.block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    with pytest.raises(RuntimeError, match="activation fork"):
        asyncio.run(
            manager.build_v8_kel_rotation(
                secp_private_hex=current[0].to_hex(),
                secp_public_hex=current[1],
                secp_address=current[2],
                next_secp_private_hex=next_secp[0].to_hex(),
                next_secp_public_hex=next_secp[1],
                next_secp_address=next_secp[2],
                prev_public_key_hash=k1[2],
                inception_public_key_hash=k0[2],
                rotation_index=5,
            )
        )


def test_v8_builder_guard_paths():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = None
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )
    assert manager.pq_kel_keys_at(0) == []
    assert manager.pq_kel_keys_at(-1) == []
    assert manager.pq_kel_keys_for_branch("", 0) == []
    assert manager.pq_kel_keys_for_branch("peer", 0) == []

    current = _secp(12)
    next_secp = _secp(13)
    with pytest.raises(RuntimeError, match="derivation is unavailable"):
        asyncio.run(
            manager.build_v8_kel_rotation(
                secp_private_hex=current[0].to_hex(),
                secp_public_hex=current[1],
                secp_address=current[2],
                next_secp_private_hex=next_secp[0].to_hex(),
                next_secp_public_hex=next_secp[1],
                next_secp_address=next_secp[2],
                prev_public_key_hash="",
                inception_public_key_hash="",
                rotation_index=0,
            )
        )

    manager.config.LatestBlock.block.index = "bad"
    assert not manager._v8_kel_height_active()


def test_unconfirmed_u_c_v8_successor_passes_handshake_signature_checks():
    from yadacoin.core.keyrotation import NodeKeyRotationManager
    from yadacoin.tcpsocket.node import NodeRPC

    k0 = _secp(1)
    k1 = _secp(2)
    k2 = _secp(3)
    k3 = _secp(4)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x6C]) * 32
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )
    built = asyncio.run(
        manager.build_v8_kel_rotation(
            secp_private_hex=k2[0].to_hex(),
            secp_public_hex=k2[1],
            secp_address=k2[2],
            next_secp_private_hex=k3[0].to_hex(),
            next_secp_public_hex=k3[1],
            next_secp_address=k3[2],
            prev_public_key_hash=k1[2],
            inception_public_key_hash=k0[2],
            rotation_index=0,
        )
    )
    unconfirmed = built["transition"]
    confirming = built["confirming"]
    successor = built["successor"]
    assert len(successor.rotations) == 2

    rpc = object.__new__(NodeRPC)
    assert rpc._verify_announcement_signature(unconfirmed)
    assert rpc._verify_announcement_signature(confirming)
    assert rpc._verify_announcement_signature(successor)

    asyncio.run(
        successor.verify(block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK))
    )


def test_advance_auth_ratchet_v8_wrapper():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    current = _secp(21)
    k0 = _secp(1)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x7D]) * 32
    manager._second_factor = "sf"
    manager._auth_counter = 7
    manager._auth_ratchet_prev_pkh = "prev"
    manager._k0 = {"private_key": k0[0].secret}
    manager._pq_kel_index = None
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )

    async def _ready():
        return (
            "sf",
            {
                "private_key": current[0].secret,
                "chain_code": bytes([3]) * 32,
            },
            current[1],
            current[2],
        )

    manager._ensure_ratchet_ready = _ready
    built = asyncio.run(manager.advance_auth_ratchet_v8())
    assert built["rotation_index"] == 8
    assert built["successor"].version == 8
    assert (
        built["successor"].prev_public_key_hash == built["confirming"].public_key_hash
    )
    assert manager._auth_counter == 10
    assert manager._pq_kel_index == 8

    manager.config.LatestBlock.block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    with pytest.raises(RuntimeError, match="activation fork"):
        asyncio.run(manager.advance_auth_ratchet_v8())


def test_advance_peer_auth_ratchet_v8_wrapper():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    current = _secp(22)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x7E]) * 32
    manager._second_factor = "sf"
    from unittest.mock import AsyncMock

    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        ),
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                key_event_log=SimpleNamespace(replace_one=AsyncMock())
            )
        ),
    )
    state = {
        "ratchet_key": {
            "private_key": current[0].secret,
            "chain_code": bytes([4]) * 32,
        },
        "ratchet_pub": current[1],
        "counter": 9,
        "prev_pkh": "prev",
        "inception_public_key_hash": "inception",
        "branch_inception_public_key_hash": "branch-inception",
    }

    async def _ready(identity, branch_type=""):
        return state, False

    manager._ensure_peer_branch_ready = _ready
    built = asyncio.run(manager.advance_peer_auth_ratchet_v8("peer-identity"))
    assert built["rotation_index"] == 9
    assert built["successor"].version == 8
    assert built["state"]["counter"] == 12
    assert built["pq_keys"][0][2] != manager.pq_kel_keys_at(9)[0][2]


def test_v8_ratchet_anchor_fallback_and_peer_height_guard():
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    current = _secp(23)
    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x7F]) * 32
    manager._second_factor = "sf"
    manager._auth_counter = 1
    manager._auth_ratchet_prev_pkh = ""
    manager._k0 = None
    manager._pq_kel_index = None
    manager.config = SimpleNamespace(
        kel_anchor_address="anchor-address",
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        ),
    )

    async def _ready():
        return (
            "sf",
            {"private_key": current[0].secret, "chain_code": bytes([5]) * 32},
            current[1],
            current[2],
        )

    manager._ensure_ratchet_ready = _ready
    built = asyncio.run(manager.advance_auth_ratchet_v8())
    assert built["successor"].inception_public_key_hash == "anchor-address"

    manager.config.LatestBlock.block.index = CHAIN.KEL_MULTI_ROTATION_FORK - 1
    with pytest.raises(RuntimeError, match="peer ratchet requires the activation fork"):
        asyncio.run(manager.advance_peer_auth_ratchet_v8("peer"))


def test_create_pq_inception_builds_v8_kel():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from yadacoin.core.keyrotation import NodeKeyRotationManager

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = bytes([0x81]) * 32
    manager._second_factor = "sf"
    manager._pq_private_key = None
    manager.pq_public_key = ""
    manager._inception_txn_id = ""
    manager.config = SimpleNamespace(
        username="pq.example.com",
        modes=[],
        peer=None,
        pq_public_key="",
        kel_anchor_public_key="",
        kel_anchor_address="",
        app_log=MagicMock(),
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        ),
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                miner_transactions=SimpleNamespace(replace_one=AsyncMock())
            )
        ),
    )
    from unittest.mock import patch

    k0 = {
        "private_key": bytes([1]) * 32,
        "chain_code": bytes([2]) * 32,
    }
    with patch("yadacoin.core.transaction.Transaction.verify", AsyncMock()):
        txn = asyncio.run(manager._create_pq_inception(k0, "sf"))
    assert txn.version == 8
    assert len(txn.pq_public_key) // 2 == 1952
    assert txn.public_key_hash.startswith("yada1")
    assert len(txn.rotations) == 2
    assert manager._inception_txn_id == txn.transaction_signature
    manager.config.mongo.async_db.miner_transactions.replace_one.assert_awaited()


def test_pq_username_signature_verifies():
    from yadacoin.core.identityannouncement import IdentityAnnouncement
    from yadacoin.core.pqkeychain import pq_kel_key

    private_key, public_key, _address = pq_kel_key("pq-identity", "sf", 0)
    username = "pq.example.com"
    announcement = IdentityAnnouncement(
        username=username,
        username_signature=pqcrypto.mldsa_sign(username.encode("utf-8"), private_key),
        pq_public_key=public_key.hex(),
    )
    assert announcement.verify_username_signature(public_key.hex())
    assert not announcement.verify_username_signature(
        pqcrypto.mldsa_sign(b"other", private_key) and public_key.hex() + "00"
    )


def test_pq_inception_guard_broadcast_and_selector():

    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from yadacoin.core.keyrotation import NodeKeyRotationManager

    manager = object.__new__(NodeKeyRotationManager)
    manager._pq_seed = None
    manager._second_factor = "sf"
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        ),
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(
                miner_transactions=SimpleNamespace(replace_one=AsyncMock())
            )
        ),
    )
    k0 = {"private_key": bytes([1]) * 32, "chain_code": bytes([2]) * 32}
    with pytest.raises(RuntimeError, match="PQ KEL seed is unavailable"):
        asyncio.run(manager._create_pq_inception(k0, "sf"))

    manager._pq_seed = bytes([0x82]) * 32
    manager._pq_private_key = None
    manager.pq_public_key = ""
    manager._inception_txn_id = ""
    manager.config.username = ""
    manager.config.app_log = MagicMock()
    manager.config.modes = ["node"]
    manager.config.nodeShared = SimpleNamespace(write_params=AsyncMock())
    manager.config.nodeClient = SimpleNamespace(retry_messages={})

    async def _peers():
        yield SimpleNamespace(peer=SimpleNamespace(protocol_version=2, rid="peer1"))

    manager.config.peer = SimpleNamespace(get_sync_peers=_peers)
    with patch("yadacoin.core.transaction.Transaction.verify", AsyncMock()):
        asyncio.run(manager._create_pq_inception(k0, "sf"))
    manager.config.nodeShared.write_params.assert_awaited()

    async def _boom():
        raise RuntimeError("peer down")
        yield None

    manager.config.peer = SimpleNamespace(get_sync_peers=_boom)
    with patch("yadacoin.core.transaction.Transaction.verify", AsyncMock()):
        asyncio.run(manager._create_pq_inception(k0, "sf"))
    manager.config.app_log.warning.assert_called()

    manager._create_pq_inception = AsyncMock(return_value="pq-inception")
    manager.config.kel_anchor_private_key = ""
    assert asyncio.run(manager._create_inception(k0, "sf", "k0pub")) == "pq-inception"


def test_generate_signature_uses_mldsa_after_fork():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from yadacoin.core.keyrotation import NodeKeyRotationManager

    manager = object.__new__(NodeKeyRotationManager)
    manager.config = SimpleNamespace(
        LatestBlock=SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_MULTI_ROTATION_FORK)
        )
    )
    private_key, public_key, _address = pq_kel_key("signature-v8", "sf", 0)
    manager.advance_auth_ratchet_v8 = AsyncMock(
        return_value={"pq_keys": [(private_key, public_key, "yada1x")]}
    )
    pub_hex, signature = asyncio.run(manager.generate_signature("hello"))
    assert pub_hex == public_key.hex()
    assert pqcrypto.mldsa_verify(signature, b"hello", public_key)
