"""Configurable integration scenarios for YadaCoin.

Scenarios are JSON documents under ``tests/integration/scenarios``. A scenario
is a list of declarative steps executed against the real core modules: the KEL
v8 rotation scaffold, the token ledger, the PQ hybrid envelope, and the fork
gates. No external services are required.
"""

import asyncio
import base64
import hashlib
import importlib
import inspect
import json
import re
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.keyrotation import derive_secure_path
from yadacoin.core.transaction import Transaction

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
REPO_ROOT = Path(__file__).resolve().parents[2]
FORK_KEYS = (
    "KEL_MULTI_ROTATION_FORK",
    "KEL_ROTATION_PAIR_REMOVAL_FORK",
    "TOKEN_OPERATIONS_FORK",
    "PQ_COMMITMENT_FORK",
    "PQ_SIGNATURE_FORK",
    "ML_KEM_FORK",
    "CREDENTIAL_CLAIMS_FORK",
    "SECRET_ANNOUNCEMENT_FORK",
    "KEL_BRANCH_DEVICE_FORK",
    "KEL_CROSS_KEY_SPENDING_FORK",
)
SCENARIO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_REF_RE = re.compile(r"^(?:\$\{([A-Za-z0-9_.\-]+)\}|\$([A-Za-z0-9_.\-]+))$")
_STEP_KEYS = {"action", "label", "expect_error", "save_as"}

_ACTION_ORDER = []
_MISSING = object()


class ScenarioError(Exception):
    pass


class ScenarioSkipped(Exception):
    pass


def action(name):
    def register(handler):
        ACTIONS[name] = handler
        _ACTION_ORDER.append(name)
        return handler

    return register


ACTIONS = {}

FEATURE_MODULES = {
    "multi_rotation": "yadacoin.core.dualrotation",
    "pq": "yadacoin.core.pqcrypto",
    "tokens": "yadacoin.core.tokenoperation",
    "credentials": "yadacoin.core.claimannouncement",
    "revocation": "yadacoin.core.revocationannouncement",
    "secret_announcement": "yadacoin.core.secretannouncement",
    "kemenvelope": "yadacoin.core.kemenvelope",
    "keymanager": "plugins.keymanager.service",
    "secretvault": "plugins.secretvault.service",
    "deviceprovision": "plugins.deviceprovision.service",
}
_feature_cache = {}


def _feature_module(name):
    module_name = FEATURE_MODULES.get(name)
    if module_name is None:
        return None
    if name in _feature_cache:
        return _feature_cache[name]
    try:
        module = importlib.import_module(module_name)
    except Exception:
        module = False
    _feature_cache[name] = module
    return module


def feature_available(name):
    if name not in FEATURE_MODULES:
        return True
    module = _feature_module(name)
    if not module:
        return False
    if name == "multi_rotation":
        return hasattr(CHAIN, "MULTI_ROTATION_TXN_VERSION") and hasattr(
            Transaction, "_verify_multi_rotation"
        )
    return True


def scenario_availability(spec):
    missing = [
        name for name in spec.get("features") or [] if not feature_available(name)
    ]
    if missing:
        return False, "feature unavailable: " + ", ".join(missing)
    return True, ""


def _require_feature(name):
    if not feature_available(name):
        raise ScenarioSkipped(f"{name} code is not present on this branch")
    return _feature_module(name)


def _token_operation_class():
    return _require_feature("tokens").TokenOperation


def mldsa_available():
    module = _feature_module("pq")
    if not module:
        return False
    try:
        return bool(module.mldsa_available())
    except Exception:
        return False


def _ensure_config():
    instance = Config._instance
    if instance is not None and getattr(instance, "initialized", False):
        return instance
    return Config(
        {
            "modes": ["node"],
            "public_key": (
                "021487409d61f795be71d51f3af9b23fb08f024b51888af52edb1ad4a191c888c4"
            ),
            "private_key": (
                "3bb355f8fff1b894320fb5764b3f16e3395d37493b87cb5889e517e0d474376a"
            ),
            "mongodb_host": "localhost",
            "database": "yadacoin_integration",
            "site_database": "yadacoin_integrationsite",
            "peer_host": "198.51.100.10",
            "peer_port": 8000,
            "serve_host": "127.0.0.1",
            "serve_port": 8011,
            "callbackurl": "http://127.0.0.1:8011/create-relationship",
            "network": "regnet",
        }
    )


def _json_safe(value):
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return str(value)


def _identity_key(seed):
    digest = hashlib.sha256(
        b"yadacoin-integration-identity:" + str(seed).encode("utf-8")
    ).digest()
    return PrivateKey(digest)


def _address_of(public_key_bytes):
    return str(P2PKHBitcoinAddress.from_pubkey(public_key_bytes))


