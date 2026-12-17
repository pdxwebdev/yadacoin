"""Persistent token ledger state and block/reorg application."""

from yadacoin.core.chain import CHAIN
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.tokenoperation import (
    TokenEvent,
    TokenLedger,
    TokenOperation,
)

_STATE_ID = "state"


class TokenState:
    """Apply token operations at block granularity and reverse them on reorg."""

    def __init__(self, db, app_log=None):
        self.db = db
        self.app_log = app_log
        self.ledger = None

    async def load(self):
        if self.ledger is not None:
            return self.ledger
        document = await self.db.token_state.find_one({"_id": _STATE_ID})
        if document is None:
            self.ledger = TokenLedger()
        else:
            self.ledger = TokenLedger.from_dict(document)
        return self.ledger

    async def save(self):
        if self.ledger is None:
            return
        payload = self.ledger.to_dict()
        payload["_id"] = _STATE_ID
        await self.db.token_state.replace_one({"_id": _STATE_ID}, payload, upsert=True)

    @staticmethod
    def _actor(transaction):
        try:
            public = bytes.fromhex(transaction.public_key)
        except (TypeError, ValueError):
            raise ValueError("token transaction has no valid public key")
        if len(public) != 1952:
            raise ValueError("token transactions require an ML-DSA public key")
        return encode_pq_address(public)

    async def _validate_recipients(self, operation):
        """Require every value recipient to have an on-chain KEL inception."""
        if not hasattr(self.db, "blocks"):
            return
        from yadacoin.core.keyeventlog import KeyEventLog

        addresses = set()
        if operation.op == "transfer":
            addresses = {item["to"] for item in operation.transfers}
        elif operation.op == "transfer_with_permit":
            addresses = {operation.permit.owner}
            addresses.update(item["to"] for item in operation.transfers)
        elif operation.op == "mint":
            addresses = {operation.to}
        elif operation.op == "create":
            minter = getattr(operation, "minter", None)
            if not minter:
                return
            addresses = {minter}
        else:
            return
        for address in addresses:
            try:
                latest = await KeyEventLog.get_latest(
                    address=address, onchain_only=True
                )
            except Exception:
                latest = None
            if latest is None:
                raise ValueError(
                    f"token recipient {address} has no on-chain KEL inception"
                )

    async def apply_operation(self, operation, actor, block_index, txn_id):
        await self.load()
        events = self.ledger.apply(
            operation, actor, block_index=block_index, txn_id=txn_id
        )
        return events

    async def validate_block(self, block):
        """Validate a block's token ops against a copy of current state."""
        await self.load()
        index = int(block.index)
        candidate = TokenLedger.from_dict(self.ledger.to_dict())
        for transaction in block.transactions:
            relationship = getattr(transaction, "relationship", None)
            if not isinstance(relationship, TokenOperation):
                continue
            if index < CHAIN.TOKEN_OPERATIONS_FORK:
                raise ValueError("token operations are not active yet")
            if int(getattr(transaction, "version", 0) or 0) != (
                CHAIN.MULTI_ROTATION_TXN_VERSION
            ):
                raise ValueError("token operations require a version 8 transaction")
            actor = self._actor(transaction)
            await self._validate_recipients(relationship)
            candidate.apply(
                relationship,
                actor,
                block_index=index,
                txn_id=transaction.hash
                or getattr(transaction, "transaction_signature", ""),
            )
        return True

    async def apply_block(self, block):
        await self.load()
        index = int(block.index)
        if index < CHAIN.TOKEN_OPERATIONS_FORK:
            return []
        applied = []
        for transaction in block.transactions:
            relationship = getattr(transaction, "relationship", None)
            if not isinstance(relationship, TokenOperation):
                continue
            if int(getattr(transaction, "version", 0) or 0) != (
                CHAIN.MULTI_ROTATION_TXN_VERSION
            ):
                raise ValueError("token operations require a version 8 transaction")
            actor = self._actor(transaction)
            await self._validate_recipients(relationship)
            events = await self.apply_operation(
                relationship,
                actor,
                index,
                transaction.hash or getattr(transaction, "transaction_signature", ""),
            )
            applied.extend(events)
        if applied:
            await self.db.token_events.insert_many(
                [event.to_dict() for event in applied]
            )
            await self.save()
        return applied

    async def reverse_from(self, height):
        await self.load()
        cursor = self.db.token_events.find({"block_index": {"$gte": int(height)}}).sort(
            [("block_index", 1), ("seq", 1)]
        )
        documents = await cursor.to_list(None)
        events = [TokenEvent.from_dict(document) for document in documents]
        if events:
            self.ledger.reverse(events)
            await self.save()
        await self.db.token_events.delete_many({"block_index": {"$gte": int(height)}})
        return events
