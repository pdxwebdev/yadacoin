"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import copy
import re

MAX_UINT128 = 2**128 - 1

MAX_TOKEN_TRANSFERS_PER_ENTRY = 32

MAX_TOKEN_NAME_LENGTH = 64
MAX_TOKEN_SYMBOL_LENGTH = 16

_TOKEN_ID_RE = re.compile(r"[0-9a-f]{64}")
_AMOUNT_RE = re.compile(r"(0|[1-9][0-9]*)")


class TokenOperationException(Exception):
    def __init__(self, message, txn=None):
        super().__init__(message)
        self.txn = txn


def _parse_amount(value, field):
    if not isinstance(value, str):
        raise TokenOperationException(
            f"{field} must be a canonical decimal string, got {type(value).__name__}"
        )
    if not _AMOUNT_RE.fullmatch(value):
        raise TokenOperationException(
            f"{field} must be a canonical decimal string "
            f"(no sign, no leading zeros, no decimal point): {value!r}"
        )
    amount = int(value)
    if amount > MAX_UINT128:
        raise TokenOperationException(
            f"{field} exceeds uint128 max ({MAX_UINT128}): {value!r}"
        )
    return amount


def _parse_token_id(value, field="token_id"):
    if not isinstance(value, str) or not _TOKEN_ID_RE.fullmatch(value):
        raise TokenOperationException(f"{field} must be 64 lowercase hex characters")
    return value


def _validate_txn_id(value, field="txn_id"):
    if not isinstance(value, str) or not _TOKEN_ID_RE.fullmatch(value):
        raise TokenOperationException(f"{field} must be 64 lowercase hex characters")
    return value


def _is_valid_address(address):
    if not isinstance(address, str) or not address:
        return False
    from yadacoin.core.config import Config

    try:
        return bool(Config().address_is_valid(address))
    except Exception:
        return False


def _require_address(value, field):
    if not _is_valid_address(value):
        raise TokenOperationException(
            f"{field} must be a valid inception public_key_hash address"
        )
    return value


def _parse_transfers(value, field):
    if not isinstance(value, list):
        raise TokenOperationException(f"{field} must be a list")
    if len(value) == 0:
        raise TokenOperationException(f"{field} must contain at least one transfer")
    if len(value) > MAX_TOKEN_TRANSFERS_PER_ENTRY:
        raise TokenOperationException(
            f"{field} exceeds the maximum of {MAX_TOKEN_TRANSFERS_PER_ENTRY} transfers per entry"
        )
    parsed = []
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            raise TokenOperationException(f"{field}[{i}] must be an object")
        unknown = set(item) - {"to", "amount"}
        if unknown:
            raise TokenOperationException(
                f"{field}[{i}] has unknown fields: {sorted(unknown)}"
            )
        if "to" not in item or "amount" not in item:
            raise TokenOperationException(f"{field}[{i}] requires 'to' and 'amount'")
        parsed.append(
            {
                "to": _require_address(item["to"], f"{field}[{i}].to"),
                "amount": _parse_amount(item["amount"], f"{field}[{i}].amount"),
            }
        )
    return parsed


def _parse_name(value):
    if not isinstance(value, str) or not value.strip():
        raise TokenOperationException("name must be a non-empty string")
    value = value.strip()
    if len(value) > MAX_TOKEN_NAME_LENGTH:
        raise TokenOperationException(
            f"name exceeds {MAX_TOKEN_NAME_LENGTH} characters"
        )
    return value


def _parse_symbol(value):
    if not isinstance(value, str) or not value.strip():
        raise TokenOperationException("symbol must be a non-empty string")
    value = value.strip()
    if len(value) > MAX_TOKEN_SYMBOL_LENGTH:
        raise TokenOperationException(
            f"symbol exceeds {MAX_TOKEN_SYMBOL_LENGTH} characters"
        )
    return value


def _parse_decimals(value):
    if not isinstance(value, int) or isinstance(value, bool):
        raise TokenOperationException("decimals must be an integer")
    if value < 0 or value > 18:
        raise TokenOperationException("decimals must be between 0 and 18")
    return value