class ScenarioContext:
    def __init__(self, spec, overrides=None, emit=None):
        self.spec = spec
        self.config = dict(spec.get("config") or {})
        self.config.update(overrides or {})
        self.emit = emit or (lambda event: None)
        self._ledger = None
        self.identities = {}
        self.pq = {}
        self.vars = {}
        self.height = int(self.config.get("height", 0))
        self.token_events = []
        self._txn_seq = 0
        self._saved_forks = {}

    @property
    def ledger(self):
        if self._ledger is None:
            self._ledger = _require_feature("tokens").TokenLedger()
        return self._ledger

    def identity(self, name):
        try:
            return self.identities[name]
        except KeyError:
            raise ScenarioError(f"unknown identity: {name!r}")

    def lookup(self, path):
        parts = path.split(".")
        root_name = parts[0]
        if root_name in self.identities:
            current = self.identities[root_name]
        elif root_name in self.pq:
            current = self.pq[root_name]
        elif root_name in self.vars:
            current = self.vars[root_name]
        elif root_name == "config":
            current = self.config
        elif root_name == "height":
            return self.height if len(parts) == 1 else None
        else:
            raise ScenarioError(f"unknown reference: {path!r}")
        for part in parts[1:]:
            if isinstance(current, dict):
                if part not in current:
                    raise ScenarioError(f"unknown reference: {path!r}")
                current = current[part]
            else:
                current = getattr(current, part, None)
        return current

    def deref(self, value):
        if isinstance(value, str):
            match = _REF_RE.match(value)
            if match:
                return self.lookup(match.group(1) or match.group(2))
        return value

    def resolve(self, value):
        if isinstance(value, dict):
            return {key: self.resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        if isinstance(value, str):
            match = _REF_RE.match(value)
            if match:
                return self.lookup(match.group(1) or match.group(2))
        return value

    def next_txn_id(self, label):
        self._txn_seq += 1
        seed = f"{self.height}:{self._txn_seq}:{label}:{time.time_ns()}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()

    def apply_fork_overrides(self):
        for key in FORK_KEYS:
            if key in self.config:
                self._saved_forks[key] = getattr(CHAIN, key, _MISSING)
                setattr(CHAIN, key, int(self.config[key]))
        if "MAX_ROTATIONS_PER_TXN" in self.config:
            self._saved_forks["MAX_ROTATIONS_PER_TXN"] = getattr(
                CHAIN, "MAX_ROTATIONS_PER_TXN", _MISSING
            )
            setattr(
                CHAIN,
                "MAX_ROTATIONS_PER_TXN",
                int(self.config["MAX_ROTATIONS_PER_TXN"]),
            )

    def restore_fork_overrides(self):
        for key, value in self._saved_forks.items():
            if value is _MISSING:
                if hasattr(CHAIN, key):
                    delattr(CHAIN, key)
            else:
                setattr(CHAIN, key, value)
        self._saved_forks = {}


@action("identity.create")
def identity_create(ctx, step):
    name = step.get("id") or step.get("name")
    if not name:
        raise ScenarioError("identity.create requires id")
    key = _identity_key(step.get("seed", name))
    public_key = key.public_key.format(compressed=True)
    identity = {
        "name": name,
        "private_key": key.secret.hex(),
        "public_key": public_key.hex(),
        "address": _address_of(public_key),
    }
    ctx.identities[name] = identity
    ctx.emit(
        {
            "type": "note",
            "message": f"identity {name} = {identity['address']}",
        }
    )
    return {"address": identity["address"]}


@action("chain.advance")
def chain_advance(ctx, step):
    blocks = int(step.get("blocks", 1))
    if blocks < 0:
        raise ScenarioError("blocks must be >= 0")
    ctx.height += blocks
    return {"height": ctx.height}


@action("chain.reorg")
def chain_reorg(ctx, step):
    target = int(step["to_height"])
    if target >= ctx.height:
        raise ScenarioError(
            f"reorg target {target} must be below current height {ctx.height}"
        )
    revert = [event for event in ctx.token_events if event.block_index > target]
    ctx.ledger.reverse(revert)
    ctx.token_events = [
        event for event in ctx.token_events if event.block_index <= target
    ]
    ctx.height = target
    return {"height": target, "reverted_events": len(revert)}


@action("token.op")
def token_op(ctx, step):
    _ensure_config()
    step = ctx.resolve(step)
    actor_name = step["actor"]
    actor = ctx.identity(actor_name)["address"]
    op_name = step["op"]
    ignored = _STEP_KEYS | {"actor", "op", "txn_id"}
    fields = {key: value for key, value in step.items() if key not in ignored}
    op = _token_operation_class()(op_name, **fields)
    op.validate_structure()
    txn_id = step.get("txn_id") or ctx.next_txn_id(f"{actor_name}:{op_name}")
    events = ctx.ledger.apply(op, actor, block_index=ctx.height, txn_id=txn_id)
    ctx.token_events.extend(events)
    if op_name == "create":
        ctx.vars.setdefault("token_ids", {})[actor_name] = txn_id
        ctx.vars.setdefault("token", txn_id)
        if step.get("save_as"):
            ctx.vars[step["save_as"]] = txn_id
    return {
        "token_id": txn_id,
        "op": op_name,
        "events": len(events),
        "height": ctx.height,
    }


@action("token.permit_transfer")
def token_permit_transfer(ctx, step):
    _ensure_config()
    step = ctx.resolve(step)
    from yadacoin.core.pqsignature import PQSignatureProof
    from yadacoin.core.tokenoperation import TokenPermit

    token_id = step["token_id"]
    owner_pq = ctx.pq[step["owner_pq"]]
    permit = TokenPermit(
        token_id=token_id,
        owner=owner_pq["address"],
        spender=step["spender"],
        value=step["value"],
        nonce=int(step["nonce"]),
        expires_at_block=int(step.get("expires_at_block", ctx.height + 1000)),
    )
    proof = PQSignatureProof.sign(
        permit.signing_bytes(), owner_pq["private_key"], owner_pq["public"]
    )
    op = _token_operation_class()(
        "transfer_with_permit",
        token_id=token_id,
        owner=owner_pq["address"],
        transfers=step["transfers"],
        permit=permit.to_dict(),
        proof=proof.to_dict(),
    )
    op.validate_structure()
    txn_id = step.get("txn_id") or ctx.next_txn_id("permit_transfer")
    events = ctx.ledger.apply(
        op, step["spender"], block_index=ctx.height, txn_id=txn_id
    )
    ctx.token_events.extend(events)
    return {
        "token_id": token_id,
        "op": "transfer_with_permit",
        "events": len(events),
        "nonce": permit.nonce,
    }


@action("assert.token")
def assert_token(ctx, step):
    step = ctx.resolve(step)
    token_id = step["token_id"]
    kind = step["kind"]
    if kind == "balance":
        actual = ctx.ledger.balance_of(token_id, step["account"])
        expected = int(step["expected"])
    elif kind == "supply":
        actual = ctx.ledger.total_supply(token_id)
        expected = int(step["expected"])
    elif kind == "permit_nonce":
        actual = ctx.ledger.permit_nonces.get(token_id, {}).get(step["account"], 0)
        expected = int(step["expected"])
    elif kind == "exists":
        actual = ctx.ledger.token_exists(token_id)
        expected = bool(step["expected"])
    elif kind == "paused":
        token = ctx.ledger.get_token(token_id)
        actual = None if token is None else token["paused"]
        expected = bool(step["expected"])
    else:
        raise ScenarioError(f"unknown token assertion: {kind!r}")
    if actual != expected:
        raise AssertionError(f"{kind} expected {expected!r}, got {actual!r}")
    return {"kind": kind, "actual": actual}


@action("token.roundtrip")
def token_roundtrip(ctx, step):
    _ensure_config()
    step = ctx.resolve(step)
    payload = step["op"]
    token_module = _require_feature("tokens")
    TokenOperation = token_module.TokenOperation
    op = TokenOperation.from_dict(payload)
    identity = ctx.identity(step["identity"])
    txn = Transaction(
        relationship={TokenOperation.RELATIONSHIP_KEY: op.to_dict()},
        public_key=identity["public_key"],
        version=int(step.get("version", CHAIN.MULTI_ROTATION_TXN_VERSION)),
    )
    if not isinstance(txn.relationship, TokenOperation):
        raise AssertionError("Transaction did not parse the token relationship")
    data = txn.to_dict()
    wrapped = data.get("relationship")
    if not isinstance(wrapped, dict) or TokenOperation.RELATIONSHIP_KEY not in wrapped:
        raise AssertionError("Transaction.to_dict did not wrap the token relationship")
    parsed = Transaction.from_dict(data)
    if not isinstance(parsed.relationship, TokenOperation):
        raise AssertionError("Transaction.from_dict did not restore TokenOperation")
    if parsed.relationship.to_dict() != op.to_dict():
        raise AssertionError("token relationship did not round-trip")
    return {
        "op": parsed.relationship.op,
        "token_string": parsed.relationship.to_string(),
    }


def _claim_module():
    return _require_feature("credentials")


def _credential_module():
    _require_feature("credentials")
    from yadacoin.core import credentialannouncement

    return credentialannouncement


def _revocation_module():
    return _require_feature("revocation")


@action("claim.build")
def claim_build(ctx, step):
    module = _claim_module()
    claim = module.ClaimAnnouncement(
        claim_id=step["claim_id"],
        claim_version=int(step.get("claim_version", 1)),
        description=step["description"],
        fields=list(step["fields"]),
        issued_at=int(step.get("issued_at", time.time())),
        delegates=step.get("delegates"),
    )
    doc = claim.to_dict()
    ctx.vars[step.get("save_as", "claim")] = doc
    return {"claim_id": doc["claim_id"], "claim_version": doc["claim_version"]}


@action("claim.roundtrip")
def claim_roundtrip(ctx, step):
    _ensure_config()
    module = _claim_module()
    doc = ctx.deref(step["doc"])
    identity = ctx.identity(step["identity"])
    version = int(step.get("version", getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 7)))
    txn = Transaction(
        relationship={"claim": doc},
        public_key=identity["public_key"],
        version=version,
    )
    if not isinstance(txn.relationship, module.ClaimAnnouncement):
        raise AssertionError("Transaction did not parse the claim relationship")
    data = txn.to_dict()
    wrapped = data.get("relationship")
    if not isinstance(wrapped, dict) or "claim" not in wrapped:
        raise AssertionError("Transaction.to_dict did not wrap the claim relationship")
    parsed = Transaction.from_dict(data)
    if not isinstance(parsed.relationship, module.ClaimAnnouncement):
        raise AssertionError("Transaction.from_dict did not restore ClaimAnnouncement")
    original = module.ClaimAnnouncement.from_dict(doc)
    if parsed.relationship.to_dict() != original.to_dict():
        raise AssertionError("claim relationship did not round-trip")
    ctx.vars[step.get("save_as", "claim_announcement")] = parsed.relationship
    return {"preimage": parsed.relationship.to_string()}


@action("credential.build")
def credential_build(ctx, step):
    module = _credential_module()
    identity = ctx.identity(step["identity"])
    expires = int(step.get("expires", time.time() + 3600))
    claim = step["claim"]
    vc = {
        "@context": ["https://www.w3.org/ns/credentials/v2"],
        "type": [
            "VerifiableCredential",
            step.get("credential_type", claim[:1].upper() + claim[1:] + "Credential"),
        ],
        "issuer": step.get("vc_issuer", "did:yadacoin:" + identity["name"]),
        "credentialSubject": {
            "id": step["subject"],
            **step.get("subject_fields", {claim: True}),
        },
        "expires": expires,
        "proof": {
            "commitment": "02" + "11" * 32,
            "R": "02" + "22" * 32,
            "s": "33" * 32,
        },
    }
    credential = module.CredentialAnnouncement(
        subject_username_signature=step["subject"],
        claim=claim,
        expires=expires,
        vc=vc,
        version=int(step.get("version", 2)),
        subject_identity_announcement=step.get("subject_identity_announcement"),
        issuer_identity_announcement=step.get("issuer_identity_announcement"),
        issuer_username_signature=step.get("issuer_username_signature"),
        claim_transaction_id=step.get("claim_transaction_id"),
    )
    ctx.vars[step.get("save_as", "credential")] = credential
    return credential.to_dict()


