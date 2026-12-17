import asyncio
from types import SimpleNamespace

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.tokenoperation import TokenOperation
from yadacoin.core.tokenstate import TokenState


class FakeCursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, spec):
        for key, direction in reversed(spec):
            self.documents.sort(
                key=lambda item: item.get(key) or 0, reverse=direction < 0
            )
        return self

    async def to_list(self, length):
        return self.documents


class FakeCollection:
    def __init__(self):
        self.documents = []

    async def find_one(self, query):
        for document in self.documents:
            if all(document.get(k) == v for k, v in query.items()):
                return dict(document)
        return None

    async def replace_one(self, query, payload, upsert=False):
        for index, document in enumerate(self.documents):
            if all(document.get(k) == v for k, v in query.items()):
                self.documents[index] = dict(payload)
                return
        self.documents.append(dict(payload))

    async def insert_many(self, documents):
        self.documents.extend(dict(document) for document in documents)

    def find(self, query):
        selected = []
        for document in self.documents:
            block_index = document.get("block_index", 0)
            condition = query.get("block_index", {})
            if isinstance(condition, dict) and "$gte" in condition:
                if block_index >= condition["$gte"]:
                    selected.append(dict(document))
            elif all(document.get(k) == v for k, v in query.items()):
                selected.append(dict(document))
        return FakeCursor(selected)

    async def delete_many(self, query):
        condition = query.get("block_index", {})
        if isinstance(condition, dict) and "$gte" in condition:
            self.documents = [
                document
                for document in self.documents
                if document.get("block_index", 0) < condition["$gte"]
            ]


class FakeDB:
    def __init__(self):
        self.token_state = FakeCollection()
        self.token_events = FakeCollection()


def make_block(private_key, public_key, address, index=627001):
    transaction = SimpleNamespace(
        public_key=public_key.hex(),
        version=8,
        hash="aa" * 32,
        transaction_signature="sig",
        relationship=TokenOperation(
            "create",
            name="State",
            symbol="ST",
            decimals=0,
            max_supply="1000",
            minter=address,
        ),
    )
    return SimpleNamespace(index=index, transactions=[transaction])


def test_token_state_apply_and_reverse():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    address = encode_pq_address(public_key)
    db = FakeDB()
    state = TokenState(db)
    block = make_block(private_key, public_key, address)
    events = asyncio.run(state.apply_block(block))
    assert len(events) == 1
    assert state.ledger.get_token("aa" * 32)["issuer"] == address
    asyncio.run(state.reverse_from(block.index))
    assert state.ledger.get_token("aa" * 32) is None
    assert db.token_events.documents == []


def test_token_state_validate_block_rejects_invalid_state():
    private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
    address = encode_pq_address(public_key)
    db = FakeDB()
    state = TokenState(db)
    block = make_block(private_key, public_key, address)
    asyncio.run(state.validate_block(block))
    asyncio.run(state.apply_block(block))
    invalid = make_block(private_key, public_key, address, index=627002)
    invalid.transactions[0].relationship = TokenOperation(
        "mint", token_id="aa" * 32, to=address, amount="1001"
    )
    import pytest

    with pytest.raises(Exception):
        asyncio.run(state.validate_block(invalid))


class KelFakeDB(FakeDB):
    def __init__(self):
        super().__init__()
        self.blocks = FakeCollection()


def test_token_recipient_requires_onchain_kel():
    from unittest.mock import AsyncMock, patch

    import pytest

    from yadacoin.core.keyeventlog import KeyEventLog

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([21]) * 32)
    recipient = encode_pq_address(public_key)
    state = TokenState(KelFakeDB())
    operation = TokenOperation(
        "transfer",
        token_id="aa" * 32,
        transfers=[{"to": recipient, "amount": "1"}],
    )

    with patch.object(KeyEventLog, "get_latest", AsyncMock(return_value=object())):
        asyncio.run(state._validate_recipients(operation))

    with patch.object(KeyEventLog, "get_latest", AsyncMock(return_value=None)):
        with pytest.raises(ValueError, match="no on-chain KEL inception"):
            asyncio.run(state._validate_recipients(operation))


def test_token_recipient_checks_permit_mint_and_other_ops():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from yadacoin.core.keyeventlog import KeyEventLog

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([22]) * 32)
    recipient = encode_pq_address(public_key)
    state = TokenState(KelFakeDB())
    operations = [
        SimpleNamespace(
            op="transfer_with_permit",
            permit=SimpleNamespace(owner=recipient),
            transfers=[{"to": recipient, "amount": "1"}],
        ),
        SimpleNamespace(op="mint", to=recipient),
        SimpleNamespace(op="burn"),
    ]
    with patch.object(
        KeyEventLog, "get_latest", AsyncMock(return_value=object())
    ) as latest:
        for operation in operations:
            asyncio.run(state._validate_recipients(operation))
    assert latest.await_count == 2


def test_token_recipient_lookup_failure_is_missing_kel():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import pytest

    from yadacoin.core.keyeventlog import KeyEventLog

    state = TokenState(KelFakeDB())
    operation = SimpleNamespace(
        op="transfer",
        transfers=[{"to": "recipient", "amount": "1"}],
    )
    with patch.object(
        KeyEventLog, "get_latest", AsyncMock(side_effect=RuntimeError("db down"))
    ):
        with pytest.raises(ValueError, match="no on-chain KEL inception"):
            asyncio.run(state._validate_recipients(operation))


def test_token_create_minter_requires_onchain_kel():
    from unittest.mock import AsyncMock, patch

    import pytest

    from yadacoin.core.keyeventlog import KeyEventLog

    _, public_key = pqcrypto.pq_keypair_from_seed(bytes([23]) * 32)
    minter = encode_pq_address(public_key)
    state = TokenState(KelFakeDB())
    operation = TokenOperation(
        "create",
        name="Minter Check",
        symbol="MNC",
        decimals=0,
        minter=minter,
    )
    with patch.object(KeyEventLog, "get_latest", AsyncMock(return_value=None)):
        with pytest.raises(ValueError, match="no on-chain KEL inception"):
            asyncio.run(state._validate_recipients(operation))
    with patch.object(
        KeyEventLog, "get_latest", AsyncMock(return_value=object())
    ) as latest:
        asyncio.run(state._validate_recipients(operation))
    latest.assert_awaited_once()

    with patch.object(
        KeyEventLog, "get_latest", AsyncMock(return_value=None)
    ) as latest:
        no_minter = TokenOperation("create", name="No Minter", symbol="NOM", decimals=0)
        asyncio.run(state._validate_recipients(no_minter))
    latest.assert_not_awaited()