def _parse_bool(value, field):
    if not isinstance(value, bool):
        raise TokenOperationException(f"{field} must be a boolean")
    return value


def _lp(value):
    b = str(value).encode("utf-8")
    return f"{len(b)}:{b.decode('utf-8')}"


TOKEN_PERMIT_DOMAIN = "yadacoin/token-permit/v1"


def _parse_positive_int(value, field):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TokenOperationException(f"{field} must be a positive integer")
    return value


class TokenPermit:
    """Owner-signed authorization for a spender to move token value once."""

    def __init__(
        self,
        *,
        token_id,
        owner,
        spender,
        value,
        nonce,
        expires_at_block,
        version=1,
        domain=TOKEN_PERMIT_DOMAIN,
    ):
        if version != 1:
            raise TokenOperationException("unsupported token permit version")
        if domain != TOKEN_PERMIT_DOMAIN:
            raise TokenOperationException("invalid token permit domain")
        self.version = version
        self.domain = domain
        self.token_id = _parse_token_id(token_id)
        self.owner = _require_address(owner, "permit.owner")
        self.spender = _require_address(spender, "permit.spender")
        self.value = _parse_amount(value, "permit.value")
        self.nonce = _parse_positive_int(nonce, "permit.nonce")
        self.expires_at_block = _parse_positive_int(
            expires_at_block, "permit.expires_at_block"
        )

    def to_dict(self):
        return {
            "version": self.version,
            "domain": self.domain,
            "token_id": self.token_id,
            "owner": self.owner,
            "spender": self.spender,
            "value": str(self.value),
            "nonce": self.nonce,
            "expires_at_block": self.expires_at_block,
        }

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            raise TokenOperationException("permit must be a dict")
        return cls(**data)

    def _preimage_fields(self):
        return [
            ("version", str(self.version)),
            ("domain", self.domain),
            ("token_id", self.token_id),
            ("owner", self.owner),
            ("spender", self.spender),
            ("value", str(self.value)),
            ("nonce", str(self.nonce)),
            ("expires_at_block", str(self.expires_at_block)),
        ]

    def to_string(self):
        return "permit|" + "|".join(
            f"{_lp(k)}={_lp(v)}" for k, v in self._preimage_fields()
        )

    def signing_bytes(self):
        return self.to_string().encode("utf-8")

    def __eq__(self, other):
        if not isinstance(other, TokenPermit):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __hash__(self):
        return hash(self.to_string())


_CREATE_FIELDS = frozenset(
    {"name", "symbol", "decimals", "max_supply", "minter", "paused"}
)
_TRANSFER_FIELDS = frozenset({"token_id", "transfers"})
_PERMIT_TRANSFER_FIELDS = frozenset(
    {"token_id", "owner", "transfers", "permit", "proof"}
)
_MINT_FIELDS = frozenset({"token_id", "to", "amount"})
_BURN_FIELDS = frozenset({"token_id", "amount"})
_TOKEN_ID_FIELDS = frozenset({"token_id"})

_ALLOWED_FIELDS = {
    "create": _CREATE_FIELDS,
    "transfer": _TRANSFER_FIELDS,
    "transfer_with_permit": _PERMIT_TRANSFER_FIELDS,
    "mint": _MINT_FIELDS,
    "burn": _BURN_FIELDS,
    "pause": _TOKEN_ID_FIELDS,
    "unpause": _TOKEN_ID_FIELDS,
}

_REQUIRED_FIELDS = {
    "create": frozenset({"name", "symbol", "decimals"}),
    "transfer": frozenset({"token_id", "transfers"}),
    "transfer_with_permit": frozenset(
        {"token_id", "owner", "transfers", "permit", "proof"}
    ),
    "mint": frozenset({"token_id", "to", "amount"}),
    "burn": frozenset({"token_id", "amount"}),
    "pause": frozenset({"token_id"}),
    "unpause": frozenset({"token_id"}),
}