@action("credential.roundtrip")
def credential_roundtrip(ctx, step):
    _ensure_config()
    module = _credential_module()
    credential = ctx.deref(step["credential"])
    identity = ctx.identity(step["identity"])
    version = int(step.get("version", getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 7)))
    txn = Transaction(
        relationship={"credential": credential.to_dict()},
        public_key=identity["public_key"],
        version=version,
    )
    if not isinstance(txn.relationship, module.CredentialAnnouncement):
        raise AssertionError("Transaction did not parse the credential relationship")
    data = txn.to_dict()
    wrapped = data.get("relationship")
    if not isinstance(wrapped, dict) or "credential" not in wrapped:
        raise AssertionError(
            "Transaction.to_dict did not wrap the credential relationship"
        )
    parsed = Transaction.from_dict(data)
    if not isinstance(parsed.relationship, module.CredentialAnnouncement):
        raise AssertionError(
            "Transaction.from_dict did not restore CredentialAnnouncement"
        )
    if parsed.relationship.to_dict() != credential.to_dict():
        raise AssertionError("credential relationship did not round-trip")
    preimage = parsed.relationship.to_string()
    ctx.vars[step.get("save_as", "credential_preimage")] = preimage
    return {
        "preimage": preimage,
        "version": parsed.relationship.version,
        "claim_transaction_id": parsed.relationship.claim_transaction_id,
    }


@action("revocation.build")
def revocation_build(ctx, step):
    module = _revocation_module()
    revocation = module.RevocationAnnouncement(
        grant_transaction_id=step["grant_transaction_id"],
        reason=step.get("reason", "other"),
        issued_at=int(step.get("issued_at", time.time())),
    )
    doc = revocation.to_dict()
    ctx.vars[step.get("save_as", "revocation")] = doc
    return {
        "grant_transaction_id": doc["grant_transaction_id"],
        "reason": doc["reason"],
    }


@action("revocation.index")
def revocation_index(ctx, step):
    module = _revocation_module()
    docs = [ctx.deref(doc) for doc in step.get("docs") or []]
    index = module.build_revocation_index(docs)
    ctx.vars[step.get("save_as", "revocation_index")] = index
    ctx.vars[step.get("count_as", "revocation_count")] = len(index)
    return {"revoked": len(index)}


@action("revocation.assert")
def revocation_assert(ctx, step):
    index = ctx.deref(step["index"])
    actual = index.is_revoked(step["grant_transaction_id"])
    expected = bool(step.get("expected", True))
    if actual != expected:
        raise AssertionError(f"revocation expected {expected}, got {actual}")
    return {"revoked": actual}


@action("revocation.revoked_claims")
def revocation_revoked_claims(ctx, step):
    index = ctx.deref(step["index"])
    grants = ctx.deref(step.get("grants") or [])
    values = sorted(
        f"{issuer}::{claim}" for issuer, claim in index.revoked_issuer_claims(grants)
    )
    ctx.vars[step.get("save_as", "revoked_claims")] = values
    return {"revoked_claims": values}


@action("announcement.verify")
async def announcement_verify(ctx, step):
    _ensure_config()
    kind = step["kind"]
    if kind == "claim":
        module = _claim_module()
        relationship_key = "claim"
        relationship_class = module.ClaimAnnouncement
    elif kind == "revocation":
        module = _revocation_module()
        relationship_key = "revocation"
        relationship_class = module.RevocationAnnouncement
    elif kind == "secret":
        module = _require_feature("secret_announcement")
        relationship_key = "secret"
        relationship_class = module.SecretAnnouncement
    else:
        raise ScenarioError(f"unknown announcement kind: {kind!r}")
    doc = ctx.deref(step["doc"])
    identity = ctx.identity(step["identity"])
    pq_name = step.get("pq")
    version = int(step.get("version", 8 if pq_name else 7))
    if pq_name:
        pq = ctx.pq[pq_name]
        pqcrypto = _require_feature("pq")
        txn = Transaction(
            relationship={relationship_key: doc},
            public_key=pq["public_hex"],
            version=version,
        )
    else:
        txn = Transaction(
            relationship={relationship_key: doc},
            public_key=identity["public_key"],
            version=version,
        )
    if not isinstance(txn.relationship, relationship_class):
        raise AssertionError("Transaction did not parse the announcement relationship")
    txn.relationship_hash = hashlib.sha256(
        txn.relationship.to_string().encode("utf-8")
    ).hexdigest()
    txn.hash = await txn.generate_hash()
    if pq_name:
        txn.transaction_signature = pqcrypto.mldsa_sign(
            txn.hash.encode("utf-8"), ctx.pq[pq_name]["private_key"]
        )
    else:
        signature = PrivateKey(bytes.fromhex(identity["private_key"])).sign(
            txn.hash.encode("utf-8")
        )
        txn.transaction_signature = base64.b64encode(signature).decode("ascii")
    # Announcement txns are value-less; marking them coinbase-shaped skips the
    # UTXO spend walk, which needs a full block and database.
    txn.coinbase = True
    block = SimpleNamespace(index=int(step.get("height", ctx.height)))
    verify_kwargs = {
        "check_credential_announcement": bool(step.get("check", False)),
        "block": block,
        "mempool": bool(step.get("mempool", False)),
    }
    if kind == "revocation":
        # The grant and its issuer live in chain storage; the lab has no database
        # rows, so the issuer-binding check is covered by unit tests instead.
        with patch.object(txn, "assert_revocation_issuer", new=AsyncMock()):
            await txn.verify(**verify_kwargs)
    elif kind == "secret":
        await txn.verify(**verify_kwargs)
    else:
        # Claim uniqueness and delegate resolution read chain storage; the lab has
        # no database rows, so both are covered by unit tests instead.
        with patch.object(txn, "assert_unique_claim", new=AsyncMock()), patch.object(
            txn, "assert_delegate_references", new=AsyncMock()
        ):
            await txn.verify(**verify_kwargs)
    return {"verified": True, "height": block.index}


@action("rotation.build")
def rotation_build(ctx, step):
    count = int(step.get("count", 2))
    max_rotations = int(step.get("max", getattr(CHAIN, "MAX_ROTATIONS_PER_TXN", 4)))
    dual = _require_feature("multi_rotation")
    if count < 2:
        raise ScenarioError("rotation count must be >= 2")
    seed = str(step.get("seed", "rotation"))
    private_key = hashlib.sha256(("rot-key:" + seed).encode("utf-8")).digest()
    chain_code = hashlib.sha256(("rot-cc:" + seed).encode("utf-8")).digest()
    second_factor = str(step.get("second_factor", "integration"))
    current = {"private_key": private_key, "chain_code": chain_code}
    keys = []
    for _ in range(count + 2):
        current = derive_secure_path(
            current["private_key"], current["chain_code"], second_factor
        )
        keys.append(dict(current))

    def derive(index):
        key = PrivateKey(keys[index]["private_key"])
        public_key = key.public_key.format(compressed=True)
        return _address_of(public_key), public_key.hex()

    elements = []
    previous_key_hash = "1IntegrationPrev"
    for index in range(count):
        public_key_hash, public_key = derive(index)
        signature = ""
        if index:
            placeholder = PrivateKey(keys[index]["private_key"]).sign(
                b"rotation-placeholder"
            )
            signature = base64.b64encode(placeholder).decode("utf-8")
        elements.append(
            dual.KELRotationElement(
                public_key_hash=public_key_hash,
                prerotated_key_hash=derive(index + 1)[0],
                twice_prerotated_key_hash=derive(index + 2)[0],
                public_key=public_key,
                signature=signature,
                prev_public_key_hash=previous_key_hash,
            )
        )
        previous_key_hash = public_key_hash
    dual.validate_rotations(elements, max_rotations=max_rotations, reveals_keys=True)
    name = step.get("save_as", "rotations")
    ctx.vars[name] = elements
    ctx.vars[name + "_keys"] = [key["private_key"].hex() for key in keys]
    ctx.vars[name + "_pkh"] = [derive(index)[0] for index in range(count)]
    return {"count": count, "max": max_rotations}