class TokenOperation:
    RELATIONSHIP_KEY = "token"
    OPS = frozenset(
        {
            "create",
            "transfer",
            "transfer_with_permit",
            "mint",
            "burn",
            "pause",
            "unpause",
        }
    )

    def __init__(self, op, **kwargs):
        if not isinstance(op, str) or op not in self.OPS:
            raise TokenOperationException(f"unknown token op: {op!r}")
        self.op = op
        unknown = set(kwargs) - _ALLOWED_FIELDS[op]
        if unknown:
            raise TokenOperationException(
                f"unknown fields for op {op!r}: {sorted(unknown)}"
            )
        missing = _REQUIRED_FIELDS[op] - set(kwargs)
        if missing:
            raise TokenOperationException(
                f"missing required fields for op {op!r}: {sorted(missing)}"
            )
        getattr(self, f"_init_{op}")(kwargs)

    def _init_create(self, kwargs):
        self.name = _parse_name(kwargs["name"])
        self.symbol = _parse_symbol(kwargs["symbol"])
        self.decimals = _parse_decimals(kwargs["decimals"])
        max_supply = kwargs.get("max_supply")
        self.max_supply = (
            None if max_supply is None else _parse_amount(max_supply, "max_supply")
        )
        minter = kwargs.get("minter")
        self.minter = None if minter is None else _require_address(minter, "minter")
        self.paused = _parse_bool(kwargs.get("paused", False), "paused")
        self.token_id = None

    def _init_transfer(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])
        self.transfers = _parse_transfers(kwargs["transfers"], "transfers")

    def _init_transfer_with_permit(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])
        self.owner = _require_address(kwargs["owner"], "owner")
        self.transfers = _parse_transfers(kwargs["transfers"], "transfers")
        self.permit = TokenPermit.from_dict(kwargs["permit"])
        from yadacoin.core.pqsignature import PQSignatureProof

        self.proof = PQSignatureProof.from_dict(kwargs["proof"])
        if self.permit.token_id != self.token_id:
            raise TokenOperationException("permit token_id does not match")
        if self.permit.owner != self.owner:
            raise TokenOperationException("permit owner does not match")
        if not self.proof.verify(self.permit.signing_bytes(), self.owner):
            raise TokenOperationException("invalid token permit proof")

    def _init_mint(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])
        self.to = _require_address(kwargs["to"], "to")
        self.amount = _parse_amount(kwargs["amount"], "amount")

    def _init_burn(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])
        self.amount = _parse_amount(kwargs["amount"], "amount")

    def _init_pause(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])

    def _init_unpause(self, kwargs):
        self.token_id = _parse_token_id(kwargs["token_id"])

    @staticmethod
    def from_dict(data):
        if not isinstance(data, dict):
            raise TokenOperationException("token operation must be a dict")
        if "op" not in data:
            raise TokenOperationException("token operation is missing 'op'")
        kwargs = {k: v for k, v in data.items() if k != "op"}
        return TokenOperation(data["op"], **kwargs)

    @staticmethod
    def from_relationship(relationship):
        if not isinstance(relationship, dict):
            raise TokenOperationException("relationship must be a dict")
        if TokenOperation.RELATIONSHIP_KEY not in relationship:
            raise TokenOperationException(
                f"relationship must contain a {TokenOperation.RELATIONSHIP_KEY!r} key"
            )
        return TokenOperation.from_dict(relationship[TokenOperation.RELATIONSHIP_KEY])

    def to_dict(self):
        if self.op == "create":
            out = {
                "op": "create",
                "name": self.name,
                "symbol": self.symbol,
                "decimals": self.decimals,
            }
            if self.max_supply is not None:
                out["max_supply"] = str(self.max_supply)
            if self.minter is not None:
                out["minter"] = self.minter
            out["paused"] = self.paused
            return out
        if self.op == "transfer":
            return {
                "op": "transfer",
                "token_id": self.token_id,
                "transfers": [
                    {"to": t["to"], "amount": str(t["amount"])} for t in self.transfers
                ],
            }
        if self.op == "transfer_with_permit":
            return {
                "op": "transfer_with_permit",
                "token_id": self.token_id,
                "owner": self.owner,
                "transfers": [
                    {"to": t["to"], "amount": str(t["amount"])} for t in self.transfers
                ],
                "permit": self.permit.to_dict(),
                "proof": self.proof.to_dict(),
            }
        if self.op == "mint":
            return {
                "op": "mint",
                "token_id": self.token_id,
                "to": self.to,
                "amount": str(self.amount),
            }
        if self.op == "burn":
            return {
                "op": "burn",
                "token_id": self.token_id,
                "amount": str(self.amount),
            }
        return {"op": self.op, "token_id": self.token_id}

    def _preimage_fields(self):
        fields = [("op", self.op)]
        if self.op == "create":
            fields.append(("name", self.name))
            fields.append(("symbol", self.symbol))
            fields.append(("decimals", str(self.decimals)))
            fields.append(
                ("max_supply", "" if self.max_supply is None else str(self.max_supply))
            )
            fields.append(("minter", self.minter or ""))
            fields.append(("paused", "1" if self.paused else "0"))
            return fields
        fields.append(("token_id", self.token_id))
        if self.op == "transfer":
            fields.append(("transfers", str(len(self.transfers))))
            for t in self.transfers:
                fields.append(("to", t["to"]))
                fields.append(("amount", str(t["amount"])))
            return fields
        if self.op == "transfer_with_permit":
            fields.append(("owner", self.owner))
            fields.append(("transfers", str(len(self.transfers))))
            for t in self.transfers:
                fields.append(("to", t["to"]))
                fields.append(("amount", str(t["amount"])))
            fields.append(("permit", self.permit.to_string()))
            fields.append(("permit_public_key", self.proof.public_key))
            fields.append(("permit_signature", self.proof.signature))
            return fields
        if self.op == "mint":
            fields.append(("to", self.to))
            fields.append(("amount", str(self.amount)))
            return fields
        if self.op == "burn":
            fields.append(("amount", str(self.amount)))
            return fields
        return fields

    def to_string(self):
        return "token|" + "|".join(
            f"{_lp(k)}={_lp(v)}" for k, v in self._preimage_fields()
        )

    def validate_structure(self):
        return TokenOperation.from_dict(self.to_dict())

    def __eq__(self, other):
        if not isinstance(other, TokenOperation):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __hash__(self):
        return hash(self.to_string())

    def __repr__(self):
        return f"TokenOperation({self.to_string()})"


def validate_token_relationship(relationship, version, height):
    """Enforce token fork/version/structural rules on a transaction relationship."""
    if not isinstance(relationship, TokenOperation):
        return
    from yadacoin.core.chain import CHAIN

    if int(height) < CHAIN.TOKEN_OPERATIONS_FORK:
        raise TokenOperationException(
            f"token operations not activated before fork height {CHAIN.TOKEN_OPERATIONS_FORK}"
        )
    if int(version or 0) != CHAIN.MULTI_ROTATION_TXN_VERSION:
        raise TokenOperationException(
            "token operations require a version 8 transaction"
        )
    relationship.validate_structure()


class TokenEvent:
    """A single delta produced by TokenLedger.apply.

    Carries both the signed delta and the pre-apply value so that
    TokenLedger.reverse can restore state exactly.
    """

    def __init__(
        self,
        *,
        seq,
        op,
        token_id,
        txn_id,
        block_index,
        account=None,
        delta_balance=0,
        prev_balance=None,
        permit_owner=None,
        permit_nonce=None,
        prev_permit_nonce=None,
        delta_supply=0,
        prev_supply=None,
        created_token=None,
        prev_paused=None,
        new_paused=None,
    ):
        self.seq = seq
        self.op = op
        self.token_id = token_id
        self.txn_id = txn_id
        self.block_index = block_index
        self.account = account
        self.delta_balance = delta_balance
        self.prev_balance = prev_balance
        self.permit_owner = permit_owner
        self.permit_nonce = permit_nonce
        self.prev_permit_nonce = prev_permit_nonce
        self.delta_supply = delta_supply
        self.prev_supply = prev_supply
        self.created_token = created_token
        self.prev_paused = prev_paused
        self.new_paused = new_paused

    def to_dict(self):
        return {
            "seq": self.seq,
            "op": self.op,
            "token_id": self.token_id,
            "txn_id": self.txn_id,
            "block_index": self.block_index,
            "account": self.account,
            "delta_balance": self.delta_balance,
            "prev_balance": self.prev_balance,
            "permit_owner": self.permit_owner,
            "permit_nonce": self.permit_nonce,
            "prev_permit_nonce": self.prev_permit_nonce,
            "delta_supply": self.delta_supply,
            "prev_supply": self.prev_supply,
            "created_token": self.created_token,
            "prev_paused": self.prev_paused,
            "new_paused": self.new_paused,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            seq=data.get("seq"),
            op=data.get("op"),
            token_id=data.get("token_id"),
            txn_id=data.get("txn_id"),
            block_index=data.get("block_index"),
            account=data.get("account"),
            delta_balance=data.get("delta_balance", 0),
            prev_balance=data.get("prev_balance"),
            permit_owner=data.get("permit_owner"),
            permit_nonce=data.get("permit_nonce"),
            prev_permit_nonce=data.get("prev_permit_nonce"),
            delta_supply=data.get("delta_supply", 0),
            prev_supply=data.get("prev_supply"),
            created_token=data.get("created_token"),
            prev_paused=data.get("prev_paused"),
            new_paused=data.get("new_paused"),
        )

    def __repr__(self):
        return (
            f"TokenEvent(seq={self.seq}, op={self.op!r}, token_id={self.token_id!r}, "
            f"txn_id={self.txn_id!r}, account={self.account!r}, "
            f"delta_balance={self.delta_balance}, delta_supply={self.delta_supply}, "
            f"permit_owner={self.permit_owner!r}, permit_nonce={self.permit_nonce!r})"
        )