@action("rotation.assert")
def rotation_assert(ctx, step):
    step = ctx.resolve(step)
    rotations = step["rotations"]
    max_rotations = int(step.get("max", getattr(CHAIN, "MAX_ROTATIONS_PER_TXN", 4)))
    dual = _require_feature("multi_rotation")
    dual.validate_rotations(rotations, max_rotations=max_rotations, reveals_keys=True)
    serialized = dual.rotations_to_string(rotations)
    if step.get("contains") and step["contains"] not in serialized:
        raise AssertionError(f"{step['contains']!r} missing from rotation preimage")
    return {"elements": len(rotations), "preimage_length": len(serialized)}


@action("txn.hash")
async def txn_hash(ctx, step):
    _ensure_config()
    step = ctx.resolve(step)
    identity = ctx.identity(step["identity"])
    version = int(step.get("version", getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 8)))
    rotations = [
        element.to_dict() if hasattr(element, "to_dict") else element
        for element in (step.get("rotations") or [])
    ]
    relationship = ""
    relationship_hash = ""
    if step.get("token_op"):
        relationship = _token_operation_class().from_dict(step["token_op"])
        relationship_hash = hashlib.sha256(
            relationship.to_string().encode("utf-8")
        ).hexdigest()
    if version == getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 8):
        previous_key_hash = step.get("prev_public_key_hash", "1IntegrationPrev")
        for index, rotation in enumerate(rotations):
            if index == 0:
                rotation["prev_public_key_hash"] = previous_key_hash
            elif not rotation.get("prev_public_key_hash"):
                rotation["prev_public_key_hash"] = rotations[index - 1][
                    "public_key_hash"
                ]
            previous_key_hash = rotation["public_key_hash"]
    first = rotations[0] if rotations else None
    if version == getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 8) and rotations:
        if not rotations[0].get("public_key"):
            rotations[0]["public_key"] = identity["public_key"]
    signer_public_key = (
        rotations[0].get("public_key")
        if version == getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 8)
        and rotations
        else identity["public_key"]
    )
    parameters = inspect.signature(Transaction.__init__).parameters
    txn_kwargs = {
        "txn_time": int(step.get("time", 0)),
        "transaction_signature": "",
        "relationship": relationship,
        "relationship_hash": relationship_hash,
        "public_key": signer_public_key,
        "fee": step.get("fee", 0),
        "version": version,
        "prerotated_key_hash": first["prerotated_key_hash"] if first else "",
        "twice_prerotated_key_hash": (
            first["twice_prerotated_key_hash"] if first else ""
        ),
        "public_key_hash": first["public_key_hash"] if first else "",
        "prev_public_key_hash": step.get("prev_public_key_hash", "1IntegrationPrev"),
        "inputs": [],
        "outputs": [],
    }
    if "rotations" in parameters:
        txn_kwargs["rotations"] = (
            rotations
            if version == getattr(CHAIN, "MULTI_ROTATION_TXN_VERSION", 8)
            else None
        )
    txn = Transaction(**txn_kwargs)
    value = await txn.generate_hash()
    name = step.get("save_as", "hash")
    ctx.vars[name] = value
    ctx.vars[name + "_txn"] = txn
    ctx.vars[name + "_rotations"] = list(txn.rotations)
    return {"hash": value, "version": version}