class TokenLedger:
    """Pure in-memory token ledger.

    State lives in three dicts:
      tokens:        token_id -> token row dict
      balances:      token_id -> account -> int balance (zero entries are removed)
      permit_nonces: token_id -> owner -> last used permit nonce

    apply() validates fully before mutating, so a failed op leaves state untouched.
    reverse() undoes a list of events (typically one apply() call's worth) in
    reverse order, restoring the exact prior state.
    """

    def __init__(self):
        self.tokens = {}
        self.balances = {}
        self.permit_nonces = {}

    def to_dict(self):
        return {
            "tokens": copy.deepcopy(self.tokens),
            "balances": copy.deepcopy(self.balances),
            "permit_nonces": copy.deepcopy(self.permit_nonces),
        }

    @classmethod
    def from_dict(cls, data):
        ledger = cls()
        ledger.tokens = copy.deepcopy(data.get("tokens", {}))
        ledger.balances = copy.deepcopy(data.get("balances", {}))
        ledger.permit_nonces = copy.deepcopy(data.get("permit_nonces", {}))
        return ledger

    def token_exists(self, token_id):
        return token_id in self.tokens

    def get_token(self, token_id):
        token = self.tokens.get(token_id)
        return dict(token) if token is not None else None

    def balance_of(self, token_id, account):
        return self.balances.get(token_id, {}).get(account, 0)

    def total_supply(self, token_id):
        token = self.tokens.get(token_id)
        return token["total_supply"] if token else None

    def _get_token(self, token_id):
        token = self.tokens.get(token_id)
        if token is None:
            raise TokenOperationException(f"unknown token_id: {token_id}")
        return token

    @staticmethod
    def _require_active(token):
        if token["paused"]:
            raise TokenOperationException("token is paused")

    def apply(self, op, actor, block_index=0, txn_id=""):
        if isinstance(op, dict):
            op = TokenOperation.from_dict(op)
        if not isinstance(op, TokenOperation):
            raise TokenOperationException("op must be a TokenOperation or dict")
        if not isinstance(actor, str) or not actor:
            raise TokenOperationException("actor must be a non-empty string")
        _validate_txn_id(txn_id)
        block_index = int(block_index)

        handler = getattr(self, f"_apply_{op.op}")
        events = handler(op, actor, block_index, txn_id)
        for seq, event in enumerate(events):
            event.seq = seq
        return events

    def reverse(self, events):
        for event in reversed(list(events)):
            self._reverse_event(event)
        for token_id in list(self.balances):
            if not self.balances[token_id]:
                del self.balances[token_id]
        for token_id in list(self.permit_nonces):
            if not self.permit_nonces[token_id]:
                del self.permit_nonces[token_id]

    def _reverse_event(self, event):
        token_id = event.token_id
        if event.created_token is not None:
            self.tokens.pop(token_id, None)
            return
        if event.account is not None:
            balances = self.balances.get(token_id)
            if event.prev_balance is None:
                if balances:
                    balances.pop(event.account, None)
            else:
                self.balances.setdefault(token_id, {})[
                    event.account
                ] = event.prev_balance
        if event.permit_owner is not None:
            nonces = self.permit_nonces.get(token_id)
            if event.prev_permit_nonce is None:
                if nonces:
                    nonces.pop(event.permit_owner, None)
            else:
                self.permit_nonces.setdefault(token_id, {})[
                    event.permit_owner
                ] = event.prev_permit_nonce
        if event.prev_supply is not None:
            token = self.tokens.get(token_id)
            if token is not None:
                token["total_supply"] = event.prev_supply
        if event.prev_paused is not None:
            token = self.tokens.get(token_id)
            if token is not None:
                token["paused"] = event.prev_paused

    def _delta_balance(self, events, op, token_id, txn_id, block_index, account, delta):
        balances = self.balances.setdefault(token_id, {})
        prev = balances.get(account)
        prev_value = prev if prev is not None else 0
        new_value = prev_value + delta
        if new_value < 0:
            raise TokenOperationException(
                f"insufficient balance for {account} on token {token_id}"
            )
        if new_value == 0:
            balances.pop(account, None)
            if not balances:
                self.balances.pop(token_id, None)
        else:
            balances[account] = new_value
        events.append(
            TokenEvent(
                seq=0,
                op=op,
                token_id=token_id,
                txn_id=txn_id,
                block_index=block_index,
                account=account,
                delta_balance=delta,
                prev_balance=prev,
            )
        )

    def _apply_create(self, op, actor, block_index, txn_id):
        token_id = txn_id
        if token_id in self.tokens:
            raise TokenOperationException(f"token already exists: {token_id}")
        token = {
            "token_id": token_id,
            "name": op.name,
            "symbol": op.symbol,
            "decimals": op.decimals,
            "max_supply": op.max_supply,
            "minter": op.minter,
            "issuer": actor,
            "paused": op.paused,
            "total_supply": 0,
        }
        self.tokens[token_id] = token
        return [
            TokenEvent(
                seq=0,
                op="create",
                token_id=token_id,
                txn_id=txn_id,
                block_index=block_index,
                delta_supply=0,
                prev_supply=None,
                created_token=dict(token),
            )
        ]

    def _apply_transfer(self, op, actor, block_index, txn_id):
        token = self._get_token(op.token_id)
        self._require_active(token)
        total = sum(t["amount"] for t in op.transfers)
        if self.balance_of(op.token_id, actor) < total:
            raise TokenOperationException(
                f"insufficient balance for {actor} on token {op.token_id}"
            )
        events = []
        if total > 0:
            self._delta_balance(
                events, "transfer", op.token_id, txn_id, block_index, actor, -total
            )
        for t in op.transfers:
            if t["amount"] == 0:
                continue
            self._delta_balance(
                events,
                "transfer",
                op.token_id,
                txn_id,
                block_index,
                t["to"],
                t["amount"],
            )
        return events

    def _last_permit_nonce(self, token_id, owner):
        return self.permit_nonces.get(token_id, {}).get(owner)

    def _apply_transfer_with_permit(self, op, actor, block_index, txn_id):
        token = self._get_token(op.token_id)
        self._require_active(token)
        permit = op.permit
        if actor != permit.spender:
            raise TokenOperationException(
                "permit spender does not match transaction actor"
            )
        if block_index > permit.expires_at_block:
            raise TokenOperationException("token permit has expired")
        last_nonce = self._last_permit_nonce(op.token_id, permit.owner)
        if last_nonce is not None and permit.nonce <= last_nonce:
            raise TokenOperationException("token permit nonce has already been used")
        total = sum(t["amount"] for t in op.transfers)
        if total > permit.value:
            raise TokenOperationException("token permit value exceeded")
        if self.balance_of(op.token_id, permit.owner) < total:
            raise TokenOperationException(
                f"insufficient balance for {permit.owner} on token {op.token_id}"
            )
        events = []
        if total > 0:
            self._delta_balance(
                events,
                "transfer_with_permit",
                op.token_id,
                txn_id,
                block_index,
                permit.owner,
                -total,
            )
        for transfer in op.transfers:
            if transfer["amount"] == 0:
                continue
            self._delta_balance(
                events,
                "transfer_with_permit",
                op.token_id,
                txn_id,
                block_index,
                transfer["to"],
                transfer["amount"],
            )
        self.permit_nonces.setdefault(op.token_id, {})[permit.owner] = permit.nonce
        events.append(
            TokenEvent(
                seq=0,
                op="permit",
                token_id=op.token_id,
                txn_id=txn_id,
                block_index=block_index,
                permit_owner=permit.owner,
                permit_nonce=permit.nonce,
                prev_permit_nonce=last_nonce,
            )
        )
        return events

    def _apply_mint(self, op, actor, block_index, txn_id):
        token = self._get_token(op.token_id)
        self._require_active(token)
        minter = token.get("minter")
        if not minter or actor != minter:
            raise TokenOperationException("only the token minter may mint")
        prev_supply = token["total_supply"]
        new_supply = prev_supply + op.amount
        if new_supply > MAX_UINT128:
            raise TokenOperationException("mint exceeds uint128 max supply")
        if token["max_supply"] is not None and new_supply > token["max_supply"]:
            raise TokenOperationException("mint exceeds max_supply")
        token["total_supply"] = new_supply
        events = [
            TokenEvent(
                seq=0,
                op="mint",
                token_id=op.token_id,
                txn_id=txn_id,
                block_index=block_index,
                delta_supply=op.amount,
                prev_supply=prev_supply,
            )
        ]
        if op.amount > 0:
            balance_events = []
            self._delta_balance(
                balance_events,
                "mint",
                op.token_id,
                txn_id,
                block_index,
                op.to,
                op.amount,
            )
            events.extend(balance_events)
        return events

    def _apply_burn(self, op, actor, block_index, txn_id):
        token = self._get_token(op.token_id)
        self._require_active(token)
        if self.balance_of(op.token_id, actor) < op.amount:
            raise TokenOperationException(
                f"insufficient balance for {actor} on token {op.token_id}"
            )
        prev_supply = token["total_supply"]
        if op.amount > prev_supply:
            raise TokenOperationException("burn exceeds total supply")
        token["total_supply"] = prev_supply - op.amount
        events = [
            TokenEvent(
                seq=0,
                op="burn",
                token_id=op.token_id,
                txn_id=txn_id,
                block_index=block_index,
                delta_supply=-op.amount,
                prev_supply=prev_supply,
            )
        ]
        if op.amount > 0:
            balance_events = []
            self._delta_balance(
                balance_events,
                "burn",
                op.token_id,
                txn_id,
                block_index,
                actor,
                -op.amount,
            )
            events.extend(balance_events)
        return events

    def _set_paused(self, op, actor, block_index, txn_id, paused):
        token = self._get_token(op.token_id)
        issuer = token.get("issuer")
        minter = token.get("minter")
        if actor != issuer and not (minter and actor == minter):
            raise TokenOperationException(
                "only the issuer or the minter may pause or unpause"
            )
        prev = token["paused"]
        token["paused"] = paused
        return [
            TokenEvent(
                seq=0,
                op=op.op,
                token_id=op.token_id,
                txn_id=txn_id,
                block_index=block_index,
                prev_paused=prev,
                new_paused=paused,
            )
        ]

    def _apply_pause(self, op, actor, block_index, txn_id):
        return self._set_paused(op, actor, block_index, txn_id, True)

    def _apply_unpause(self, op, actor, block_index, txn_id):
        return self._set_paused(op, actor, block_index, txn_id, False)