@action("txn.sign_rotations")
def txn_sign_rotations(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    keys = ctx.deref(step["keys"])
    hash_value = ctx.deref(step["hash"])
    if len(txn.rotations) > len(keys):
        raise ScenarioError("not enough rotation keys to sign elements")
    signed = 0
    for index, element in enumerate(txn.rotations):
        if index == 0:
            continue
        key = PrivateKey(bytes.fromhex(keys[index]))
        signature = key.sign(hash_value.encode("utf-8"))
        element.signature = base64.b64encode(signature).decode("utf-8")
        signed += 1
    return {"signed": signed}


@action("txn.verify_rotations")
async def txn_verify_rotations(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    height = int(step.get("height", ctx.height))
    fork_active = step.get("fork_active")
    verify_hash = await txn.generate_hash()
    await txn._verify_multi_rotation(
        verify_hash, SimpleNamespace(index=height), fork_active
    )
    return {"verified": True, "height": height}


@action("pq.keygen")
def pq_keygen(ctx, step):
    if not mldsa_available():
        raise ScenarioSkipped("ML-DSA-65 is not available in this environment")
    name = step.get("id") or step.get("name")
    if not name:
        raise ScenarioError("pq.keygen requires id")
    pqcrypto = _require_feature("pq")
    private_key, public_key = pqcrypto.pq_keypair_from_material(
        str(step.get("seed", name)), str(step.get("second_factor", ""))
    )
    from yadacoin.core.pqaddress import encode_pq_address

    ctx.pq[name] = {
        "private_key": private_key,
        "public": public_key,
        "public_hex": public_key.hex(),
        "address": encode_pq_address(public_key),
    }
    return {
        "public_hex_length": len(public_key.hex()),
        "address": ctx.pq[name]["address"],
    }


@action("pq.sign")
def pq_sign(ctx, step):
    step = ctx.resolve(step)
    identity = ctx.identity(step["identity"])
    pq = ctx.pq[step["pq"]]
    pqcrypto = _require_feature("pq")
    message = str(step["message"]).encode("utf-8")
    signature = pqcrypto.hybrid_sign(
        message, identity["private_key"], pq["private_key"], pq["public"]
    )
    name = step.get("save_as", "signature")
    ctx.vars[name] = signature
    return {"signature_length": len(signature)}


@action("pq.verify")
def pq_verify(ctx, step):
    step = ctx.resolve(step)
    identity = ctx.identity(step["identity"])
    signature = ctx.deref(step["signature"])
    pqcrypto = _require_feature("pq")
    message = str(step["message"]).encode("utf-8")
    if step.get("tampered"):
        message = message + b"|tampered"
    expected_key = step.get("expected_key", "committed")
    if expected_key == "committed":
        expected = ctx.pq[step["pq"]]["public"]
    elif expected_key == "other":
        expected = ctx.pq[step["other_pq"]]["public"]
    elif expected_key == "none":
        expected = None
    else:
        raise ScenarioError(f"unknown expected_key: {expected_key!r}")
    actual = pqcrypto.verify_hybrid(
        signature,
        message,
        bytes.fromhex(identity["public_key"]),
        expected_pq_public=expected,
    )
    expected_result = bool(step.get("expected", True))
    if actual != expected_result:
        raise AssertionError(
            f"pq verification expected {expected_result}, got {actual}"
        )
    return {"verified": actual}


@action("pq.parent")
def pq_parent(ctx, step):
    _ensure_config()
    step = ctx.resolve(step)
    from yadacoin.core.transaction import Output

    txn = Transaction(
        txn_time=int(step.get("time", 0)),
        public_key=step["public_key"],
        outputs=[Output(step["to"], step.get("value", 0))],
        version=int(step.get("version", 7)),
    )
    txn.transaction_signature = step.get("id") or ctx.next_txn_id("pq-parent")
    name = step.get("save_as", "parent")
    ctx.vars[name] = {"id": txn.transaction_signature, "txn": txn}
    return {"id": txn.transaction_signature}


@action("pq.build_txn")
async def pq_build_txn(ctx, step):
    if not mldsa_available():
        raise ScenarioSkipped("ML-DSA-65 is not available in this environment")
    _ensure_config()
    step = ctx.resolve(step)
    try:
        from yadacoin.core.pqv8 import build_pq_v8_transaction
    except Exception:
        raise ScenarioSkipped("PQ v8 builder is not present on this branch")

    signer = ctx.pq[step["pq"]]
    inputs = []
    for item in step.get("inputs") or []:
        item = dict(item)
        item.pop("pq", None)
        item.pop("private_key", None)
        inputs.append(item)
    txn = await build_pq_v8_transaction(
        inputs=inputs,
        outputs=step.get("outputs") or [],
        private_key=signer["private_key"],
        public_key=signer["public"],
        fee=step.get("fee", 0),
        txn_time=int(step.get("time", 0)),
        prev_public_key_hash=step.get("prev_public_key_hash", ""),
    )
    name = step.get("save_as", "pq_txn")
    ctx.vars[name] = txn
    return {"hash": txn.hash, "inputs": len(txn.inputs)}


@action("pq.build_rotation_txn")
async def pq_build_rotation_txn(ctx, step):
    if not mldsa_available():
        raise ScenarioSkipped("ML-DSA-65 is not available in this environment")
    _ensure_config()
    step = ctx.resolve(step)
    try:
        from yadacoin.core.pqkeychain import pq_kel_key
        from yadacoin.core.pqv8 import build_pq_multi_rotation_txn
    except Exception:
        raise ScenarioSkipped("PQ rotation builder is not present on this branch")

    seed = str(step["seed"])
    second_factor = str(step.get("second_factor", ""))
    start_index = int(step.get("start_index", 0))
    tip_address = pq_kel_key(seed, second_factor, start_index)[2]
    tip = SimpleNamespace(
        public_key_hash=tip_address,
        counter=step.get("counter"),
        inception_public_key_hash=step.get("inception") or tip_address,
    )
    txn = await build_pq_multi_rotation_txn(
        tip=tip,
        seed_material=seed,
        second_factor=second_factor,
        outputs=step.get("outputs") or [],
        rotations=int(step.get("rotations", 2)),
        fee=step.get("fee", 0),
        masternode_fee=step.get("masternode_fee", 0),
        txn_time=int(step.get("time", 0)),
        start_index=start_index,
    )
    name = step.get("save_as", "pq_rotation_txn")
    ctx.vars[name] = txn
    return {"hash": txn.hash, "rotations": len(txn.rotations)}


@action("pq.verify_rotation_txn")
def pq_verify_rotation_txn(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    txn.validate_rotations_structure()
    if not txn.verify_rotation_signatures():
        raise AssertionError("rotation signatures did not verify")
    if not txn.verify_pq_transaction_signature(txn.hash):
        raise AssertionError("PQ transaction signature did not verify")
    return {"rotations": len(txn.rotations)}


@action("pq.tamper_rotation")
def pq_tamper_rotation(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    index = int(step.get("index", 1))
    mode = step["mode"]
    if mode == "signature":
        txn.rotations[index].signature = "AAAA"
    elif mode == "public_key":
        txn.rotations[index].public_key = ctx.pq[step["pq"]]["public_hex"]
    elif mode == "remove_signature":
        txn.rotations[index].signature = ""
    else:
        raise ScenarioError(f"unknown tamper mode: {mode!r}")
    return {"mode": mode, "index": index}


@action("pq.build_coinbase")
async def pq_build_coinbase(ctx, step):
    if not mldsa_available():
        raise ScenarioSkipped("ML-DSA-65 is not available in this environment")
    _ensure_config()
    step = ctx.resolve(step)
    try:
        from yadacoin.core.pqv8 import build_pq_v8_coinbase
    except Exception:
        raise ScenarioSkipped("PQ v8 coinbase builder is not present on this branch")

    signer = ctx.pq[step["pq"]]
    txn = await build_pq_v8_coinbase(
        outputs=step.get("outputs") or [],
        private_key=signer["private_key"],
        public_key=signer["public"],
        txn_time=int(step.get("time", 0)),
        fee=step.get("fee", 0),
    )
    name = step.get("save_as", "pq_coinbase")
    ctx.vars[name] = txn
    return {"hash": txn.hash, "outputs": len(txn.outputs)}


@action("pq.attach_parent")
def pq_attach_parent(ctx, step):
    step = ctx.resolve(step)
    child = ctx.deref(step["txn"])
    parent = ctx.deref(step["parent"])
    if isinstance(parent, dict):
        parent = parent["txn"]
    index = int(step.get("index", 0))
    child.inputs[index].input_txn = parent
    return {"input": child.inputs[index].id}


@action("pq.tamper_txn")
def pq_tamper_txn(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    mode = step["mode"]
    index = int(step.get("index", 0))
    if mode == "txn_signature":
        txn.transaction_signature = "AAAA"
    elif mode == "hash":
        txn.hash = "00" * 32
    elif mode == "input_id":
        txn.inputs[index].id = "00" * 32
    else:
        raise ScenarioError(f"unknown tamper mode: {mode!r}")
    return {"mode": mode}


@action("pq.verify_txn")
async def pq_verify_txn(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    try:
        from yadacoin.core.pqv8 import verify_pq_v8_transaction
    except Exception:
        raise ScenarioSkipped("PQ v8 verifier is not present on this branch")
    raw_addresses = step.get("input_addresses") or {}
    addresses = {ctx.deref(key): value for key, value in raw_addresses.items()}
    await verify_pq_v8_transaction(txn, addresses)
    return {"verified": True}


@action("pq.verify_consensus")
async def pq_verify_consensus(ctx, step):
    step = ctx.resolve(step)
    txn = ctx.deref(step["txn"])
    height = int(step.get("height", ctx.height))
    block = SimpleNamespace(index=height, public_key="")
    await txn.verify(block=block)
    return {"verified": True, "height": height}


@action("pq.available")
def pq_available(ctx, step):
    expected = bool(step.get("expected", True))
    actual = mldsa_available()
    if actual != expected:
        raise AssertionError(f"ML-DSA availability expected {expected}, got {actual}")
    return {"available": actual}


def _fork_value(name):
    value = getattr(CHAIN, name, None)
    if value is None:
        raise ScenarioSkipped(f"{name} is not present on this branch")
    return int(value)


@action("fork.assert_order")
def fork_assert_order(ctx, step):
    values = {name: _fork_value(name) for name in FORK_KEYS}
    ordered = (
        values["KEL_MULTI_ROTATION_FORK"]
        <= values["KEL_ROTATION_PAIR_REMOVAL_FORK"]
        and values["KEL_MULTI_ROTATION_FORK"]
        <= values["TOKEN_OPERATIONS_FORK"]
        <= values["PQ_COMMITMENT_FORK"]
        <= values["PQ_SIGNATURE_FORK"]
    )
    expected = bool(step.get("expected", True))
    if ordered != expected:
        raise AssertionError(
            f"fork order expected valid={expected}, got valid={ordered}: {values}"
        )
    return values


@action("fork.gate")
def fork_gate(ctx, step):
    height = int(step["height"])
    kind = step["kind"]
    if kind == "v8":
        method = getattr(CHAIN, "multi_rotation_fork_active", None)
        if method is None:
            raise ScenarioSkipped("v8 fork gate is not present on this branch")
        actual = method(height)
    elif kind == "pair_removal":
        method = getattr(CHAIN, "rotation_pair_removal_active", None)
        if method is None:
            raise ScenarioSkipped("pair removal gate is not present on this branch")
        actual = method(height)
    elif kind == "tokens":
        actual = height >= _fork_value("TOKEN_OPERATIONS_FORK")
    elif kind == "pq_commitment":
        actual = height >= _fork_value("PQ_COMMITMENT_FORK")
    elif kind == "pq_signature":
        actual = height >= _fork_value("PQ_SIGNATURE_FORK")
    elif kind == "ml_kem":
        actual = bool(getattr(CHAIN, "ml_kem_fork_active", lambda h: False)(height))
    elif kind == "credential_announcement":
        actual = height >= _fork_value("CREDENTIAL_ANNOUNCEMENT_FORK")
    elif kind == "credential_claims":
        actual = height >= _fork_value("CREDENTIAL_CLAIMS_FORK")
    elif kind == "secret_announcement":
        actual = height >= _fork_value("SECRET_ANNOUNCEMENT_FORK")
    elif kind == "device_branch":
        actual = height >= _fork_value("KEL_BRANCH_DEVICE_FORK")
    else:
        raise ScenarioError(f"unknown fork gate: {kind!r}")
    expected = bool(step["expected"])
    if actual != expected:
        raise AssertionError(
            f"{kind} gate at height {height} expected {expected}, got {actual}"
        )
    return {"kind": kind, "height": height, "active": actual}


@action("assert.equal")
def assert_equal(ctx, step):
    step = ctx.resolve(step)
    if step["actual"] != step["expected"]:
        raise AssertionError(
            f"values differ: {step['actual']!r} != {step['expected']!r}"
        )
    return {"equal": True}


@action("assert.not_equal")
def assert_not_equal(ctx, step):
    step = ctx.resolve(step)
    if step["left"] == step["right"]:
        raise AssertionError(f"values unexpectedly equal: {step['left']!r}")
    return {"different": True}


@action("assert.var")
def assert_var(ctx, step):
    step = ctx.resolve(step)
    actual = step["actual"]
    if "equals" in step and actual != step["equals"]:
        raise AssertionError(f"{actual!r} != {step['equals']!r}")
    if "contains" in step and step["contains"] not in actual:
        raise AssertionError(f"{step['contains']!r} not in {actual!r}")
    if "not_contains" in step and step["not_contains"] in actual:
        raise AssertionError(f"{step['not_contains']!r} unexpectedly in {actual!r}")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Secret announcement, keymanager, secretvault and identity-tree actions
# ---------------------------------------------------------------------------

_SECRET_HASH = "5f8d4c2b1a9e7f60d3c8b5a2e9f7c4d1b8a5e2f9c6d3a0b7e4f1c8d5a2b9e6f3"


@action("secret.build")
def secret_build(ctx, step):
    module = _require_feature("secret_announcement")
    step = ctx.resolve(step)
    fields = {
        "secret_id": step.get("secret_id", "sec_lab_secret"),
        "version": int(step.get("version", 1)),
        "content_hash": step.get("content_hash", _SECRET_HASH),
        "owner": step.get("owner", "alice"),
        "key_version": int(step.get("key_version", 0)),
        "acl_root": step.get("acl_root", ""),
        "supersedes": step.get("supersedes", ""),
        "tombstone": bool(step.get("tombstone", False)),
    }
    ann = module.SecretAnnouncement(**fields)
    anchor = ann.to_dict()
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = anchor
    return {
        "anchor": anchor,
        "preimage": ann.to_string(),
        "preimage_sha256": hashlib.sha256(ann.to_string().encode("utf-8")).hexdigest(),
    }


@action("secret.roundtrip")
def secret_roundtrip(ctx, step):
    module = _require_feature("secret_announcement")
    step = ctx.resolve(step)
    anchor = step.get("anchor")
    if not isinstance(anchor, dict):
        raise ScenarioError("secret.roundtrip requires anchor")
    ann = module.SecretAnnouncement.from_dict(anchor)
    txn = Transaction(
        public_key="02" + "11" * 32,
        relationship=ann,
        relationship_hash=hashlib.sha256(ann.to_string().encode("utf-8")).hexdigest(),
    )
    if not isinstance(txn.relationship, module.SecretAnnouncement):
        raise AssertionError("Transaction did not parse the secret relationship")
    restored = Transaction.from_dict(txn.to_dict())
    if not isinstance(restored.relationship, module.SecretAnnouncement):
        raise AssertionError("Transaction.from_dict did not restore SecretAnnouncement")
    if restored.relationship.to_string() != ann.to_string():
        raise AssertionError("secret relationship did not round-trip")
    return {"roundtrip": True, "preimage": ann.to_string()}


class _LabSiaStore:
    """In-memory Sia backend used by vault actions (one object per record)."""

    def __init__(self):
        self.objects = {}
        self._counter = 0

    async def upload_json(self, obj, filename="", metadata=None):
        self._counter += 1
        oid = "lab-obj-%d" % self._counter
        encoded = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()
        meta = dict(metadata or {})
        meta.setdefault("filename", filename)
        self.objects[oid] = {
            "obj": json.loads(encoded),
            "metadata": meta,
            "size": len(encoded),
        }
        return {"object_id": oid, "size": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}

    async def download_json(self, object_id):
        return self.objects[object_id]["obj"]

    async def delete_object(self, object_id):
        self.objects.pop(object_id, None)
        return True

    async def list_objects(self):
        return [
            {
                "object_id": oid,
                "metadata": dict(entry["metadata"]),
                "size": entry["size"],
            }
            for oid, entry in self.objects.items()
        ]


def _vault_store(ctx):
    store = ctx.vars.get("_vault_sia")
    if store is None:
        store = _LabSiaStore()
        ctx.vars["_vault_sia"] = store
    return store


class _LabVaultChain:
    """In-memory chain/mempool anchor ledger for vault integration actions."""

    def __init__(self):
        self.entries = []

    async def publish(self, anchor):
        txid = "lab-anchor-tx-%d" % (len(self.entries) + 1)
        self.entries.append(
            {
                "anchor": anchor.to_dict(),
                "anchor_txid": txid,
                "mempool": True,
                "height": None,
            }
        )
        return txid

    async def read(self, secret_id, version=None):
        from plugins.secretvault.service import _select_chain_anchor

        candidates = []
        for entry in self.entries:
            anchor = entry["anchor"]
            if anchor.get("secret_id") != secret_id:
                continue
            if version is not None and int(anchor.get("version") or 0) != int(version):
                continue
            candidates.append(dict(entry))
        return _select_chain_anchor(candidates, version=version)


def _vault_chain(ctx):
    chain = ctx.vars.get("_vault_chain")
    if chain is None:
        chain = _LabVaultChain()
        ctx.vars["_vault_chain"] = chain
    return chain


def _vault_publisher(ctx):
    return _vault_chain(ctx).publish


def _vault_config(ctx):
    chain = _vault_chain(ctx)
    return SimpleNamespace(
        seed="yadacoin-integration-vault-seed",
        username="alice",
        address="1VaultLabAddress",
        public_key="",
        pq_public_key="",
        kel_manager=SimpleNamespace(
            _pq_seed=hashlib.sha256(b"yadacoin-integration-vault-sf").digest(),
            _second_factor="lab-sf",
        ),
        _secretvault_sia=_vault_store(ctx),
        _secretvault_publish_anchor=chain.publish,
        _secretvault_chain_anchor_reader=chain.read,
    )


@action("vault.put")
async def vault_put(ctx, step):
    module = _require_feature("secretvault")
    step = ctx.resolve(step)
    if step.get("plaintext_b64"):
        plaintext_b64 = step["plaintext_b64"]
    else:
        text = str(step.get("plaintext", "lab-secret"))
        plaintext_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    result = await module.put_secret(
        _vault_config(ctx),
        plaintext_b64=plaintext_b64,
        secret_id=step.get("secret_id"),
    )
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


@action("vault.get")
async def vault_get(ctx, step):
    module = _require_feature("secretvault")
    step = ctx.resolve(step)
    result = await module.get_secret(
        _vault_config(ctx), step["secret_id"], version=step.get("version")
    )
    output = {
        "secret_id": result["secret_id"],
        "version": result["version"],
        "plaintext": base64.b64decode(result["plaintext"]).decode("utf-8"),
        "content_hash": result["content_hash"],
        "anchor": result["anchor"],
        "anchor_txid": result.get("anchor_txid") or "",
    }
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = output
    return output


@action("vault.versions")
async def vault_versions(ctx, step):
    module = _require_feature("secretvault")
    step = ctx.resolve(step)
    result = await module.list_secret_versions(_vault_config(ctx), step["secret_id"])
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


@action("vault.delete")
async def vault_delete(ctx, step):
    module = _require_feature("secretvault")
    step = ctx.resolve(step)
    result = await module.delete_secret(_vault_config(ctx), step["secret_id"])
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


@action("vault.resolve")
async def vault_resolve(ctx, step):
    _require_feature("secretvault")
    resolver = importlib.import_module("plugins.secretvault.resolver")
    step = ctx.resolve(step)
    result = await resolver.resolve_values(_vault_config(ctx), dict(step["values"]))
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


def _pq_keypair_from_step(step):
    pqcrypto = _require_feature("pq")
    return pqcrypto.pq_keypair_from_material(
        str(step.get("seed", "kms-lab-seed")),
        str(step.get("second_factor", "kms-lab-pin")),
    )


def _keymanager_setup(ctx, step):
    service = _require_feature("keymanager")
    private_key, public_key = _pq_keypair_from_step(step)
    config = SimpleNamespace(
        seed=str(step.get("seed", "kms-lab-seed")),
        username="alice",
        address="1KmsLabAddress",
        public_key="",
        pq_public_key=public_key.hex(),
        keymanager_context_allowlist=[],
        kel_manager=SimpleNamespace(
            _pq_seed=_require_feature("pq").pq_seed_from_material(
                str(step.get("seed", "kms-lab-seed")),
                str(step.get("second_factor", "kms-lab-pin")),
            ),
            node_pq_keypair=lambda: (private_key, public_key),
        ),
    )
    active_version = AsyncMock(
        return_value={
            "key_version": int(step.get("key_version", 1)),
            "public_key": public_key.hex(),
            "address": "1KmsLabAddress",
            "mempool": False,
        }
    )
    return service, config, public_key, active_version


@action("keymanager.sign_verify")
async def keymanager_sign_verify(ctx, step):
    step = ctx.resolve(step)
    service, config, _public_key, active_version = _keymanager_setup(ctx, step)
    digest = step.get("digest") or hashlib.sha256(
        str(step.get("message", "lab-message")).encode("utf-8")
    ).hexdigest()
    context = str(step.get("context", "lab"))
    config.keymanager_context_allowlist = [context, context + "-other"]
    with patch.object(service, "_active_version", new=active_version):
        signed = await service.sign(
            config, digest_hex=digest, context=context
        )
        verified = await service.verify(
            config,
            digest_hex=digest,
            signature_b64=signed["signature"],
            public_key_hex=signed["public_key"],
            algorithm=signed["algorithm"],
            context=context,
        )
        wrong_context = await service.verify(
            config,
            digest_hex=digest,
            signature_b64=signed["signature"],
            public_key_hex=signed["public_key"],
            algorithm=signed["algorithm"],
            context=context + "-other",
        )
    if not verified["valid"]:
        raise AssertionError("keymanager signature did not verify")
    if wrong_context["valid"]:
        raise AssertionError("keymanager signature verified under a wrong context")
    if not str(signed["signature"]):
        raise AssertionError("keymanager returned an empty signature")
    result = {
        "valid": True,
        "wrong_context_rejected": True,
        "algorithm": signed["algorithm"],
        "key_version": signed["key_version"],
    }
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


@action("keymanager.data_key")
async def keymanager_data_key(ctx, step):
    step = ctx.resolve(step)
    service, config, _public_key, active_version = _keymanager_setup(ctx, step)
    context = str(step.get("context", "lab-context"))
    config.keymanager_context_allowlist = [context, context + "-other"]
    with patch.object(service, "_active_version", new=active_version):
        generated = await service.generate_data_key(config, context=context)
        opened = await service.decrypt_data_key(
            config, ciphertext_blob_b64=generated["ciphertext_blob"], context=context
        )
        wrong_rejected = False
        try:
            await service.decrypt_data_key(
                config,
                ciphertext_blob_b64=generated["ciphertext_blob"],
                context=context + "-other",
            )
        except Exception:
            wrong_rejected = True
    if opened["plaintext"] != generated["plaintext"]:
        raise AssertionError("data key round-trip mismatch")
    if not wrong_rejected:
        raise AssertionError("data key unwrapped under a wrong context")
    result = {
        "roundtrip": True,
        "wrong_context_rejected": True,
        "key_version": generated["key_version"],
        "key_spec": generated["key_spec"],
    }
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = result
    return result


class _LabCollection:
    """Minimal Mongo-like collection for the identity-tree actions."""

    def __init__(self, docs):
        self.docs = docs

    @staticmethod
    def _match(doc, query):
        for key, val in query.items():
            if isinstance(val, dict):
                if "$in" in val:
                    if doc.get(key) not in val["$in"]:
                        return False
                elif "$ne" in val:
                    if doc.get(key) == val["$ne"]:
                        return False
                elif "$exists" in val:
                    if val["$exists"] and key not in doc:
                        return False
                else:
                    if doc.get(key) != val:
                        return False
            elif doc.get(key) != val:
                return False
        return True

    def find(self, query, projection=None):
        rows = [d for d in self.docs if self._match(d, query)]
        return _LabCursor(rows)

    async def find_one(self, query):
        rows = [d for d in self.docs if self._match(d, query)]
        return rows[0] if rows else None


class _LabCursor:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self, length=None):
        return list(self._rows)


def _tree_docs(ctx):
    return ctx.vars.setdefault("_tree_docs", [])


def _patch_tree_config(ctx):
    fake = SimpleNamespace(
        mongo=SimpleNamespace(
            async_db=SimpleNamespace(key_event_log=_LabCollection(_tree_docs(ctx)))
        )
    )
    return patch("yadacoin.core.keyeventlog.Config", return_value=fake)


@action("tree.add_branch")
def tree_add_branch(ctx, step):
    step = ctx.resolve(step)
    docs = _tree_docs(ctx)
    branch = step["branch"]
    doc = {
        "branch_inception_public_key_hash": branch,
        "inception_public_key_hash": step.get("inception_parent", step.get("inception", "1TreeInc")),
        "counter": int(step.get("counter", 0)),
        "public_key_hash": step["public_key_hash"],
        "prerotated_key_hash": step["prerotated_key_hash"],
        "id": step.get("id") or f"{branch}-{int(step.get('counter', 0))}",
    }
    if step.get("branch_commit"):
        doc["branch_commit"] = step["branch_commit"]
    if step.get("branch_commit_next"):
        doc["branch_commit_next"] = step["branch_commit_next"]
    if step.get("superseded"):
        doc["superseded"] = True
    docs.append(doc)
    return {"docs": len(docs)}


@action("tree.tip")
async def tree_tip(ctx, step):
    step = ctx.resolve(step)
    from yadacoin.core.keyeventlog import KeyEventLog

    with _patch_tree_config(ctx):
        is_tip = await KeyEventLog.is_identity_tree_tip(step["address"], step["inception"])
    expected = step.get("expected")
    if expected is not None and bool(is_tip) != bool(expected):
        raise AssertionError(f"tree tip expected {expected}, got {is_tip}")
    return {"is_tip": bool(is_tip)}


@action("tree.addresses")
async def tree_addresses(ctx, step):
    step = ctx.resolve(step)
    from yadacoin.core.keyeventlog import KeyEventLog

    with _patch_tree_config(ctx):
        docs = await KeyEventLog.get_branch_tree_docs(step["inception"])
    addresses = sorted(KeyEventLog.branch_tree_addresses_from_docs(docs))
    if step.get("save_as"):
        ctx.vars[step["save_as"]] = addresses
    for addr in step.get("expect_contains") or []:
        if addr not in addresses:
            raise AssertionError(f"tree address missing: {addr}")
    for addr in step.get("expect_not_contains") or []:
        if addr in addresses:
            raise AssertionError(f"tree address unexpectedly present: {addr}")
    return {"addresses": addresses}


@action("tree.spend_auth")
async def tree_spend_auth(ctx, step):
    step = ctx.resolve(step)
    _ensure_config()
    spender = Transaction(
        public_key="02" + "33" * 32,
        prerotated_key_hash=step.get("prerotated_key_hash", "1TreeNext"),
        twice_prerotated_key_hash="1TreeTwice",
        public_key_hash=step.get("public_key_hash", "1TreeTip"),
        prev_public_key_hash=step.get("prev_public_key_hash", "1TreePrev"),
        inception_public_key_hash=step["inception"],
        transaction_signature="sig-tree",
    )
    block = SimpleNamespace(index=int(step.get("height", ctx.height)))
    with (
        patch(
            "yadacoin.core.keyeventlog.KeyEventLog._latest_from_inception_tag",
            new=AsyncMock(return_value=None),
        ),
        _patch_tree_config(ctx),
    ):
        authorized = await spender.get_kel_cross_key_auth(
            step["address"], block=block, mempool=False, batch_txns=[]
        )
    expected = step.get("expected")
    if expected is not None and bool(authorized) != bool(expected):
        raise AssertionError(f"tree spend auth expected {expected}, got {authorized}")
    return {"authorized": bool(authorized)}




@action("deviceprovision.roundtrip")
async def deviceprovision_roundtrip(ctx, step):
    service_mod = _require_feature("deviceprovision")
    protocol_mod = importlib.import_module("plugins.deviceprovision.protocol")
    device_mod = importlib.import_module("plugins.deviceprovision.device")
    step = ctx.resolve(step)
    import shutil
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="lab-deviceprov-")
    try:
        config = SimpleNamespace(deviceprovision_state_dir=tmpdir)
        broadcasted = []

        def _hook(txns):
            broadcasted.extend(txns)
            return ["lab-device-branch-tx"]

        config._deviceprovision_broadcast = _hook
        created = service_mod.create_request(
            config,
            label=str(step.get("label", "lab-device")),
            requested_backend="software",
        )
        rotation = service_mod.build_rotation_for_tests(created["request"])
        result = await service_mod.complete_provisioning(
            config, rotation, broadcast=True
        )
        bad_created = service_mod.create_request(
            config, label="lab-device-bad", requested_backend="software"
        )
        mismatched = dict(bad_created["request"])
        mismatched["prerotated_key_hash"] = "1MismatchAddress"
        bad_rotation = service_mod.build_rotation_for_tests(mismatched)
        mismatch_rejected = False
        try:
            await service_mod.complete_provisioning(config, bad_rotation)
        except (protocol_mod.ProvisioningError, service_mod.ProvisioningStateError):
            mismatch_rejected = True
        keys = service_mod.derive_device_keys(config, created["request_id"])
        keys_match = (
            keys["prerotated_key_hash"] == created["request"]["prerotated_key_hash"]
            and keys["twice_prerotated_key_hash"]
            == created["request"]["twice_prerotated_key_hash"]
        )
        outcome = {
            "request_id": created["request_id"],
            "backend": created["backend"],
            "status": result["status"],
            "txids": result["txids"],
            "branch_transaction_id": result["branch_transaction_id"],
            "mismatch_rejected": mismatch_rejected,
            "keys_match": keys_match,
            "broadcast_count": len(broadcasted),
        }
        if step.get("save_as"):
            ctx.vars[step["save_as"]] = outcome
        return outcome
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def load_scenario(path):
    path = Path(path)
    with path.open(encoding="utf-8") as handle:
        spec = json.load(handle)
    spec.setdefault("source", str(path))
    return spec


def validate_scenario(spec):
    if not isinstance(spec, dict):
        raise ScenarioError("scenario must be a JSON object")
    scenario_id = spec.get("id")
    if not isinstance(scenario_id, str) or not SCENARIO_ID_RE.match(scenario_id):
        raise ScenarioError(f"invalid scenario id: {scenario_id!r}")
    if not spec.get("title"):
        raise ScenarioError(f"{scenario_id}: title is required")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ScenarioError(f"{scenario_id}: steps must be a non-empty list")
    if not isinstance(spec.get("config", {}), dict):
        raise ScenarioError(f"{scenario_id}: config must be an object")
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or "action" not in step:
            raise ScenarioError(f"{scenario_id}: step {index} has no action")
        if step["action"] not in ACTIONS:
            raise ScenarioError(
                f"{scenario_id}: step {index} unknown action {step['action']!r}"
            )
    return spec


def discover_scenarios(directory=None):
    directory = Path(directory or SCENARIO_DIR)
    scenarios = []
    seen = set()
    for path in sorted(directory.glob("*.json")):
        spec = load_scenario(path)
        validate_scenario(spec)
        if spec["id"] in seen:
            raise ScenarioError(f"duplicate scenario id: {spec['id']}")
        seen.add(spec["id"])
        scenarios.append(spec)
    return scenarios


def find_scenario(scenario_id, directory=None):
    for spec in discover_scenarios(directory):
        if spec["id"] == scenario_id:
            return spec
    raise ScenarioError(f"unknown scenario: {scenario_id}")


def _step_status(step, exception, expect_error):
    if exception is None:
        if expect_error:
            return "failed", f"expected error containing {expect_error!r}"
        return "passed", ""
    if expect_error and expect_error in str(exception):
        return "expected_error", str(exception)
    return "failed", f"{type(exception).__name__}: {exception}"


async def run_scenario(spec, overrides=None, emit=None, include_pending=False):
    validate_scenario(spec)
    emit = emit or (lambda event: None)
    scenario_id = spec["id"]
    started = time.time()
    result = {
        "id": scenario_id,
        "title": spec.get("title", ""),
        "features": list(spec.get("features") or []),
        "status": "running",
        "started_at": started,
        "finished_at": None,
        "duration_ms": 0,
        "config": dict(spec.get("config") or {}),
        "steps": [],
        "error": None,
    }
    result["config"].update(overrides or {})

    if spec.get("blocked_by"):
        result["status"] = "skipped"
        result["error"] = f"blocked by {spec['blocked_by']}"
        result["finished_at"] = time.time()
        result["duration_ms"] = int((result["finished_at"] - started) * 1000)
        emit(
            {
                "type": "scenario_finished",
                "scenario": scenario_id,
                "status": result["status"],
                "reason": result["error"],
                "at": result["finished_at"],
            }
        )
        return result

    available, unavailable_reason = scenario_availability(spec)
    if not available:
        result["status"] = "skipped"
        result["error"] = unavailable_reason
        result["finished_at"] = time.time()
        result["duration_ms"] = int((result["finished_at"] - started) * 1000)
        emit(
            {
                "type": "scenario_finished",
                "scenario": scenario_id,
                "status": result["status"],
                "reason": result["error"],
                "at": result["finished_at"],
            }
        )
        return result

    if spec.get("requires_mldsa") and not mldsa_available():
        result["status"] = "skipped"
        result["error"] = "ML-DSA-65 is not available in this environment"
        result["finished_at"] = time.time()
        result["duration_ms"] = int((result["finished_at"] - started) * 1000)
        emit(
            {
                "type": "scenario_finished",
                "scenario": scenario_id,
                "status": result["status"],
                "reason": result["error"],
                "at": result["finished_at"],
            }
        )
        return result

    _ensure_config()
    ctx = ScenarioContext(spec, overrides=overrides, emit=emit)
    ctx.apply_fork_overrides()
    emit(
        {
            "type": "scenario_started",
            "scenario": scenario_id,
            "title": result["title"],
            "features": result["features"],
            "config": result["config"],
            "at": started,
        }
    )
    try:
        for index, raw_step in enumerate(spec["steps"]):
            action_name = raw_step["action"]
            label = raw_step.get("label") or action_name
            expect_error = raw_step.get("expect_error")
            step_started = time.time()
            emit(
                {
                    "type": "step_started",
                    "scenario": scenario_id,
                    "index": index,
                    "action": action_name,
                    "name": label,
                    "at": step_started,
                }
            )
            output = None
            try:
                step = ctx.resolve(raw_step)
                outcome = ACTIONS[action_name](ctx, step)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                output = _json_safe(outcome)
            except ScenarioSkipped:
                raise
            except Exception as exc:
                status, message = _step_status(raw_step, exc, expect_error)
                duration = int((time.time() - step_started) * 1000)
                step_result = {
                    "index": index,
                    "action": action_name,
                    "name": label,
                    "status": status,
                    "duration_ms": duration,
                    "message": message,
                }
                result["steps"].append(step_result)
                emit(
                    {
                        "type": "step_finished",
                        "scenario": scenario_id,
                        "index": index,
                        "action": action_name,
                        "name": label,
                        "status": status,
                        "duration_ms": duration,
                        "message": message,
                        "at": time.time(),
                    }
                )
                if status == "failed":
                    result["status"] = "failed"
                    result["error"] = f"step {index} ({action_name}): {message}"
                    result["traceback"] = traceback.format_exc()
                    break
            else:
                status, message = _step_status(raw_step, None, expect_error)
                duration = int((time.time() - step_started) * 1000)
                step_result = {
                    "index": index,
                    "action": action_name,
                    "name": label,
                    "status": status,
                    "duration_ms": duration,
                    "message": message,
                    "output": output,
                }
                result["steps"].append(step_result)
                emit(
                    {
                        "type": "step_finished",
                        "scenario": scenario_id,
                        "index": index,
                        "action": action_name,
                        "name": label,
                        "status": status,
                        "duration_ms": duration,
                        "message": message,
                        "output": output,
                        "at": time.time(),
                    }
                )
                if status == "failed":
                    result["status"] = "failed"
                    result["error"] = f"step {index} ({action_name}): {message}"
                    break
    except ScenarioSkipped as exc:
        result["status"] = "skipped"
        result["error"] = str(exc)
    finally:
        ctx.restore_fork_overrides()

    if result["status"] == "running":
        result["status"] = "passed"
    result["finished_at"] = time.time()
    result["duration_ms"] = int((result["finished_at"] - started) * 1000)
    emit(
        {
            "type": "scenario_finished",
            "scenario": scenario_id,
            "status": result["status"],
            "reason": result["error"],
            "duration_ms": result["duration_ms"],
            "at": result["finished_at"],
        }
    )
    return result


def run_scenario_sync(spec, overrides=None, emit=None, include_pending=False):
    return asyncio.run(
        run_scenario(
            spec, overrides=overrides, emit=emit, include_pending=include_pending
        )
    )


def scenario_metadata(spec):
    available, unavailable_reason = scenario_availability(spec)
    return {
        "id": spec["id"],
        "title": spec.get("title", ""),
        "description": spec.get("description", ""),
        "features": list(spec.get("features") or []),
        "tags": list(spec.get("tags") or []),
        "blocked_by": spec.get("blocked_by"),
        "requires_mldsa": bool(spec.get("requires_mldsa")),
        "available": available,
        "unavailable_reason": unavailable_reason,
        "pending": bool(spec.get("blocked_by")),
        "step_count": len(spec.get("steps") or []),
        "config": dict(spec.get("config") or {}),
        "source": spec.get("source", ""),
    }
