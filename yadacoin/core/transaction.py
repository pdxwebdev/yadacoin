"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import base64
import hashlib
import json
import math
import time
from enum import Enum
from logging import getLogger
from traceback import format_exc

from bitcoin.signmessage import BitcoinMessage, VerifyMessage
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import verify_signature
from ecdsa import SECP256k1, VerifyingKey
from ecdsa.util import sigdecode_der

from yadacoin.core.agentannouncement import AgentAnnouncement
from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.chain import CHAIN
from yadacoin.core.claimannouncement import ClaimAnnouncement
from yadacoin.core.collections import Collections
from yadacoin.core.config import Config
from yadacoin.core.contenttakedown import (
    MINIMUM_TAKEDOWN_FEE,
    ContentTakedownAnnouncement,
)
from yadacoin.core.credentialannouncement import CredentialAnnouncement
from yadacoin.core.credentialreceipt import CredentialReceipt
from yadacoin.core.dualrotation import (
    KELRotationElement,
    document_kel_field,
    mongo_field_clauses,
    mongo_transaction_match,
    rotations_to_string,
    validate_rotations,
)
from yadacoin.core.fileannouncement import FileAnnouncement
from yadacoin.core.secretannouncement import SecretAnnouncement
from yadacoin.core.identityannouncement import IdentityAnnouncement
from yadacoin.core.nodeannouncement import NodeAnnouncement
from yadacoin.core.recoveryannouncement import (
    RecoveryAnnouncement,
    RecoveryProof,
    RecoveryTransition,
)
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.rotationannouncement import RotationAnnouncement
from yadacoin.core.tokenoperation import TokenOperation


def _relationship_verify_height(block):
    """Height used for relationship-type fork gates.

    Prefer the verifying block; otherwise LatestBlock.
    """
    if block is not None and getattr(block, "index", None) is not None:
        try:
            return int(block.index)
        except (TypeError, ValueError):
            pass
    try:
        latest = Config().LatestBlock
        if latest is not None and getattr(latest, "block", None) is not None:
            return int(latest.block.index)
    except Exception:
        pass
    return 0


def equal(a, b, epsilon=5e-9):
    return abs(a - b) < epsilon


class TransactionAddressInvalidException(Exception):
    pass


class InvalidTransactionException(Exception):
    pass


UNITS_PER_COIN = 100_000_000


def amount_units(value, *, historical=False):
    """Use the same eight decimal places as the signed transaction preimage."""
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise InvalidTransactionException("Amount must be finite and non-negative")
    # Old block rewards were split using floats. Read each as signed, not
    # with more precision than its transaction hash committed to.
    text = f"{value:.8f}"
    if not historical and float(text) != value:
        raise InvalidTransactionException("Amount exceeds eight decimal places")
    return int(text.replace(".", ""))


class InvalidTransactionSignatureException(Exception):
    pass


def _verify_tree_value_conservation(txn, block, total_input, output_units, fee_units):
    if txn.coinbase:
        if block is None or txn.inputs or fee_units:
            raise InvalidTransactionException("Invalid coinbase funding or fee")
        return
    if total_input != output_units + fee_units:
        raise TotalValueMismatchException(
            "Input value must equal outputs and both fees in atomic units",
            total_input,
            output_units + fee_units,
        )


def _cache_identity_view(block, key, view):
    try:
        if not isinstance(getattr(block, "_identity_views", None), dict):
            block._identity_views = {}
        block._identity_views[key] = view
    except Exception:
        pass


class MissingInputTransactionException(Exception):
    pass


class NotEnoughMoneyException(Exception):
    pass


class MaxRelationshipSizeExceeded(Exception):
    pass


class TransactionInputOutputMismatchException(Exception):
    pass


class TotalValueMismatchException(Exception):
    pass


class InvalidRelationshipHashException(Exception):
    pass


class TooManyInputsException(Exception):
    pass


class TransactionConsts(Enum):
    RELATIONSHIP_MAX_SIZE = 20480


class Transaction(object):
    # Class-level default so instances built without __init__ (block proxies,
    # test doubles, Block._verify transaction views) keep working.  Never
    # mutated in place; __init__ always assigns a fresh list.
    rotations = ()

    def __init__(
        self,
        txn_time=0,
        rid="",
        transaction_signature="",
        relationship="",
        public_key="",
        dh_public_key="",
        fee=0.0,
        requester_rid="",
        requested_rid="",
        txn_hash="",
        inputs="",
        outputs="",
        coinbase=False,
        extra_blocks=None,
        seed_gateway_rid="",
        seed_rid="",
        version=None,
        miner_signature="",
        contract_generated=None,
        relationship_hash="",
        never_expire=False,
        private=False,
        masternode_fee=0.0,
        exact_match=False,
        prerotated_key_hash="",
        twice_prerotated_key_hash="",
        public_key_hash="",
        prev_public_key_hash="",
        spent_in_txn="",
        counter=None,
        inception_public_key_hash=None,
        branch_public_key_hash_path=None,
        rotations=None,
        confirming_prev_public_key_hash="",
        confirming_public_key_hash="",
        confirming_prerotated_key_hash="",
        confirming_twice_prerotated_key_hash="",
        confirming_public_key="",
        confirming_signature="",
    ):
        self.app_log = getLogger("tornado.application")
        self.config = Config()
        self.mongo = self.config.mongo
        if not txn_time:
            txn_time = 0
        self.time = txn_time if isinstance(txn_time, int) else int(txn_time)
        self.rid = rid if isinstance(rid, str) else ""
        self.transaction_signature = transaction_signature
        self.relationship = relationship
        self.relationship_hash = (
            relationship_hash if isinstance(relationship_hash, str) else ""
        )
        self.public_key = public_key
        self.dh_public_key = dh_public_key if dh_public_key else ""
        self.fee = float(fee)
        if self.fee < 0:
            raise InvalidTransactionException("fee cannot be negative")
        self.masternode_fee = float(masternode_fee)
        if self.masternode_fee < 0:
            raise InvalidTransactionException("masternode_fee cannot be negative")
        self.requester_rid = requester_rid if requester_rid else ""
        self.requested_rid = requested_rid if requested_rid else ""
        self.hash = txn_hash
        self.outputs = []
        self.extra_blocks = extra_blocks or []
        self.seed_gateway_rid = seed_gateway_rid
        self.seed_rid = seed_rid
        if counter is not None:
            self.counter = counter
        if inception_public_key_hash is not None:
            self.inception_public_key_hash = inception_public_key_hash
        if branch_public_key_hash_path is not None:
            self.branch_public_key_hash_path = branch_public_key_hash_path

        if version:
            self.version = version
        else:
            self.version = 1
            if self.time:
                self.version = 2

        if (
            isinstance(self.relationship, dict)
            and Collections.SMART_CONTRACT.value in self.relationship
        ):
            from yadacoin.contracts.base import Contract

            self.relationship = Contract.from_dict(
                self.relationship[Collections.SMART_CONTRACT.value]
            )
        elif (
            isinstance(self.relationship, dict)
            and NodeAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Convert node announcement dict to NodeAnnouncement instance
            self.relationship = NodeAnnouncement.from_dict(
                self.relationship[NodeAnnouncement.RELATIONSHIP_KEY]
            )
        elif (
            isinstance(self.relationship, dict)
            and IdentityAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Convert identity announcement dict to IdentityAnnouncement instance
            self.relationship = IdentityAnnouncement.from_dict(
                self.relationship[IdentityAnnouncement.RELATIONSHIP_KEY]
            )
        elif (
            isinstance(self.relationship, dict)
            and RotationAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Rotation-only (subsequent rotations for secp256r1 nodes — no identity)
            self.relationship = RotationAnnouncement.from_dict(
                self.relationship[RotationAnnouncement.RELATIONSHIP_KEY]
            )
        elif (
            isinstance(self.relationship, dict)
            and BranchAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Peer-branch root commitment on a main-KEL unconfirmed rotation.
            self.relationship = BranchAnnouncement.from_dict(
                self.relationship[BranchAnnouncement.RELATIONSHIP_KEY]
            )
        elif (
            isinstance(self.relationship, dict)
            and AgentAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Convert agent registration dict to AgentAnnouncement instance
            self.relationship = AgentAnnouncement.from_dict(
                self.relationship[AgentAnnouncement.RELATIONSHIP_KEY]
            )
        elif (
            isinstance(self.relationship, dict)
            and ContentTakedownAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Convert content takedown dict to ContentTakedownAnnouncement instance
            self.relationship = ContentTakedownAnnouncement.from_relationship(
                self.relationship
            )
        elif (
            isinstance(self.relationship, dict)
            and TokenOperation.RELATIONSHIP_KEY in self.relationship
        ):
            # Token operations must parse or raise; never silently drop them.
            self.relationship = TokenOperation.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, dict)
            and FileAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            self.relationship = FileAnnouncement.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, dict)
            and SecretAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            self.relationship = SecretAnnouncement.from_relationship(
                self.relationship
            )
        elif (
            isinstance(self.relationship, dict)
            and CredentialAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            self.relationship = CredentialAnnouncement.from_relationship(
                self.relationship
            )
        elif (
            isinstance(self.relationship, dict)
            and ClaimAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            self.relationship = ClaimAnnouncement.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, dict)
            and RevocationAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            self.relationship = RevocationAnnouncement.from_relationship(
                self.relationship
            )
        elif (
            isinstance(self.relationship, dict)
            and RecoveryAnnouncement.RELATIONSHIP_KEY in self.relationship
            and RecoveryProof.RELATIONSHIP_KEY in self.relationship
        ):
            # Combined recovers-inception proof + new recovery announcement.
            # The dict carries both keys — detect this BEFORE the individual
            # 'recovery' and 'recovers' branches so neither eats the combined
            # form prematurely.
            self.relationship = RecoveryTransition.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, dict)
            and RecoveryAnnouncement.RELATIONSHIP_KEY in self.relationship
        ):
            # Location-recovery announcement: {"recovery": <witness_hash_hex>}
            # embedded in a regular KEL rotation by the user's current key.
            # If the payload is malformed we leave the raw dict in place so
            # downstream KEL helpers (which isinstance-check for
            # RecoveryAnnouncement) treat it as a non-recovery txn rather
            # than crashing on garbage input.
            self.relationship = RecoveryAnnouncement.from_relationship(
                self.relationship
            )
        elif (
            isinstance(self.relationship, dict)
            and RecoveryProof.RELATIONSHIP_KEY in self.relationship
        ):
            # Recovers-inception proof: {"recovers": {commitment, R, s}}
            # carried by an inception-shaped txn whose prev_public_key_hash
            # points at the lost KEL's tip pkh.  Same tolerance as above.
            self.relationship = RecoveryProof.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, dict)
            and "credential_receipt" in self.relationship
        ):
            # Data-only encrypted VC receipt: {"credential_receipt": {lookup_key, iv, ct}}
            # Not a key event — no KEL rotation, no UTXO spend.  Silently
            # leave the raw dict in place on parse failure so the txn is
            # treated as a plain relationship by downstream code.
            self.relationship = CredentialReceipt.from_relationship(self.relationship)
        elif (
            isinstance(self.relationship, str)
            and len(self.relationship) > TransactionConsts.RELATIONSHIP_MAX_SIZE.value
        ):
            raise MaxRelationshipSizeExceeded(
                f"Relationship field cannot be greater than {TransactionConsts.RELATIONSHIP_MAX_SIZE.value} bytes"
            )

        for x in outputs:
            if not isinstance(x, Output):
                x = Output.from_dict(x)
            self.outputs.append(x)

        self.inputs = []
        for x in inputs:
            if not isinstance(x, Input):
                x = Input.from_dict(x)
            self.inputs.append(x)

        self.coinbase = coinbase
        self.miner_signature = miner_signature
        self.contract_generated = contract_generated
        self.never_expire = never_expire
        self.private = private
        self.exact_match = exact_match
        self.prerotated_key_hash = (
            prerotated_key_hash if isinstance(prerotated_key_hash, str) else ""
        )
        self.twice_prerotated_key_hash = (
            twice_prerotated_key_hash
            if isinstance(twice_prerotated_key_hash, str)
            else ""
        )
        self.public_key_hash = (
            public_key_hash if isinstance(public_key_hash, str) else ""
        )
        self.prev_public_key_hash = (
            prev_public_key_hash if isinstance(prev_public_key_hash, str) else ""
        )
        self.confirming_prev_public_key_hash = (
            confirming_prev_public_key_hash
            if isinstance(confirming_prev_public_key_hash, str)
            else ""
        )
        self.confirming_public_key_hash = (
            confirming_public_key_hash
            if isinstance(confirming_public_key_hash, str)
            else ""
        )
        self.confirming_prerotated_key_hash = (
            confirming_prerotated_key_hash
            if isinstance(confirming_prerotated_key_hash, str)
            else ""
        )
        self.confirming_twice_prerotated_key_hash = (
            confirming_twice_prerotated_key_hash
            if isinstance(confirming_twice_prerotated_key_hash, str)
            else ""
        )
        self.confirming_public_key = (
            confirming_public_key
            if isinstance(confirming_public_key, str)
            else ""
        )
        self.confirming_signature = (
            confirming_signature if isinstance(confirming_signature, str) else ""
        )
        self.spent_in_txn = spent_in_txn
        self._legacy_v8_root_only = False
        self.rotations = KELRotationElement.from_list(rotations)
        if (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
            and not self.rotations
            and (
                public_key_hash
                or prerotated_key_hash
                or twice_prerotated_key_hash
                or prev_public_key_hash
                or confirming_public_key_hash
                or confirming_public_key
            )
        ):
            first = KELRotationElement(
                public_key_hash=public_key_hash,
                prerotated_key_hash=prerotated_key_hash,
                twice_prerotated_key_hash=twice_prerotated_key_hash,
                prev_public_key_hash=prev_public_key_hash,
                public_key=public_key,
            )
            self.rotations = [first]
            if (
                confirming_prev_public_key_hash
                or confirming_public_key_hash
                or confirming_prerotated_key_hash
                or confirming_twice_prerotated_key_hash
                or confirming_public_key
                or confirming_signature
            ):
                self.rotations.append(
                    KELRotationElement(
                        public_key_hash=confirming_public_key_hash,
                        prerotated_key_hash=confirming_prerotated_key_hash,
                        twice_prerotated_key_hash=confirming_twice_prerotated_key_hash,
                        prev_public_key_hash=(
                            confirming_prev_public_key_hash
                            or first.public_key_hash
                        ),
                        public_key=confirming_public_key,
                        signature=confirming_signature,
                    )
                )
        if (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
            and self.rotations
        ):
            first = self.rotations[0]
            if not first.prev_public_key_hash and self.prev_public_key_hash:
                first.prev_public_key_hash = self.prev_public_key_hash
            for index in range(1, len(self.rotations)):
                if not self.rotations[index].prev_public_key_hash:
                    self.rotations[index].prev_public_key_hash = self.rotations[
                        index - 1
                    ].public_key_hash
            if not self.public_key_hash:
                self.public_key_hash = first.public_key_hash
            if not self.prerotated_key_hash:
                self.prerotated_key_hash = first.prerotated_key_hash
            if not self.twice_prerotated_key_hash:
                self.twice_prerotated_key_hash = first.twice_prerotated_key_hash
            if not self.prev_public_key_hash:
                self.prev_public_key_hash = first.prev_public_key_hash
            if not first.public_key and self.public_key:
                first.public_key = self.public_key
            elif first.public_key and not self.public_key:
                self.public_key = first.public_key
            if len(self.rotations) > 1:
                second = self.rotations[1]
                self.confirming_prev_public_key_hash = (
                    second.prev_public_key_hash or first.public_key_hash
                )
                self.confirming_public_key_hash = second.public_key_hash
                self.confirming_prerotated_key_hash = second.prerotated_key_hash
                self.confirming_twice_prerotated_key_hash = (
                    second.twice_prerotated_key_hash
                )
                self.confirming_public_key = second.public_key
                self.confirming_signature = second.signature

    @classmethod
    async def generate(
        cls,
        username_signature="",
        username="",
        value=0,
        fee=0.0,
        rid="",
        requester_rid="",
        requested_rid="",
        public_key="",
        dh_public_key="",
        private_key="",
        dh_private_key="",
        to="",
        inputs="",
        outputs="",
        coinbase=False,
        chattext=None,
        signin=None,
        relationship="",
        no_relationship=False,
        exact_match=False,
        version=7,
        miner_signature="",
        contract_generated=None,
        do_money=True,
        never_expire=False,
        private=False,
        masternode_fee=0.0,
        prerotated_key_hash="",
        twice_prerotated_key_hash="",
        public_key_hash="",
        prev_public_key_hash="",
    ):
        cls_inst = cls()
        cls_inst.config = Config()
        cls_inst.mongo = cls_inst.config.mongo
        cls_inst.app_log = getLogger("tornado.application")
        cls_inst.username_signature = username_signature
        cls_inst.username = username
        cls_inst.rid = rid
        cls_inst.requester_rid = requester_rid
        cls_inst.requested_rid = requested_rid
        cls_inst.dh_public_key = dh_public_key
        cls_inst.value = value
        cls_inst.fee = float(fee)
        cls_inst.masternode_fee = float(masternode_fee)
        cls_inst.dh_private_key = dh_private_key
        cls_inst.to = to
        cls_inst.time = int(time.time())
        cls_inst.outputs = []
        cls_inst.relationship = relationship
        if relationship:
            if hasattr(relationship, "to_string") and callable(
                getattr(relationship, "to_string")
            ):
                rel_preimage = relationship.to_string()
            else:
                rel_preimage = relationship
            cls_inst.relationship_hash = (
                hashlib.sha256(rel_preimage.encode()).digest().hex()
            )
        else:
            cls_inst.relationship_hash = ""
        cls_inst.no_relationship = no_relationship
        cls_inst.exact_match = exact_match
        cls_inst.version = version
        cls_inst.miner_signature = miner_signature

        for x in outputs:
            if isinstance(x, Output):
                out = x
            else:
                out = Output.from_dict(x)
            cls_inst.outputs.append(out)

        cls_inst.inputs = []
        for x in inputs:
            if isinstance(x, Input):
                inp = x
            else:
                inp = Input.from_dict(x)
            cls_inst.inputs.append(inp)

        cls_inst.coinbase = coinbase
        cls_inst.contract_generated = contract_generated
        cls_inst.public_key = public_key
        cls_inst.never_expire = never_expire
        cls_inst.private = private
        cls_inst.prerotated_key_hash = prerotated_key_hash
        cls_inst.twice_prerotated_key_hash = twice_prerotated_key_hash
        cls_inst.public_key_hash = public_key_hash
        cls_inst.prev_public_key_hash = prev_public_key_hash

        if do_money:
            await cls_inst.do_money()

        if private_key and public_key:
            from yadacoin.core.keyrotation import NodeKeyRotationManager

            cls_inst.hash = await cls_inst.generate_hash()
            cls_inst.transaction_signature = NodeKeyRotationManager._sign(
                private_key, cls_inst.hash
            )
        return cls_inst

    async def do_money(self):
        if self.coinbase:
            self.inputs = []
            return

        outputs_and_fee_total = (
            sum(amount_units(x.value) for x in self.outputs)
            + amount_units(self.fee)
            + amount_units(self.masternode_fee)
        ) / UNITS_PER_COIN
        if outputs_and_fee_total == 0:
            return

        from yadacoin.core.keyeventlog import public_key_address

        my_address = public_key_address(self.public_key)

        input_sum = 0
        inputs = []
        if self.inputs:
            input_sum = await self.evaluate_inputs(  # pragma: no cover
                input_sum, my_address, inputs, outputs_and_fee_total
            )
        else:
            input_sum = await self.generate_inputs(  # pragma: no cover
                input_sum,
                my_address,
                inputs,
                outputs_and_fee_total,
            )

        self.inputs = inputs

        if not self.inputs and not self.coinbase and outputs_and_fee_total > 0:
            raise NotEnoughMoneyException(
                "No inputs, not a coinbase, and transaction amount is greater than zero"
            )

        remainder = round(input_sum - outputs_and_fee_total, 8)

        found = False
        for x in self.outputs:
            if my_address == x.to:
                found = True
                x.value = round(x.value + remainder, 8)
                break

        if not found:
            return_change_output = Output(to=my_address, value=remainder)
            self.outputs.append(return_change_output)

    async def evaluate_inputs(
        self, input_sum, my_address, inputs, outputs_and_fee_total
    ):
        async for y in self.get_inputs(self.inputs):
            txn = await self.config.BU.get_transaction_by_id(y.id, instance=True)
            if not txn:
                raise MissingInputTransactionException()

            address = my_address

            input_sum = await self.sum_inputs(
                y, txn, address, input_sum, inputs, outputs_and_fee_total
            )
            if input_sum > outputs_and_fee_total or equal(
                input_sum, outputs_and_fee_total
            ):
                return input_sum

        raise NotEnoughMoneyException("not enough money")

    async def generate_inputs(
        self, input_sum, my_address, inputs, outputs_and_fee_total
    ):
        if getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION:
            source = self.config.BU.get_wallet_unspent_transactions_for_spending_v8(
                my_address, inc_mempool=True
            )
        else:
            source = self.config.BU.get_wallet_unspent_transactions_for_spending(
                my_address, inc_mempool=True
            )
        async for input_txn in source:
            txn = await self.config.BU.get_transaction_by_id(
                input_txn["id"], instance=True
            )
            if not txn:
                continue
            input_sum = await self.sum_inputs(
                Input.from_dict(txn.to_dict()),
                txn,
                my_address,
                input_sum,
                inputs,
                outputs_and_fee_total,
            )
            if input_sum > outputs_and_fee_total or equal(
                input_sum, outputs_and_fee_total
            ):
                return input_sum

        raise NotEnoughMoneyException("not enough money")

    async def sum_inputs(
        self,
        input_obj,
        input_txn,
        my_address,
        input_sum,
        inputs,
        outputs_and_fee_total,
        batch_txns=None,
    ):
        if any(i.id == input_obj.id for i in inputs):
            return input_sum
        address = my_address
        latest = getattr(getattr(self.config, "LatestBlock", None), "block", None)
        if (getattr(latest, "index", 0) or 0) + 1 >= CHAIN.KEL_TREE_SPENDING_FORK:
            from yadacoin.core.keyeventlog import KeyEventLog

            addresses = set(
                await KeyEventLog.spending_addresses(self, batch_txns=batch_txns)
            )
            # Wallet discovery may include sibling branches from local KEL docs.
            addresses.update(await KeyEventLog.get_kel_addresses(address=address))
            credited = sum(
                amount_units(o.value, historical=True)
                for o in input_txn.outputs if o.to in addresses
            )
            if credited and (not self.exact_match or credited == amount_units(outputs_and_fee_total)):
                inputs.append(input_obj)
                input_sum = (amount_units(input_sum) + credited) / UNITS_PER_COIN
            return input_sum
        # Prior-KEL-address value only when this txn is a key-log entry
        # (one-time keys: plain tip spends are not authorized).
        kel_log_spend = (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
        )
        try:
            if (
                not kel_log_spend
                and self.are_kel_fields_populated()
                and self.public_key
            ):
                kel_log_spend = await self.get_kel_cross_key_auth(
                    address,
                    mempool=True,
                    batch_txns=batch_txns,
                    extra_blocks=getattr(self, "extra_blocks", None),
                )
        except Exception:
            kel_log_spend = False

        credited = 0
        for txn_output in input_txn.outputs:
            if float(txn_output.value) <= 0.0:
                continue
            out_to = str(txn_output.to)
            owns = await self._output_owned_by_kel_spender(
                out_to,
                address,
                kel_log_spend,
                extra_blocks=getattr(self, "extra_blocks", None),
                batch_txns=batch_txns,
            )
            if not owns and kel_log_spend:
                parent_inc = getattr(input_txn, "inception_public_key_hash", None)
                my_inc = getattr(self, "inception_public_key_hash", None)
                pre = getattr(input_txn, "prerotated_key_hash", None) or ""
                if (
                    parent_inc
                    and my_inc
                    and parent_inc == my_inc
                    and pre
                    and out_to == pre
                ):
                    owns = True
            if not owns:
                continue
            credited += amount_units(txn_output.value, historical=True)
        if credited and (not self.exact_match or credited == amount_units(outputs_and_fee_total)):
            inputs.append(input_obj)
            input_sum = (amount_units(input_sum) + credited) / UNITS_PER_COIN
        return input_sum

    @classmethod
    def _from_dict_v8_rotations(cls, txn):
        """Normalize v8 rotations/root fields for canonical and legacy forms.

        Canonical v8 docs carry the four KEL hash fields only inside
        ``rotations[]``.  During rollout we still accept the legacy root-field
        form (including a root-only single-step entry with no rotations) and
        reject a doc where both locations disagree.
        """
        version = txn.get("version")
        try:
            version = int(version) if version is not None else None
        except (TypeError, ValueError):
            version = None
        raw_rotations = txn.get("rotations")
        rotations = KELRotationElement.from_list(raw_rotations)
        root = {
            field: txn.get(field, "") or ""
            for field in KELRotationElement.SERIALIZED_FIELDS
        }
        root_public_key = txn.get("public_key", "") or ""
        legacy_root_only = False
        if version == CHAIN.MULTI_ROTATION_TXN_VERSION:
            if not rotations:
                first = None
                if any(root.values()) or root_public_key:
                    first = KELRotationElement(
                        public_key_hash=root["public_key_hash"],
                        prerotated_key_hash=root["prerotated_key_hash"],
                        twice_prerotated_key_hash=root["twice_prerotated_key_hash"],
                        prev_public_key_hash=root["prev_public_key_hash"],
                        public_key=root_public_key,
                    )
                confirming_values = {
                    "prev_public_key_hash": txn.get(
                        "confirming_prev_public_key_hash", ""
                    )
                    or "",
                    "public_key_hash": txn.get("confirming_public_key_hash", "")
                    or "",
                    "prerotated_key_hash": txn.get(
                        "confirming_prerotated_key_hash", ""
                    )
                    or "",
                    "twice_prerotated_key_hash": txn.get(
                        "confirming_twice_prerotated_key_hash", ""
                    )
                    or "",
                    "public_key": txn.get("confirming_public_key", "") or "",
                    "signature": txn.get("confirming_signature", "") or "",
                }
                if any(confirming_values.values()):
                    if first is None:
                        first = KELRotationElement()
                    second = KELRotationElement(
                        public_key_hash=confirming_values["public_key_hash"],
                        prerotated_key_hash=confirming_values["prerotated_key_hash"],
                        twice_prerotated_key_hash=confirming_values[
                            "twice_prerotated_key_hash"
                        ],
                        prev_public_key_hash=(
                            confirming_values["prev_public_key_hash"]
                            or first.public_key_hash
                        ),
                        public_key=confirming_values["public_key"],
                        signature=confirming_values["signature"],
                    )
                    rotations = [first, second]
                    legacy_root_only = False
                elif first is not None and first.public_key_hash:
                    rotations = [first]
                    legacy_root_only = True
            if rotations:
                first = rotations[0]
                if not first.public_key and root_public_key:
                    first.public_key = root_public_key
                elif (
                    first.public_key
                    and root_public_key
                    and root_public_key != first.public_key
                ):
                    raise InvalidTransactionException(
                        "legacy v8 root public_key does not match "
                        "rotations[0].public_key"
                    )
                if first.public_key and not root_public_key:
                    root_public_key = first.public_key
                for index, element in enumerate(rotations):
                    if not element.prev_public_key_hash:
                        if index == 0:
                            element.prev_public_key_hash = root["prev_public_key_hash"]
                        else:
                            element.prev_public_key_hash = rotations[
                                index - 1
                            ].public_key_hash
                derived = {
                    "public_key_hash": rotations[0].public_key_hash,
                    "prerotated_key_hash": rotations[0].prerotated_key_hash,
                    "twice_prerotated_key_hash": rotations[0].twice_prerotated_key_hash,
                    "prev_public_key_hash": rotations[0].prev_public_key_hash,
                }
                for field in KELRotationElement.SERIALIZED_FIELDS:
                    if field in txn and root[field] != derived[field]:
                        raise InvalidTransactionException(
                            f"legacy v8 root {field} ({root[field]}) does not "
                            f"match rotations[0].{field} ({derived[field]})"
                        )
                root = derived
        return rotations, root, root_public_key, legacy_root_only

    @classmethod
    def from_dict(cls, txn):
        rotations, root_fields, root_public_key, legacy_root_only = cls._from_dict_v8_rotations(txn)
        inst = cls(
            txn_time=txn.get("time"),
            transaction_signature=txn.get("id"),
            rid=txn.get("rid", ""),
            relationship=txn.get("relationship", ""),
            public_key=root_public_key,
            dh_public_key=txn.get("dh_public_key"),
            fee=float(txn.get("fee", 0)),
            requester_rid=txn.get("requester_rid", ""),
            requested_rid=txn.get("requested_rid", ""),
            txn_hash=txn.get("hash", ""),
            inputs=txn.get("inputs", []),
            outputs=txn.get("outputs", []),
            coinbase=False,  # Never trust external coinbase flag; Block.init_async recomputes it via Block.is_coinbase()
            version=txn.get("version"),
            miner_signature=txn.get("miner_signature", ""),
            contract_generated=txn.get("contract_generated"),
            relationship_hash=txn.get("relationship_hash", ""),
            private=txn.get("private", False),
            never_expire=txn.get("never_expire", False),
            masternode_fee=float(txn.get("masternode_fee", 0)),
            prerotated_key_hash=root_fields["prerotated_key_hash"],
            twice_prerotated_key_hash=root_fields["twice_prerotated_key_hash"],
            public_key_hash=root_fields["public_key_hash"],
            prev_public_key_hash=root_fields["prev_public_key_hash"],
            spent_in_txn=txn.get("spent_in_txn", ""),
            counter=txn.get("counter", None),
            inception_public_key_hash=txn.get("inception_public_key_hash", None),
            branch_public_key_hash_path=txn.get("branch_public_key_hash_path", None),
            rotations=rotations,
        )
        inst._legacy_v8_root_only = legacy_root_only
        return inst

    def in_the_future(self):
        """Tells whether the transaction is too far away in the future"""
        return int(self.time) > time.time() + CHAIN.TIME_TOLERANCE

    async def get_inputs(self, inputs):
        for x in inputs:
            yield x

    @property
    async def contract_generated(self):
        if self._contract_generated is None:
            if await self.get_generating_contract():
                self._contract_generated = True
            else:
                self._contract_generated = False
        return self._contract_generated

    @contract_generated.setter
    def contract_generated(self, value):
        self._contract_generated = value

    async def get_generating_contract(self):
        from yadacoin.contracts.base import Contract

        smart_contract_txn_block = await self.config.mongo.async_db.blocks.find_one(
            {
                "transactions.relationship.smart_contract.identity.public_key": self.public_key
            },
            sort=[("time", 1)],
        )
        if not smart_contract_txn_block:
            return
        for txn in smart_contract_txn_block.get("transactions"):  # pragma: no cover
            txn_obj = Transaction.from_dict(txn)
            if (
                isinstance(txn_obj.relationship, Contract)
                and txn_obj.relationship.identity.public_key == self.public_key
            ):
                return txn_obj

    @staticmethod
    def ensure_instance(txn):
        if isinstance(txn, Transaction):
            return txn
        else:
            return Transaction.from_dict(txn)

    @staticmethod
    async def handle_exception(e, txn, transactions=None):
        if transactions is None:
            transactions = []
        if isinstance(e, TooManyInputsException):
            txn.inputs = []
        config = Config()
        await config.mongo.async_db.failed_transactions.insert_one(
            {
                "reason": f"{e.__class__.__name__}",
                "txn": txn.to_dict(),
                "error": format_exc(),
            }
        )
        await config.mongo.async_db.miner_transactions.delete_many(
            {"id": txn.transaction_signature}
        )
        config.app_log.warning("Exception {}".format(e))

        if txn.spent_in_txn:
            if txn.spent_in_txn in transactions:
                transactions.remove(txn.spent_in_txn)
            await config.mongo.async_db.miner_transactions.delete_many(
                {"id": txn.spent_in_txn.transaction_signature}
            )

    def sign_pq_transaction(self, hash_value, private_key, public_key=None):
        """Sign a v8 transaction hash with ML-DSA and set public_key/signature."""
        if getattr(self, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION:
            raise InvalidTransactionException(
                "PQ transaction signatures require a version 8 transaction"
            )
        from yadacoin.core import pqcrypto

        public = (
            bytes(public_key)
            if public_key is not None
            else pqcrypto.mldsa_public_key_bytes(private_key)
        )
        self.public_key = public.hex()
        self.transaction_signature = pqcrypto.mldsa_sign(
            hash_value.encode("utf-8"), private_key
        )
        return self

    def verify_pq_transaction_signature(self, hash_value, expected_public_key=None):
        """Verify the v8 transaction-level ML-DSA signature."""
        if getattr(self, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION:
            raise InvalidTransactionException(
                "PQ transaction signatures require a version 8 transaction"
            )
        from yadacoin.core import pqcrypto

        public_hex = expected_public_key or self.public_key
        try:
            public = bytes.fromhex(public_hex)
        except (TypeError, ValueError):
            raise InvalidTransactionException(
                "v8 transaction has no valid ML-DSA public key"
            )
        return pqcrypto.mldsa_verify(
            self.transaction_signature,
            hash_value.encode("utf-8"),
            public,
        )

    def _require_supported_version(self):
        """Reject transaction versions newer than the known format.

        Version 7 remains valid before the activation fork and version 8 at or
        after it; versions above 8 have no defined consensus rules and must
        never be accepted.
        """
        version = getattr(self, "version", None)
        if version is None:
            return
        try:
            version = int(version)
        except (TypeError, ValueError):
            raise InvalidTransactionException(
                f"invalid transaction version: {version!r}"
            )
        if version > CHAIN.MULTI_ROTATION_TXN_VERSION:
            raise InvalidTransactionException(
                "unsupported transaction version {}; maximum is {}".format(
                    version, CHAIN.MULTI_ROTATION_TXN_VERSION
                )
            )

    def requires_pq_signature(self) -> bool:
        """Return True for transactions that must present a hybrid signature.

        PQ signatures are a version-8 capability. Version 7 KEL transactions
        remain accepted with classical secp256k1 signatures so existing
        browser and mobile clients keep working; they are not post-quantum.
        Coinbase keeps its hybrid exception until the coinbase format decision.
        """
        if self.coinbase:
            return True
        if not self.are_kel_fields_populated():
            return False
        return getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION

    @staticmethod
    def _pq_key_from_bytes(value):
        if not value:
            return None
        try:
            if isinstance(value, str):
                raw = bytes.fromhex(value.strip())
            else:
                raw = bytes(value)
        except (TypeError, ValueError):
            return None
        return raw if len(raw) == 1952 else None

    @classmethod
    def _pq_commitment_from_tx(cls, tx):
        """Return the ML-DSA commitment declared by a transaction, if any."""
        candidates = []
        if isinstance(tx, dict):
            tx_id = tx.get("id") or ""
            inception = tx.get("inception_public_key_hash") or ""
            public_key_hash = document_kel_field(tx, "public_key_hash") or ""
            direct = None
            for element in tx.get("rotations") or []:
                if isinstance(element, dict):
                    direct = cls._pq_key_from_bytes(element.get("public_key", ""))
                    if direct:
                        break
            if direct:
                candidates.append(direct)
            rel = tx.get("relationship") or {}
            rel = rel.get("identity") if isinstance(rel, dict) else None
            if isinstance(rel, dict):
                committed = cls._pq_key_from_bytes(rel.get("public_key", ""))
                if committed:
                    candidates.append(committed)
        else:
            tx_id = getattr(tx, "transaction_signature", "")
            inception = getattr(tx, "inception_public_key_hash", "") or ""
            public_key_hash = getattr(tx, "public_key_hash", "") or ""
            direct = cls._pq_key_from_bytes(getattr(tx, "public_key", ""))
            if direct:
                candidates.append(direct)
            elif getattr(tx, "rotations", None):
                for element in tx.rotations:
                    direct = cls._pq_key_from_bytes(
                        getattr(element, "public_key", "")
                    )
                    if direct:
                        break
                if direct:
                    candidates.append(direct)
            rel = getattr(tx, "relationship", None)
            if isinstance(rel, IdentityAnnouncement):
                committed = cls._pq_key_from_bytes(
                    getattr(rel, "public_key", "")
                )
                if committed:
                    candidates.append(committed)
        if len(set(candidates)) > 1:
            raise InvalidTransactionSignatureException(
                "transaction contains conflicting ML-DSA commitments"
            )
        return (
            (candidates[0], inception, public_key_hash, tx_id) if candidates else None
        )

    @staticmethod
    def _pq_commitment_successors(tx):
        """Return PQ keys committed as successors by a KEL transaction."""
        keys = set()
        if isinstance(tx, dict):
            rotations = tx.get("rotations") or []
            for element in rotations:
                if isinstance(element, dict):
                    raw = element.get("public_key", "")
                    if raw:
                        parsed = Transaction._pq_key_from_bytes(raw)
                        if parsed:
                            keys.add(parsed)
        else:
            for element in getattr(tx, "rotations", None) or []:
                raw = getattr(element, "public_key", "")
                if raw:
                    parsed = Transaction._pq_key_from_bytes(raw)
                    if parsed:
                        keys.add(parsed)
        return keys

    @staticmethod
    def _pq_commitment_successor_addresses(tx):
        """Return PQ successor addresses committed by a KEL transaction.

        Includes precommitted hashes, not only revealed public keys, so a
        signer that is still only a ``prerotated_key_hash`` /
        ``twice_prerotated_key_hash`` is recognized as authorized.
        """
        from yadacoin.core.pqaddress import encode_pq_address

        addresses = set()

        def _add(value):
            if isinstance(value, str) and value.startswith("yada1"):
                addresses.add(value)
                return
            parsed = Transaction._pq_key_from_bytes(value)
            if parsed:
                addresses.add(encode_pq_address(parsed))

        def _from_obj(obj, getter):
            for field in (
                "public_key_hash",
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
                "public_key",
            ):
                _add(getter(field, ""))

        if isinstance(tx, dict):
            for field in (
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
                "public_key_hash",
            ):
                _add(tx.get(field, ""))
            for element in tx.get("rotations") or []:
                if isinstance(element, dict):
                    _from_obj(
                        element,
                        lambda key, default="", item=element: item.get(key, default),
                    )
        else:
            for field in (
                "prerotated_key_hash",
                "twice_prerotated_key_hash",
                "public_key_hash",
            ):
                _add(getattr(tx, field, ""))
            for element in getattr(tx, "rotations", None) or []:
                _from_obj(
                    element,
                    lambda key, default="", item=element: getattr(item, key, default),
                )
        return addresses

    @staticmethod
    def _tx_matches_inception(tx, inception):
        if isinstance(tx, dict):
            return (
                tx.get("inception_public_key_hash") == inception
                or document_kel_field(tx, "public_key_hash") == inception
            )
        return (
            getattr(tx, "inception_public_key_hash", None) == inception
            or getattr(tx, "public_key_hash", None) == inception
        )

    @staticmethod
    def _tx_id(tx):
        return (
            tx.get("id", "")
            if isinstance(tx, dict)
            else getattr(tx, "transaction_signature", "")
        )

    async def pq_committed_public_key(
        self, batch_txns=None, block=None, extra_blocks=None
    ):
        """Return the one committed ML-DSA key for this KEL identity.

        The ML-DSA commitment is carried by ``public_key`` on the transaction
        or rotation/identity payload. Conflicting commitments for the same
        inception are rejected.
        """
        inception = getattr(self, "inception_public_key_hash", None)
        if not inception and isinstance(self.relationship, IdentityAnnouncement):
            inception = self.public_key_hash

        own_commitments = set()
        prior_commitments = set()
        prior_txns = []
        own = self._pq_commitment_from_tx(self)
        if self.coinbase and own:
            return own[0]
        if not inception:
            return None
        if own:
            own_commitments.add(own[0])

        for tx in list(batch_txns or []):
            if tx is self:
                continue
            if not self._tx_matches_inception(tx, inception):
                continue
            found = self._pq_commitment_from_tx(tx)
            if found:
                prior_commitments.add(found[0])
                prior_txns.append(tx)

        blocks = []
        if block is not None:
            blocks.append(block)
        blocks.extend(extra_blocks or getattr(self, "extra_blocks", []) or [])
        for candidate in blocks:
            for tx in getattr(candidate, "transactions", []) or []:
                if not self._tx_matches_inception(tx, inception):
                    continue
                found = self._pq_commitment_from_tx(tx)
                if found:
                    prior_commitments.add(found[0])
                    prior_txns.append(tx)

        if block is not None:
            try:
                effective_pq_height = int(getattr(block, "index", 0) or 0)
            except (TypeError, ValueError):
                effective_pq_height = 0
            below_index = effective_pq_height
            fork_indices = {
                int(getattr(extra_block, "index"))
                for extra_block in blocks[1:]
                if getattr(extra_block, "index", None) is not None
            }
        else:
            latest = getattr(getattr(self.config, "LatestBlock", None), "block", None)
            try:
                effective_pq_height = int(getattr(latest, "index", 0) or 0) + 1
            except (TypeError, ValueError):
                effective_pq_height = 1
            below_index = effective_pq_height
            fork_indices = set()

        try:
            index_clause = {"$lt": below_index}
            if fork_indices:
                index_clause["$nin"] = list(fork_indices)
            cursor = self.config.mongo.async_db.blocks.find(
                {
                    "index": index_clause,
                    "$or": [
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "inception_public_key_hash": inception,
                                    "public_key": {"$ne": ""},
                                }
                            }
                        },
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "inception_public_key_hash": inception,
                                    "relationship.identity.username": {"$ne": ""},
                                }
                            }
                        },
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "public_key_hash": inception,
                                    "public_key": {"$ne": ""},
                                }
                            }
                        },
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "rotations": {
                                        "$elemMatch": {"public_key_hash": inception}
                                    },
                                    "public_key": {"$ne": ""},
                                }
                            }
                        },
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "public_key_hash": inception,
                                    "prev_public_key_hash": "",
                                    "relationship.identity.username": {"$ne": ""},
                                }
                            }
                        },
                        {
                            "transactions": {
                                "$elemMatch": {
                                    "rotations": {
                                        "$elemMatch": {
                                            "public_key_hash": inception,
                                            "prev_public_key_hash": "",
                                        }
                                    },
                                    "relationship.identity.username": {"$ne": ""},
                                }
                            }
                        },
                    ],
                },
                {"transactions": 1},
            )
            async for doc in cursor:
                for tx in doc.get("transactions") or []:
                    if not self._tx_matches_inception(tx, inception):
                        continue
                    found = self._pq_commitment_from_tx(tx)
                    if found:
                        prior_commitments.add(found[0])
                        prior_txns.append(tx)
        except Exception:
            self.app_log.debug(
                "unable to query historical PQ commitments", exc_info=True
            )

        # Mempool is part of the candidate set only for live mempool validation,
        # never while validating a block.
        if block is None:
            try:
                cursor = self.config.mongo.async_db.miner_transactions.find(
                    {
                        "$or": [
                            {
                                "inception_public_key_hash": inception,
                                "public_key": {"$ne": ""},
                            },
                            {
                                "inception_public_key_hash": inception,
                                "relationship.identity.username": {"$ne": ""},
                            },
                            {
                                "public_key_hash": inception,
                                "public_key": {"$ne": ""},
                            },
                            {
                                "rotations": {
                                    "$elemMatch": {"public_key_hash": inception}
                                },
                                "public_key": {"$ne": ""},
                            },
                            {
                                "public_key_hash": inception,
                                "prev_public_key_hash": "",
                                "relationship.identity.username": {"$ne": ""},
                            },
                            {
                                "rotations": {
                                    "$elemMatch": {
                                        "public_key_hash": inception,
                                        "prev_public_key_hash": "",
                                    }
                                },
                                "relationship.identity.username": {"$ne": ""},
                            },
                        ]
                    },
                    {
                        "id": 1,
                        "inception_public_key_hash": 1,
                        "public_key_hash": 1,
                        "prev_public_key_hash": 1,
                        "rotations": 1,
                        "public_key": 1,
                        "relationship": 1,
                    },
                )
                async for doc in cursor:
                    if doc.get("id") == self.transaction_signature:
                        continue
                    found = self._pq_commitment_from_tx(doc)
                    if found:
                        prior_commitments.add(found[0])
                        prior_txns.append(doc)
            except Exception:
                self.app_log.debug(
                    "unable to query mempool PQ commitments", exc_info=True
                )

        if own_commitments and prior_commitments:
            own_key = next(iter(own_commitments))
            if own_key in prior_commitments:
                return own_key
            from yadacoin.core.pqaddress import encode_pq_address

            own_address = None
            try:
                own_address = encode_pq_address(own_key)
            except Exception:
                pass
            successors = set()
            successor_addresses = set()
            for prior_tx in prior_txns:
                successors.update(self._pq_commitment_successors(prior_tx))
                successor_addresses.update(
                    self._pq_commitment_successor_addresses(prior_tx)
                )
            if own_key in successors or (
                own_address and own_address in successor_addresses
            ):
                return own_key

        commitments = own_commitments | prior_commitments
        if len(commitments) > 1:
            raise InvalidTransactionSignatureException(
                "multiple conflicting ML-DSA commitments for this KEL identity"
            )

        # A top-level PQ commitment is a one-time migration for an existing KEL
        # chain.  It must be confirmed before the PQ fork.  At/after activation,
        # only an inception identity announcement may establish a fresh commitment.
        if (
            own_commitments
            and not prior_commitments
            and effective_pq_height >= CHAIN.PQ_SIGNATURE_FORK
            and not isinstance(self.relationship, IdentityAnnouncement)
        ):
            raise InvalidTransactionSignatureException(
                "PQ enrollment transactions must be confirmed before the PQ fork"
            )
        return next(iter(commitments), None)

    def _require_pq_commitments_allowed(self, height):
        return

    def verify_signature(
        self, address, hash_value=None, require_pq=None, expected_pq_public=None
    ):
        hash_bytes = (hash_value if hash_value is not None else self.hash).encode(
            "utf-8"
        )
        from yadacoin.core import pqcrypto as _pqc

        public_hex = expected_pq_public or self.public_key
        try:
            if isinstance(public_hex, (bytes, bytearray)):
                public_raw = bytes(public_hex)
            else:
                public_raw = bytes.fromhex(public_hex or "")
        except (TypeError, ValueError):
            raise InvalidTransactionSignatureException(
                "transaction has no valid ML-DSA public key"
            )
        if (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
            or len(public_raw) == 1952
        ):
            if len(public_raw) != 1952:
                raise InvalidTransactionSignatureException(
                    "v8 transaction has no valid ML-DSA public key"
                )
            if not _pqc.mldsa_verify(self.transaction_signature, hash_bytes, public_raw):
                raise InvalidTransactionSignatureException(
                    "ML-DSA transaction signature did not verify"
                )
            return

        if _pqc.is_hybrid_signature(self.transaction_signature):
            raise InvalidTransactionSignatureException(
                "hybrid signatures are not allowed; v7 transactions must be "
                "secp256k1 and v8 transactions must be ML-DSA-65"
            )
        try:
            result = verify_signature(
                base64.b64decode(self.transaction_signature),
                hash_bytes,
                bytes.fromhex(self.public_key),
            )
            if not result:
                raise Exception()
        except Exception:
            try:
                vk = VerifyingKey.from_string(
                    bytes.fromhex(self.public_key), curve=SECP256k1
                )
                result = vk.verify(
                    base64.b64decode(self.transaction_signature),
                    hash_bytes,
                    hashlib.sha256,
                    sigdecode=sigdecode_der,
                )
                if not result:
                    raise Exception()
            except Exception:
                try:
                    result = VerifyMessage(
                        address,
                        BitcoinMessage(
                            hash_value if hash_value is not None else self.hash,
                            magic="",
                        ),
                        self.transaction_signature,
                    )
                    if not result:
                        raise
                except Exception:
                    raise InvalidTransactionSignatureException(
                        "transaction signature did not verify"
                    )

    @staticmethod
    def _kel_in_sibling_txns(txns, address, current_sig):
        for t in txns or ():
            if t.transaction_signature == current_sig:
                continue
            if (
                t.prerotated_key_hash == address
                or t.twice_prerotated_key_hash == address
            ):
                return True
            rel = getattr(t, "relationship", None)
            if isinstance(rel, BranchAnnouncement) and address in (
                rel.prerotated_key_hash,
                rel.twice_prerotated_key_hash,
            ):
                return True
        return False

    async def verify(
        self,
        check_input_spent=False,
        check_max_inputs=False,
        check_masternode_fee=False,
        check_kel=False,
        check_dynamic_nodes=False,
        check_agent_registration=False,
        check_content_takedown=False,
        check_branch_announcement=False,
        check_credential_announcement=False,
        check_multi_rotation=None,
        check_token_ops=False,
        block=None,
        mempool=False,
        batch_txns=None,
        extra_blocks=None,
    ):
        from yadacoin.contracts.base import Contract
        from yadacoin.core.keyeventlog import (
            KELExceptionPreviousKeyHashReferenceMissing,
        )

        if check_max_inputs and len(self.inputs) > CHAIN.MAX_INPUTS:
            raise TooManyInputsException(
                f"Maximum inputs of {CHAIN.MAX_INPUTS} exceeded."
            )

        input_ids = [
            item.id for item in (getattr(self, "inputs", None) or [])
        ]
        if any(not isinstance(uid, str) or not uid for uid in input_ids):
            raise InvalidTransactionException("Invalid input id")
        if len(input_ids) != len(set(input_ids)):
            raise InvalidTransactionException("Duplicate input id")
        if (
            getattr(self, "transaction_signature", None)
            and self.transaction_signature in input_ids
        ):
            raise InvalidTransactionException("Transaction references itself")

        if block is not None:
            _pq_gate_height = int(getattr(block, "index", 0) or 0)
        else:
            _pq_gate_height = int(
                getattr(
                    getattr(getattr(self.config, "LatestBlock", None), "block", None),
                    "index",
                    0,
                )
                or 0
            ) + (1 if mempool else 0)
        tree_rules = _pq_gate_height >= CHAIN.KEL_TREE_SPENDING_FORK
        if (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
            and CHAIN.v8_precommitments_required(_pq_gate_height)
            and not (
                self.public_key_hash
                and self.prerotated_key_hash
                and self.twice_prerotated_key_hash
            )
        ):
            raise InvalidTransactionException(
                "Version 8 transaction requires non-empty precommitment fields"
            )
        if tree_rules:
            output_units = sum(amount_units(o.value) for o in self.outputs)
            fee_units = amount_units(self.fee) + amount_units(self.masternode_fee)
        if tree_rules or extra_blocks is not None:
            self.extra_blocks = extra_blocks or []
        if tree_rules and getattr(self, "inputs", None) and self.are_kel_fields_populated():
            check_kel = True
        if not tree_rules and (
            self.are_kel_fields_populated()
            or getattr(self, "prev_public_key_hash", None)
        ):
            # On-chain branch roots are a new consensus authorization. Gate
            # them explicitly before the fork even when the announcement sits
            # in the same block batch or extra_blocks view.
            from yadacoin.core.keyeventlog import IdentityChainView, is_branch_link

            _pre_view = IdentityChainView(
                block_index=_pq_gate_height if block is not None else None,
                batch_txns=batch_txns if block is not None else None,
                extra_blocks=getattr(self, "extra_blocks", None) or [],
                use_mempool=bool(mempool and block is None),
            )
            try:
                _pre_parent = (
                    await _pre_view.find_by_pkh(self.prev_public_key_hash)
                    if getattr(self, "prev_public_key_hash", None)
                    else None
                )
            except Exception:
                # Minimal unit-test configs may not have a database; the
                # downstream KEL verifier still enforces branch-root gating.
                _pre_parent = None
            if _pre_parent is not None:
                _pre_entry = (
                    self.rotations[0]
                    if getattr(self, "rotations", None)
                    else self
                )
                if is_branch_link(_pre_parent, _pre_entry):
                    raise InvalidTransactionException(
                        "Branch root spend not allowed before fork height "
                        f"{CHAIN.KEL_TREE_SPENDING_FORK}"
                    )
        self._require_supported_version()
        self._require_pq_commitments_allowed(_pq_gate_height)
        from yadacoin.core import pqcrypto as _pqc_gate

        if _pqc_gate.is_hybrid_signature(self.transaction_signature):
            raise InvalidTransactionException(
                "hybrid signatures are not allowed; v7 transactions must be "
                "secp256k1 and v8 transactions must be ML-DSA-65"
            )

        verify_hash = await self.generate_hash()
        try:
            public_key_bytes = bytes.fromhex(self.public_key)
            if len(public_key_bytes) == 1952:
                from yadacoin.core.pqaddress import encode_pq_address

                address = encode_pq_address(public_key_bytes)
            else:
                address = str(P2PKHBitcoinAddress.from_pubkey(public_key_bytes))
        except Exception:
            raise InvalidTransactionException(
                "transaction public_key is not a valid address key"
            )
        if block is not None:
            _pq_height = int(getattr(block, "index", 0) or 0)
        else:
            _configured_index = getattr(
                getattr(getattr(self.config, "LatestBlock", None), "block", None),
                "index",
                0,
            )
            _pq_height = int(_configured_index or 0) + (1 if mempool else 0)
        require_pq = (
            self.requires_pq_signature()
            and _pq_height >= CHAIN.PQ_SIGNATURE_FORK
            and getattr(self, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION
        )
        expected_pq_public = None

        if self.rotations or (
            getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
            and self.are_kel_fields_populated()
        ):
            await self._verify_multi_rotation(verify_hash, block, check_multi_rotation)

        if check_kel and self.is_kel_slot_scoped():
            if mempool and await self.is_kel_slot_taken():
                raise InvalidTransactionException(
                    "Duplicate KEL entry: another entry already occupies this key event slot"
                )
            slot_block_index = block.index if block is not None else None
            if (
                slot_block_index is None
                or slot_block_index >= CHAIN.KEL_UNIQUE_SLOT_FORK
            ) and self.kel_slot_in_batch(batch_txns):
                raise InvalidTransactionException(
                    "Duplicate KEL entry: another entry in this block occupies the same key event slot"
                )
            if check_kel and mempool and block is None:
                await self.reject_malformed_kel_mempool_entry()

        if check_kel:
            from yadacoin.core.keyeventlog import KeyEvent

            has_kel = False
            if isinstance(self.relationship, CredentialReceipt):
                # Data-only receipt: no KEL rotation, no UTXO spend.  Only
                # enforce the "no funds" invariant to prevent misuse as a
                # covert value-transfer vehicle.
                if self.inputs or any(float(o.value) > 0 for o in self.outputs):
                    raise InvalidTransactionException(
                        "CredentialReceipt transactions must not include "
                        "inputs or value-bearing outputs."
                    )
            else:
                has_kel = await self.has_key_event_log(
                    block, mempool, include_offchain=not (tree_rules and self.inputs)
                )
                # If the on-chain (or mempool) check didn't find a parent,
                # also check batch_txns — the parent may be a sibling in the
                # block currently being assembled (e.g. inception + confirming
                # in the same block).  This mirrors the sibling-lookup in
                # Block.verify() and is needed when validate_transactions is
                # called with mempool=False (block proxy) so that legitimate
                # same-block KEL pairs are not incorrectly excluded.
                if not has_kel and batch_txns:
                    has_kel = self._kel_in_sibling_txns(
                        batch_txns, address, self.transaction_signature
                    )
                if not has_kel and extra_blocks:
                    for extra_block in extra_blocks:
                        if (
                            block is not None
                            and getattr(extra_block, "index", None) is not None
                            and extra_block.index > block.index
                        ):
                            continue
                        if self._kel_in_sibling_txns(
                            extra_block.transactions,
                            address,
                            self.transaction_signature,
                        ):
                            has_kel = True
                            break

            if has_kel:
                txn_key_event = KeyEvent(self)
                await txn_key_event.verify(
                    batch_txns=batch_txns,
                    block_index=block.index if block is not None else None,
                    use_mempool=mempool,
                    allow_offchain_parent=False if tree_rules and self.inputs else None,
                    extra_blocks=extra_blocks,
                )
            elif isinstance(self.relationship, (RecoveryProof, RecoveryTransition)):
                # A recovers-inception is signed by a brand-new K_0, so the
                # signing key has no prior KEL of its own — has_key_event_log
                # therefore returns False.  But it carries
                # prev_public_key_hash pointing at the LOST delegator KEL's
                # tip pkh and embeds the Schnorr proof that authorises the
                # delegation.  Route it through KeyEvent.verify so
                # KeyEventLog.init_async dispatches to
                # verify_recovery_inception, which validates the ZKP against
                # the on-chain {"recovery": <witness_hash>} announcement.
                txn_key_event = KeyEvent(self)
                await txn_key_event.verify(
                    batch_txns=batch_txns,
                    block_index=block.index if block is not None else None,
                    use_mempool=mempool,
                    extra_blocks=extra_blocks,
                )
            elif self.prev_public_key_hash and (
                block is None or block.index >= CHAIN.CHECK_KEL_PREV_HASH_FORK
            ):
                raise KELExceptionPreviousKeyHashReferenceMissing(
                    "Key event claims to have a key event log by specifying prev_public_key_hash, but no key event log found.",
                    txn=self,
                )

            # Unique inception: no second KEL root for the same public_key_hash
            # / inception tag (covers re-included identical ids and fresh ids).
            _uniq_idx = block.index if block is not None else None
            if _uniq_idx is None or _uniq_idx >= CHAIN.KEL_UNIQUE_INCEPTION_FORK:
                await self.assert_unique_inception(
                    block_index=_uniq_idx,
                    batch_txns=batch_txns,
                    extra_blocks=extra_blocks,
                    use_mempool=mempool,
                )

            if has_kel:
                if block is not None:
                    _kel_index = block.index
                elif mempool:
                    _kel_index = self.config.LatestBlock.block.index + 1
                else:
                    _kel_index = self.config.LatestBlock.block.index

                if _kel_index >= CHAIN.CHECK_KEL_SPENDS_ENTIRELY_FORK:
                    # Build the KEL once and reuse it for both output-rule
                    # enforcement and cross-key spend authorization below,
                    # instead of rebuilding the chain twice.  Block verification
                    # reads fresh from Mongo via the tagging system; the mempool
                    # path benefits from the same tagging fast-path.
                    await self.verify_kel_output_rules(block=block, mempool=mempool)

        if verify_hash != self.hash:
            raise InvalidTransactionException(
                f"transaction is invalid - {verify_hash} - {self.hash}"
            )

        self.verify_signature(
            address,
            hash_value=verify_hash,
            require_pq=require_pq,
            expected_pq_public=expected_pq_public,
        )

        relationship = self.relationship
        if isinstance(self.relationship, Contract):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, NodeAnnouncement):
            relationship = self.relationship.to_string()
            if not check_dynamic_nodes:
                raise InvalidTransactionException(
                    f"Node announcement transactions (version 7) not allowed before fork height {CHAIN.DYNAMIC_NODES_FORK}"
                )
            # Verify collateral output: must have an output of exactly COLLATERAL_AMOUNT to collateral_address
            collateral_address = self.relationship.collateral_address
            if not collateral_address:
                raise InvalidTransactionException(
                    "Node announcement transaction missing collateral_address"
                )
            collateral_outputs = [
                o
                for o in self.outputs
                if o.to == collateral_address
                and float(o.value) == float(CHAIN.DYNAMIC_NODES_COLLATERAL_AMOUNT)
            ]
            if not collateral_outputs:
                raise InvalidTransactionException(
                    f"Node announcement transaction must include an output of {CHAIN.DYNAMIC_NODES_COLLATERAL_AMOUNT} YDA to collateral_address {collateral_address}"
                )
        elif isinstance(self.relationship, AgentAnnouncement):
            relationship = self.relationship.to_string()
            if not check_agent_registration:
                raise InvalidTransactionException(
                    f"Agent registration transactions not allowed before fork height {CHAIN.AGENT_REGISTRY_FORK}"
                )
            if not self.relationship.endpoint_url:
                raise InvalidTransactionException(
                    "Agent registration transaction missing endpoint_url"
                )
        elif isinstance(self.relationship, IdentityAnnouncement):
            relationship = self.relationship.to_string()
            await self.relationship.verify(
                self.public_key,
                exclude_txn_sig=self.transaction_signature,
                extra_blocks=extra_blocks,
                use_mempool=mempool,
                below_index=block.index if block is not None else None,
                batch_txns=batch_txns,
            )
        elif isinstance(self.relationship, RotationAnnouncement):
            relationship = self.relationship.to_string()
            # Rotation-only announcements must NOT be inception transactions
            if not self.prev_public_key_hash:
                raise InvalidTransactionException(
                    "Rotation announcement without 'identity' is only valid for subsequent rotations, "
                    "not inception (prev_public_key_hash is empty)"
                )
            # Validate P-256 key consistency for secp256r1 rotations
            if self.relationship.curve == "secp256r1":
                try:
                    self.relationship.validate_p256()
                except ValueError as exc:
                    raise InvalidTransactionException(
                        f"Rotation announcement: invalid P-256 key — {exc}"
                    )
        elif isinstance(self.relationship, BranchAnnouncement):
            relationship = self.relationship.to_string()
            if not check_branch_announcement:
                raise InvalidTransactionException(
                    f"Branch announcement transactions not allowed before fork height "
                    f"{CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK}"
                )
            if not self.prev_public_key_hash:
                raise InvalidTransactionException(
                    "Branch announcement is only valid for subsequent rotations, "
                    "not inception (prev_public_key_hash is empty)"
                )
            if self.relationship.branch_type:
                height = _relationship_verify_height(block)
                if height < CHAIN.KEL_BRANCH_TYPE_FORK:
                    raise InvalidTransactionException(
                        f"Typed branch announcement transactions not allowed before "
                        f"fork height {CHAIN.KEL_BRANCH_TYPE_FORK}"
                    )
                if (
                    self.relationship.branch_type == "device"
                    and height < CHAIN.KEL_BRANCH_DEVICE_FORK
                ):
                    raise InvalidTransactionException(
                        f"Device branch announcement transactions not allowed "
                        f"before fork height {CHAIN.KEL_BRANCH_DEVICE_FORK}"
                    )
            if self.relationship.identity_announcement:
                height = _relationship_verify_height(block)
                if height < CHAIN.KEL_BRANCH_IDENTITY_FORK:
                    raise InvalidTransactionException(
                        f"Branch identity_announcement not allowed before fork height "
                        f"{CHAIN.KEL_BRANCH_IDENTITY_FORK}"
                    )
        elif isinstance(
            self.relationship, TokenOperation
        ):  # pragma: no cover - integration
            from yadacoin.core.tokenoperation import validate_token_relationship

            validate_token_relationship(
                self.relationship, self.version, _relationship_verify_height(block)
            )
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, ContentTakedownAnnouncement):
            relationship = self.relationship.to_string()
            if not check_content_takedown:
                raise InvalidTransactionException(
                    f"Content takedown transactions not allowed before fork height {CHAIN.CONTENT_TAKEDOWN_FORK}"
                )
            if self.fee < MINIMUM_TAKEDOWN_FEE:
                raise InvalidTransactionException(
                    f"Content takedown transaction fee must be at least {MINIMUM_TAKEDOWN_FEE}"
                )
        elif isinstance(self.relationship, FileAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, SecretAnnouncement):
            relationship = self.relationship.to_string()
            if (
                _relationship_verify_height(block)
                < CHAIN.SECRET_ANNOUNCEMENT_FORK
            ):
                raise InvalidTransactionException(
                    f"Secret announcement transactions not allowed before fork "
                    f"height {CHAIN.SECRET_ANNOUNCEMENT_FORK}"
                )
        elif isinstance(self.relationship, CredentialAnnouncement):
            relationship = self.relationship.to_string()
            height = _relationship_verify_height(block)
            if self.relationship.version == 2:
                if (
                    height < CHAIN.CREDENTIAL_CLAIMS_FORK
                ):  # pragma: no cover - integration
                    raise InvalidTransactionException(
                        f"Credential announcement transactions not allowed before "
                        f"fork height {CHAIN.CREDENTIAL_CLAIMS_FORK}"
                    )
            else:
                if height >= CHAIN.CREDENTIAL_CLAIMS_FORK:
                    raise InvalidTransactionException(
                        f"V1 credential announcements are sunset at fork height "
                        f"{CHAIN.CREDENTIAL_CLAIMS_FORK}"
                    )
                if not check_credential_announcement:
                    check_credential_announcement = (
                        height >= CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK
                    )
                if not check_credential_announcement:
                    raise InvalidTransactionException(
                        f"Credential announcement transactions not allowed before "
                        f"fork height {CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK}"
                    )
            await self.assert_unique_credential_issuance(
                block_index=block.index if block is not None else None,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
                use_mempool=mempool,
                now=Transaction._verify_time(block),
            )
            if self.relationship.version == 2:
                await self.assert_claim_reference(
                    block_index=block.index if block is not None else None,
                    extra_blocks=extra_blocks,
                    batch_txns=batch_txns,
                )
        elif isinstance(self.relationship, ClaimAnnouncement):
            relationship = self.relationship.to_string()
            if _relationship_verify_height(block) < CHAIN.CREDENTIAL_CLAIMS_FORK:
                raise InvalidTransactionException(
                    f"Claim announcement transactions not allowed before fork "
                    f"height {CHAIN.CREDENTIAL_CLAIMS_FORK}"
                )
            await self.assert_unique_claim(
                block_index=block.index if block is not None else None,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
            )
            await self.assert_delegate_references(
                block_index=block.index if block is not None else None,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
            )
        elif isinstance(self.relationship, RevocationAnnouncement):
            relationship = self.relationship.to_string()
            if _relationship_verify_height(block) < CHAIN.CREDENTIAL_CLAIMS_FORK:
                raise InvalidTransactionException(
                    f"Revocation announcement transactions not allowed before fork "
                    f"height {CHAIN.CREDENTIAL_CLAIMS_FORK}"
                )
            await self.assert_revocation_issuer(
                block_index=block.index if block is not None else None,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
            )
        elif isinstance(
            self.relationship, (RecoveryAnnouncement, RecoveryProof, RecoveryTransition)
        ):
            # Location-recovery announcements / recovers-inception proofs are
            # validated structurally by the KEL pipeline (see
            # KeyEvent.verify_recovery_inception); here we just normalise the
            # relationship to its hash preimage so the size guard below works.
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, CredentialReceipt):
            relationship = self.relationship.to_string()

        if len(relationship) > TransactionConsts.RELATIONSHIP_MAX_SIZE.value:
            raise MaxRelationshipSizeExceeded(
                f"Relationship field cannot be greater than {TransactionConsts.RELATIONSHIP_MAX_SIZE.value} bytes"
            )
        # verify spend
        total_input = 0
        self._identity_root = None
        self._identity_view = None
        if tree_rules and self.inputs:
            from yadacoin.core.keyeventlog import (
                IdentityChainView,
                address_is_owned_by_identity,
                public_key_address,
                resolve_authorized_identity,
            )

            _identity_block_index = _pq_gate_height if block is not None else None
            _identity_use_mempool = bool(mempool and block is None)
            _batch_source = batch_txns if batch_txns is not None else ()
            _view_key = (
                _identity_block_index,
                _identity_use_mempool,
                id(_batch_source),
                len(_batch_source) if hasattr(_batch_source, "__len__") else 0,
                tuple(
                    getattr(b, "index", None)
                    for b in (self.extra_blocks or ())
                ),
            )
            self._identity_view = None
            if block is not None:
                _block_views = getattr(block, "_identity_views", None)
                if isinstance(_block_views, dict):
                    self._identity_view = _block_views.get(_view_key)
            if self._identity_view is None:
                self._identity_view = IdentityChainView(
                    block_index=_identity_block_index,
                    batch_txns=batch_txns if block is not None else None,
                    extra_blocks=self.extra_blocks,
                    use_mempool=_identity_use_mempool,
                )
                if block is not None:
                    _cache_identity_view(block, _view_key, self._identity_view)
            _needs_kel_identity = bool(
                self.are_kel_fields_populated()
                or getattr(self, "prev_public_key_hash", None)
            ) and not self.is_plain_precommitted_v8()
            identity = (
                await resolve_authorized_identity(
                    self, view=self._identity_view, use_mempool=_identity_use_mempool
                )
                if _needs_kel_identity
                else None
            )
            if _needs_kel_identity and identity is None:
                raise InvalidTransactionException(
                    "Signing identity is not provable from the ledger "
                    "(revoked branch or unlinked signing key)"
                )
            if identity is not None:
                self._identity_root = identity["root"]
            else:
                self._identity_root = address
        if self.inputs and (tree_rules or check_input_spent or mempool):
            if await self.config.BU.is_input_spent(
                input_ids,
                self.public_key,
                inc_mempool=mempool and block is None,
                from_index=block.index if block is not None else None,
                extra_blocks=self.extra_blocks or None,
                spender_inception=getattr(self, "inception_public_key_hash", None),
                exclude_txn_id=self.transaction_signature,
                batch_txns=batch_txns,
                identity_root=self._identity_root if tree_rules else None,
            ):
                raise InvalidTransactionException("Input already spent")

        # Historical blocks used inception tags rather than a signer path.
        kel_log_spend = False
        if self.inputs and not tree_rules:
            if getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION:
                kel_log_spend = True
            elif self.are_kel_fields_populated():
                kel_log_spend = await self.get_kel_cross_key_auth(
                    address,
                    block=block,
                    mempool=mempool,
                    batch_txns=batch_txns,
                    extra_blocks=extra_blocks or getattr(self, "extra_blocks", None),
                )

        async for txn in self.get_inputs(self.inputs):
            if tree_rules:
                # An attached wallet parent is not proof of inclusion. Only a
                # sibling, an earlier candidate block or the common chain funds us.
                txn_input = None
                if block is not None:
                    txn_input = next(
                        (t for t in batch_txns or () if t.transaction_signature == txn.id),
                        None,
                    )
                if txn_input is None and block is not None:
                    txn_input = await self.find_in_extra_blocks(txn, block.index)
                if txn_input is None:
                    txn_input = await self.config.BU.get_transaction_by_id(
                        txn.id,
                        instance=True,
                        before_index=block.index if block is not None else None,
                        extra_blocks=self.extra_blocks,
                    )
                txn.input_txn = txn_input
            else:
                txn_input = txn.input_txn
                if not txn_input:
                    input_txn = await self.config.BU.get_transaction_by_id(txn.id)
                    if input_txn:
                        txn_input = Transaction.from_dict(input_txn)
                if not txn_input and self.extra_blocks:
                    txn_input = await self.find_in_extra_blocks(txn)
            if not txn_input or (tree_rules and txn_input.transaction_signature != txn.id):
                raise MissingInputTransactionException(
                    "Input not found on blockchain: {}".format(txn.id)
                )

            found = False
            for output in txn_input.outputs:
                out_to = str(output.to)
                if tree_rules:
                    if out_to == address or await address_is_owned_by_identity(
                        out_to, self._identity_root, self._identity_view
                    ):
                        credit = amount_units(output.value, historical=True)
                        total_input += credit
                        found = found or credit > 0
                    continue
                owned = await self._output_owned_by_kel_spender(
                    out_to,
                    address,
                    kel_log_spend,
                    extra_blocks=extra_blocks or getattr(self, "extra_blocks", None),
                    batch_txns=batch_txns,
                    block=block,
                )
                if not owned and kel_log_spend:
                    # Same-block / tagged parent coinbase: pool self-out is
                    # prerotated_key_hash; MN outs stay foreign.
                    parent_inc = getattr(txn_input, "inception_public_key_hash", None)
                    my_inc = getattr(self, "inception_public_key_hash", None)
                    pre = getattr(txn_input, "prerotated_key_hash", None) or ""
                    if (
                        parent_inc
                        and my_inc
                        and parent_inc == my_inc
                        and pre
                        and out_to == pre
                    ):
                        owned = True
                if owned:
                    found = True
                    total_input += float(output.value)

            if not found:
                raise InvalidTransactionException(
                    "using inputs from a transaction where you were not one of the recipients."
                )
        if block is not None and (tree_rules or not self.coinbase):
            from yadacoin.core.block import Block

            self.coinbase = Block.is_coinbase(block, self)
        if tree_rules:
            _verify_tree_value_conservation(
                self, block, total_input, output_units, fee_units
            )
            return
        if self.coinbase:
            return
        # Only skip input/output balance validation for contract-generated
        # transactions before the smart-contract removal fork.  After that
        # fork, contract_generated transactions are rejected at the block
        # level, so reaching this branch with a post-fork index would
        # indicate a logic error.  Keeping the guard prevents the bypass
        # from being abused after smart contracts have been disabled.
        if block is not None:
            current_index = block.index
        else:
            latest = getattr(self.config, "LatestBlock", None)
            current_index = latest.block.index if latest and latest.block else 0
        if (
            self.miner_signature
            and await self.contract_generated
            and current_index < CHAIN.SMART_CONTRACT_REMOVAL_FORK
        ):
            return

        total_output = 0
        for txn in self.outputs:
            if float(txn.value) < 0:
                raise InvalidTransactionException("Output value cannot be negative")
            total_output += float(txn.value)
        if check_masternode_fee:
            total = float(total_output) + float(self.fee) + float(self.masternode_fee)
            if not equal(total_input, total):
                raise TotalValueMismatchException(
                    "inputs and outputs sum must match %s, %s, %s, %s, %s"
                    % (
                        total_input,
                        float(total_output),
                        float(self.fee),
                        float(self.masternode_fee),
                        total,
                    )
                )
        else:
            total = float(total_output) + float(self.fee)
            if not equal(total_input, total):
                raise TotalValueMismatchException(
                    "inputs and outputs sum must match %s, %s, %s, %s"
                    % (
                        total_input,
                        float(total_output),
                        float(self.fee),
                        total,
                    )
                )

    async def generate_hash(self):
        from yadacoin.contracts.base import Contract

        if not isinstance(self.public_key, str) or not self.public_key:
            raise InvalidTransactionException("transaction is missing public_key")

        inputs_concat = await self.get_input_hashes()
        outputs_concat = self.get_output_hashes()
        if isinstance(self.relationship, Contract):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, NodeAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, IdentityAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, RotationAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, BranchAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, AgentAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, ContentTakedownAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, TokenOperation):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, FileAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, SecretAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, CredentialAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, RevocationAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, ClaimAnnouncement):
            relationship = self.relationship.to_string()
        elif isinstance(
            self.relationship, (RecoveryAnnouncement, RecoveryProof, RecoveryTransition)
        ):
            relationship = self.relationship.to_string()
        elif isinstance(self.relationship, CredentialReceipt):
            relationship = self.relationship.to_string()
        else:
            relationship = self.relationship
        if self.version == CHAIN.MULTI_ROTATION_TXN_VERSION:
            if relationship:
                relationship_hash = hashlib.sha256(relationship.encode()).digest().hex()
                if relationship_hash != self.relationship_hash:
                    raise InvalidRelationshipHashException()
            else:
                relationship_hash = self.relationship_hash
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship_hash
                        + "{0:.8f}".format(self.fee)
                        + "{0:.8f}".format(self.masternode_fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                        + self.prerotated_key_hash
                        + self.twice_prerotated_key_hash
                        + self.public_key_hash
                        + self.prev_public_key_hash
                        + self.confirming_prev_public_key_hash
                        + self.confirming_public_key_hash
                        + self.confirming_prerotated_key_hash
                        + self.confirming_twice_prerotated_key_hash
                        + self.confirming_public_key
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 7:
            if relationship:
                relationship_hash = hashlib.sha256(relationship.encode()).digest().hex()
                if relationship_hash != self.relationship_hash:
                    raise InvalidRelationshipHashException()
            else:
                relationship_hash = self.relationship_hash
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship_hash
                        + "{0:.8f}".format(self.fee)
                        + "{0:.8f}".format(self.masternode_fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                        + self.prerotated_key_hash
                        + self.twice_prerotated_key_hash
                        + self.public_key_hash
                        + self.prev_public_key_hash
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 6:
            if relationship:
                relationship_hash = hashlib.sha256(relationship.encode()).digest().hex()
                if relationship_hash != self.relationship_hash:
                    raise InvalidRelationshipHashException()
            else:
                relationship_hash = self.relationship_hash
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship_hash
                        + "{0:.8f}".format(self.fee)
                        + "{0:.8f}".format(self.masternode_fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                        + self.prerotated_key_hash
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 5:
            if relationship:
                relationship_hash = hashlib.sha256(relationship.encode()).digest().hex()
                if relationship_hash != self.relationship_hash:
                    raise InvalidRelationshipHashException()
            else:
                relationship_hash = self.relationship_hash
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship_hash
                        + "{0:.8f}".format(self.fee)
                        + "{0:.8f}".format(self.masternode_fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 4:
            if relationship:
                relationship_hash = hashlib.sha256(relationship.encode()).digest().hex()
                if relationship_hash != self.relationship_hash:
                    raise InvalidRelationshipHashException()
            else:
                relationship_hash = self.relationship_hash
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship_hash
                        + "{0:.8f}".format(self.fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 3:
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship
                        + "{0:.8f}".format(self.fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                        + str(self.version)
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        elif self.version == 2:
            hashout = (
                hashlib.sha256(
                    (
                        self.public_key
                        + str(self.time)
                        + self.dh_public_key
                        + self.rid
                        + relationship
                        + "{0:.8f}".format(self.fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        else:
            hashout = (
                hashlib.sha256(
                    (
                        self.dh_public_key
                        + self.rid
                        + self.relationship
                        + "{0:.8f}".format(self.fee)
                        + self.requester_rid
                        + self.requested_rid
                        + inputs_concat
                        + outputs_concat
                    ).encode("utf-8")
                )
                .digest()
                .hex()
            )
        return hashout

    async def get_input_hashes(self):
        return "".join(
            sorted(
                [x.id async for x in self.get_inputs(self.inputs)],
                key=lambda v: v.lower(),
            )
        )

    async def find_in_extra_blocks(self, txn_input, before_index=None):
        for block in self.extra_blocks:
            if before_index is not None and block.index >= before_index:
                continue
            for xtxn in block.transactions:
                if xtxn.transaction_signature == txn_input.id:
                    return xtxn

    def get_output_hashes(self):
        outputs_sorted = sorted(
            [x.to_dict() for x in self.outputs], key=lambda x: x["to"].lower()
        )
        return "".join([x["to"] + "{0:.8f}".format(x["value"]) for x in outputs_sorted])

    async def recover_missing_transaction(self, txn_id, exclude_ids=[]):
        return False

    def are_kel_fields_populated(self):
        if self.rotations:
            return True

        if self.twice_prerotated_key_hash:
            return True

        if self.prerotated_key_hash:
            return True

        if self.public_key_hash:
            return True

        if self.prev_public_key_hash:
            return True
        return False

    def is_plain_precommitted_v8(self):
        """True for a v8 coinbase/plain spend carrying root precommitments.

        V8 transactions always commit their next two PQ keys, but a coinbase or
        ordinary spend does not advance/log a KEL event: it has no
        ``prev_public_key_hash`` and no confirming half.  Those transactions
        must not occupy a KEL slot or be rejected as duplicate inceptions.
        """
        if getattr(self, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION:
            return False
        if not (getattr(self, "coinbase", False) or getattr(self, "inputs", None)):
            return False
        if not self.are_kel_fields_populated():
            return False
        if self.prev_public_key_hash or self.confirming_public_key_hash:
            return False
        return bool(
            self.public_key_hash
            and self.prerotated_key_hash
            and self.twice_prerotated_key_hash
        )

    def is_multi_rotation(self):
        """True for a version 8 transaction carrying a rotations array."""
        return self.version == CHAIN.MULTI_ROTATION_TXN_VERSION and bool(self.rotations)

    def kel_rotation_slots(self):
        """Ordered ``(prev_public_key_hash, public_key_hash)`` slots this txn fills.

        A legacy rotation fills exactly one slot.  A version 8 rotation fills
        one slot per element: element 0 links from the transaction's
        ``prev_public_key_hash``, every later element links from the previous
        element's revealed key hash.
        """
        if not self.rotations:
            return [(self.prev_public_key_hash or "", self.public_key_hash or "")]
        slots = []
        previous = self.prev_public_key_hash or ""
        for element in self.rotations:
            element_prev = element.prev_public_key_hash or previous
            slots.append((element_prev, element.public_key_hash))
            previous = element.public_key_hash
        return slots

    def validate_rotations_structure(self):
        """Structural validation of the rotations array.  Raises ValueError."""
        validate_rotations(
            self.rotations,
            max_rotations=CHAIN.MAX_ROTATIONS_PER_TXN,
            reveals_keys=True,
            min_rotations=1,
        )
        if self.rotations:
            first = self.rotations[0]
            mismatched = [
                field
                for field in KELRotationElement.SERIALIZED_FIELDS
                if getattr(self, field, "") != getattr(first, field, "")
            ]
            if mismatched:
                raise ValueError(
                    "rotations[0] must mirror the transaction-level KEL fields: "
                    + ", ".join(mismatched)
                )
            if self.public_key and first.public_key != self.public_key:
                raise ValueError(
                    "rotations[0].public_key must match the transaction signer"
                )
            if not self.public_key and not first.public_key:  # pragma: no cover
                raise ValueError("transaction signer public_key is required")
        return True

    def verify_rotation_signatures(self, hash_value=None):
        """Check every post-first rotation element's signature over the txn hash.

        Element 0 is covered by the transaction's own signature, so only
        elements after 0 need their own reveal.  Raises
        InvalidTransactionSignatureException.
        """
        message = (hash_value if hash_value is not None else self.hash).encode("utf-8")
        for index, element in enumerate(self.rotations or []):
            if index == 0:
                continue
            if not element.signature or not element.public_key:
                raise InvalidTransactionSignatureException(
                    f"rotation[{index}] is missing its public_key or signature"
                )
            try:
                public_key_bytes = bytes.fromhex(element.public_key)
            except (TypeError, ValueError):
                raise InvalidTransactionSignatureException(
                    f"rotation[{index}] has an invalid public key"
                )
            if (
                getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION
                and len(public_key_bytes) == 1952
            ):
                from yadacoin.core import pqcrypto as _pqc

                if not _pqc.mldsa_verify(element.signature, message, public_key_bytes):
                    raise InvalidTransactionSignatureException(
                        f"rotation[{index}] ML-DSA signature did not verify"
                    )
                continue  # pragma: no cover - Python 3.9 line table
            if not self._verify_detached_signature(
                element.signature, message, element.public_key
            ):
                raise InvalidTransactionSignatureException(
                    f"rotation[{index}] signature did not verify"
                )
        return True

    @staticmethod
    def _verify_detached_signature(signature, message, public_key_hex):
        """Base64 DER / raw signature check, mirroring verify_signature's tiers."""
        try:
            signature_bytes = base64.b64decode(signature)
            public_key_bytes = bytes.fromhex(public_key_hex)
        except Exception:
            return False
        try:
            if verify_signature(signature_bytes, message, public_key_bytes):
                return True
        except Exception:
            pass
        try:
            vk = VerifyingKey.from_string(public_key_bytes, curve=SECP256k1)
            return bool(
                vk.verify(
                    signature_bytes, message, hashlib.sha256, sigdecode=sigdecode_der
                )
            )
        except Exception:
            return False

    def expand_multi_rotation_events(self):
        """Split a version 8 txn into legacy-shaped key event transactions.

        Returns ``[unconfirmed_txn, confirming_txn, ...]`` where each element
        carries the single-rotation scalar fields, so the existing
        ``KeyEvent`` / ``KeyEventLog`` verification paths can be reused
        verbatim.  Only the first half carries inputs and outputs — later
        halves are key reveals.  This is a verification aid, not a storage
        shape: the fused transaction stays one transaction on chain.
        """
        if not self.rotations:
            return []
        halves = []
        previous_key_hash = self.prev_public_key_hash or ""
        for index, element in enumerate(self.rotations):
            txn = Transaction.from_dict(self.to_dict())
            txn.rotations = []
            txn.version = 7
            txn.coinbase = bool(getattr(self, "coinbase", False))
            txn.template_kel = bool(getattr(self, "template_kel", False))
            txn.public_key_hash = element.public_key_hash
            txn.prerotated_key_hash = element.prerotated_key_hash
            txn.twice_prerotated_key_hash = element.twice_prerotated_key_hash
            txn.prev_public_key_hash = previous_key_hash
            txn.counter = (
                (int(self.counter) + index)
                if getattr(self, "counter", None) is not None
                else None
            )
            txn._synthesized_from_rotation = True
            txn._rotation_index = index
            if not index and element.public_key:
                txn.public_key = element.public_key
            if index:
                # Confirming half: the revealed key signs this step, and a
                # confirming event carries no value of its own.
                txn.public_key = element.public_key
                txn.transaction_signature = element.signature
                txn.inputs = []
                txn.outputs = []
                txn.relationship = ""
                txn.relationship_hash = ""
                txn.fee = 0.0
                txn.masternode_fee = 0.0
            halves.append(txn)
            previous_key_hash = element.public_key_hash
        for index, half in enumerate(halves):
            half._rotation_siblings = halves
        return halves

    async def assert_unique_inception(
        self,
        block_index=None,
        batch_txns=None,
        extra_blocks=None,
        use_mempool=True,
    ):
        """Reject a second inception for this public_key_hash / inception tag.

        An inception has empty ``prev_public_key_hash`` (non-recovery).  Once any
        on-chain (or same-batch) KEL entry exists for the same
        ``public_key_hash`` — or tags this address as
        ``inception_public_key_hash`` — a further inception is refused, even if
        the transaction id differs.
        """
        if not self.are_kel_fields_populated():
            return
        if self.is_plain_precommitted_v8():
            return
        # Recovery / rotation entries carry prev; only bare inceptions.
        if self.prev_public_key_hash:
            return
        # A spend from an already-incepted key also has empty prev. It is not
        # a second inception.
        if self.inputs:
            return
        from yadacoin.core.recoveryannouncement import RecoveryProof, RecoveryTransition

        if isinstance(self.relationship, (RecoveryProof, RecoveryTransition)):
            return

        pkh = getattr(self, "public_key_hash", None) or ""
        if not pkh:
            return

        my_sig = self.transaction_signature or ""
        inception_tag = getattr(self, "inception_public_key_hash", None) or pkh

        def _other_inception(txn):
            if not txn or getattr(txn, "transaction_signature", None) == my_sig:
                return False
            if not getattr(txn, "are_kel_fields_populated", lambda: False)():
                return False
            if getattr(txn, "prev_public_key_hash", None):
                return False
            t_pkh = getattr(txn, "public_key_hash", None) or ""
            t_inc = getattr(txn, "inception_public_key_hash", None) or ""
            return t_pkh == pkh or t_inc == inception_tag or t_pkh == inception_tag

        for txn in batch_txns or []:
            if _other_inception(txn):
                raise InvalidTransactionException(
                    f"Duplicate KEL inception for public_key_hash={pkh}: "
                    f"another inception is present in the same block/batch"
                )

        fork_indices = set()
        for eb in extra_blocks or []:
            eb_idx = getattr(eb, "index", None)
            if eb_idx is not None:
                fork_indices.add(int(eb_idx))
            if block_index is not None and eb_idx is not None and eb_idx >= block_index:
                continue
            for txn in getattr(eb, "transactions", None) or []:
                if _other_inception(txn):
                    raise InvalidTransactionException(
                        f"Duplicate KEL inception for public_key_hash={pkh}: "
                        f"already present in candidate chain"
                    )

        # On-chain: any prior entry with this public_key_hash, or any entry that
        # tags this address as the KEL inception. Heights covered by
        # extra_blocks are replaced by the inbound fork view and must not
        # count as an existing KEL.
        match = {
            "$or": [
                *mongo_field_clauses("transactions", "public_key_hash", pkh),
                {"transactions.inception_public_key_hash": inception_tag},
                {"transactions.inception_public_key_hash": pkh},
            ]
        }
        if block_index is not None:
            match["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            match, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            idx = doc.get("index")
            if idx is not None and int(idx) in fork_indices:
                continue
            raise InvalidTransactionException(
                f"Duplicate KEL inception for public_key_hash={pkh}: "
                f"KEL already exists on-chain (block {doc.get('index')})"
            )

        # Mempool: another pending inception for the same pkh (not us).
        # Skip during block validation — mempool state is irrelevant once a
        # txn is in a candidate/confirmed block (mirrors use_mempool elsewhere).
        if not use_mempool:
            return
        mem_q = {
            "$and": [
                {
                    "$or": [
                        *mongo_field_clauses("", "public_key_hash", pkh),
                        {"inception_public_key_hash": inception_tag},
                        {"inception_public_key_hash": pkh},
                    ]
                },
                {
                    "$or": [
                        {"prev_public_key_hash": {"$in": [None, ""]}},
                        {
                            "rotations": {
                                "$elemMatch": {
                                    "prev_public_key_hash": {"$in": [None, ""]}
                                }
                            }
                        },
                    ]
                },
            ]
        }
        if my_sig:
            mem_q["$and"].append({"id": {"$ne": my_sig}})
        mem = await self.config.mongo.async_db.miner_transactions.find_one(mem_q)
        if mem:
            raise InvalidTransactionException(
                f"Duplicate KEL inception for public_key_hash={pkh}: "
                f"another inception is already in the mempool"
            )

    @staticmethod
    def _credential_issuance_combo(rel):
        """(claim, subject) or None. The issuer is the transaction signer."""
        if isinstance(rel, CredentialAnnouncement):
            claim = rel.claim
            subject = rel.subject_username_signature
        elif isinstance(rel, dict):
            inner = rel.get(CredentialAnnouncement.RELATIONSHIP_KEY, rel)
            if not isinstance(inner, dict):
                return None
            claim = inner.get("claim") or ""
            subject = inner.get("subject_username_signature") or ""
        else:
            return None
        if not claim or not subject:
            return None
        return (claim, subject)

    async def _issuer_identity_tag(self, public_key):
        """Stable identity tag for a signer: its KEL inception, else its address."""
        public_key = public_key if isinstance(public_key, str) else ""
        cache = getattr(self, "_issuer_tag_cache", None)
        if cache is None:
            cache = {}
            self._issuer_tag_cache = cache
        if public_key in cache:
            return cache[public_key]
        tag = ""
        if public_key:
            try:
                from yadacoin.core.keyeventlog import KeyEventLog

                inception = await KeyEventLog.get_inception(
                    public_key=public_key, onchain_only=True
                )
                tag = KeyEventLog._inception_tag(inception) or ""
            except Exception:
                tag = ""
            if not tag:
                try:
                    tag = str(
                        P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key))
                    )
                except Exception:
                    tag = public_key
        cache[public_key] = tag
        return tag

    @staticmethod
    def _verify_time(block):
        value = getattr(block, "time", None) if block is not None else None
        try:
            return int(value)
        except (TypeError, ValueError):
            return int(time.time())

    @staticmethod
    def _credential_expiry(rel):
        if isinstance(rel, CredentialAnnouncement):
            value = rel.expires
        elif isinstance(rel, dict):
            inner = rel.get(CredentialAnnouncement.RELATIONSHIP_KEY, rel)
            value = inner.get("expires") if isinstance(inner, dict) else None
        else:
            return None
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @staticmethod
    def _credential_expired(rel, now):
        expiry = Transaction._credential_expiry(rel)
        return expiry is not None and expiry <= now

    @staticmethod
    def _txn_public_key(txn):
        if isinstance(txn, dict):
            value = txn.get("public_key")
        else:
            value = getattr(txn, "public_key", "")
        return value if isinstance(value, str) else ""

    @staticmethod
    def _txn_signature_of(txn):
        if isinstance(txn, dict):
            return txn.get("id") or txn.get("transaction_signature") or ""
        return getattr(txn, "transaction_signature", "") or ""

    async def assert_unique_credential_issuance(
        self,
        block_index=None,
        batch_txns=None,
        extra_blocks=None,
        use_mempool=True,
        now=None,
    ):
        """An issuer may issue a given claim to a recipient once, unless the
        previous issuance was revoked or expired. A credential issued after a
        revocation or expiry takes precedence over it; older withdrawn grants
        never block a re-issue.

        The issuer is the transaction signer, identified by its KEL inception.
        """
        now = int(now if now is not None else time.time())
        combo = Transaction._credential_issuance_combo(self.relationship)
        if not combo:
            return
        claim, subject = combo
        my_sig = self.transaction_signature or ""
        missing = object()
        my_issuer = missing

        def _other_same(txn):
            if not txn:
                return False
            if Transaction._txn_signature_of(txn) == my_sig:
                return False
            relationship = (
                txn.get("relationship")
                if isinstance(txn, dict)
                else getattr(txn, "relationship", None)
            )
            return Transaction._credential_issuance_combo(relationship) == combo

        async def _same_issuer(txn):
            nonlocal my_issuer
            if my_issuer is missing:
                my_issuer = await Transaction._issuer_identity_tag(
                    self, getattr(self, "public_key", "")
                )
            other = await Transaction._issuer_identity_tag(
                self, Transaction._txn_public_key(txn)
            )
            return other == my_issuer

        for txn in batch_txns or []:
            if _other_same(txn) and await _same_issuer(txn):
                raise InvalidTransactionException(
                    "Duplicate credential issuance: this issuer already issued "
                    f"{claim!r} to this recipient in the same block/batch"
                )

        fork_indices = set()
        for eb in extra_blocks or []:
            eb_idx = getattr(eb, "index", None)
            if eb_idx is not None:
                fork_indices.add(int(eb_idx))
        for eb in extra_blocks or []:
            eb_idx = getattr(eb, "index", None)
            if block_index is not None and eb_idx is not None and eb_idx >= block_index:
                continue
            for txn in getattr(eb, "transactions", None) or []:
                if not _other_same(txn) or not await _same_issuer(txn):
                    continue  # pragma: no cover - Python 3.9 line table
                prior_id = Transaction._txn_reference_id(txn)
                if prior_id and await Transaction._grant_is_revoked(
                    self,
                    prior_id,
                    block_index=block_index,
                    extra_blocks=extra_blocks,
                    fork_indices=fork_indices,
                ):
                    continue
                relationship = (
                    txn.get("relationship")
                    if isinstance(txn, dict)
                    else getattr(txn, "relationship", None)
                )
                if Transaction._credential_expired(relationship, now):
                    continue
                raise InvalidTransactionException(
                    "Duplicate credential issuance: this issuer already issued "
                    f"{claim!r} to this recipient in the candidate chain"
                )

        match = {
            "transactions.relationship.credential.claim": claim,
            "transactions.relationship.credential.subject_username_signature": subject,
        }
        if block_index is not None:
            match["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            match, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            idx = doc.get("index")
            if idx is not None and int(idx) in fork_indices:
                continue
            for stored in doc.get("transactions") or []:
                if not _other_same(stored) or not await _same_issuer(stored):
                    continue  # pragma: no cover - Python 3.9 line table
                prior_id = stored.get("id")
                if prior_id and await Transaction._grant_is_revoked(
                    self,
                    prior_id,
                    block_index=block_index,
                    extra_blocks=extra_blocks,
                    fork_indices=fork_indices,
                ):
                    continue
                if Transaction._credential_expired(stored.get("relationship"), now):
                    continue
                raise InvalidTransactionException(
                    "Duplicate credential issuance: this issuer already issued "
                    f"{claim!r} to this recipient on-chain "
                    f"(block {doc.get('index')})"
                )

        if not use_mempool:
            return
        mem_q = {
            "relationship.credential.claim": claim,
            "relationship.credential.subject_username_signature": subject,
        }
        if my_sig:
            mem_q["id"] = {"$ne": my_sig}
        mem = await self.config.mongo.async_db.miner_transactions.find_one(mem_q)
        if mem and await _same_issuer(mem):
            raise InvalidTransactionException(
                "Duplicate credential issuance: this issuer already issued "
                f"{claim!r} to this recipient in the mempool"
            )

    @staticmethod
    def _revocation_grant_id(txn):
        if isinstance(txn, dict):
            relationship = txn.get("relationship")
        else:
            relationship = getattr(txn, "relationship", None)
        if isinstance(relationship, RevocationAnnouncement):
            return relationship.grant_transaction_id
        if isinstance(relationship, dict):
            inner = relationship.get(RevocationAnnouncement.RELATIONSHIP_KEY)
            if isinstance(inner, dict):
                return inner.get("grant_transaction_id")
        return None

    async def _grant_is_revoked(
        self, grant_id, block_index=None, extra_blocks=None, fork_indices=None
    ):
        """True when a revocation naming this grant is confirmed before this block
        (or lives in the candidate chain below it)."""
        query = {"transactions.relationship.revocation.grant_transaction_id": grant_id}
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            idx = doc.get("index")
            if idx is not None and fork_indices and int(idx) in fork_indices:
                continue
            for stored in doc.get("transactions") or []:
                if Transaction._revocation_grant_id(stored) == grant_id:
                    return True
        for extra_block in Transaction._extra_blocks_before(extra_blocks, block_index):
            for txn in getattr(extra_block, "transactions", None) or []:
                if Transaction._revocation_grant_id(txn) == grant_id:
                    return True
        return False

    @staticmethod
    def _extra_blocks_before(extra_blocks, block_index):
        for extra_block in extra_blocks or []:
            extra_index = getattr(extra_block, "index", None)
            if (
                block_index is not None
                and extra_index is not None
                and int(extra_index) >= int(block_index)
            ):
                continue
            yield extra_block

    @staticmethod
    def _txn_reference_id(txn):
        if isinstance(txn, dict):
            return txn.get("id") or txn.get("transaction_signature")
        return getattr(txn, "transaction_signature", None)

    @staticmethod
    def _claim_id_of(txn):
        inner = Transaction._claim_announcement_of(txn)
        if isinstance(inner, ClaimAnnouncement):
            return inner.claim_id
        if isinstance(inner, dict):
            return inner.get("claim_id")
        return None

    @staticmethod
    def _claim_announcement_of(txn):
        relationship = (
            txn.get("relationship")
            if isinstance(txn, dict)
            else getattr(txn, "relationship", None)
        )
        if isinstance(relationship, ClaimAnnouncement):
            return relationship
        if isinstance(relationship, dict):
            inner = relationship.get(ClaimAnnouncement.RELATIONSHIP_KEY)
            if isinstance(inner, dict):
                return inner
        return None

    @staticmethod
    def _credential_announcement_of(txn):
        relationship = (
            txn.get("relationship")
            if isinstance(txn, dict)
            else getattr(txn, "relationship", None)
        )
        if isinstance(relationship, CredentialAnnouncement):
            return relationship
        if isinstance(relationship, dict):
            inner = relationship.get(CredentialAnnouncement.RELATIONSHIP_KEY)
            if isinstance(inner, dict):
                return inner
        return None

    async def _references_claim(
        self, reference, block_index=None, batch_txns=None, extra_blocks=None
    ):
        for txn in batch_txns or []:
            if (
                Transaction._txn_reference_id(txn) == reference
                and Transaction._claim_announcement_of(txn) is not None
            ):
                return True
        for extra_block in Transaction._extra_blocks_before(extra_blocks, block_index):
            for txn in getattr(extra_block, "transactions", None) or []:
                if (
                    Transaction._txn_reference_id(txn) == reference
                    and Transaction._claim_announcement_of(txn) is not None
                ):
                    return True
        query = {"transactions.id": reference}
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            for stored in doc.get("transactions") or []:
                if (
                    Transaction._txn_reference_id(stored) == reference
                    and Transaction._claim_announcement_of(stored) is not None
                ):
                    return True
        return False

    @staticmethod
    def _branch_announcement_of(txn):
        relationship = (
            txn.get("relationship")
            if isinstance(txn, dict)
            else getattr(txn, "relationship", None)
        )
        if isinstance(relationship, BranchAnnouncement):
            return relationship
        if isinstance(relationship, dict):
            inner = relationship.get(BranchAnnouncement.RELATIONSHIP_KEY)
            if isinstance(inner, dict) and inner.get("prerotated_key_hash"):
                return inner
        return None

    async def _find_referenced_transaction(
        self, reference, block_index=None, batch_txns=None, extra_blocks=None
    ):
        for txn in batch_txns or []:
            if Transaction._txn_reference_id(txn) == reference:
                return txn
        for extra_block in Transaction._extra_blocks_before(extra_blocks, block_index):
            for txn in getattr(extra_block, "transactions", None) or []:
                if Transaction._txn_reference_id(txn) == reference:
                    return txn
        query = {"transactions.id": reference}
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            for stored in doc.get("transactions") or []:
                if Transaction._txn_reference_id(stored) == reference:
                    return stored
        return None

    async def _find_grant(
        self, reference, block_index=None, batch_txns=None, extra_blocks=None
    ):
        for txn in batch_txns or []:
            if (
                Transaction._txn_reference_id(txn) == reference
                and Transaction._credential_announcement_of(txn) is not None
            ):
                return txn
        for extra_block in Transaction._extra_blocks_before(extra_blocks, block_index):
            for txn in getattr(extra_block, "transactions", None) or []:
                if (
                    Transaction._txn_reference_id(txn) == reference
                    and Transaction._credential_announcement_of(txn) is not None
                ):
                    return txn
        query = {"transactions.id": reference}
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            for stored in doc.get("transactions") or []:
                if (
                    Transaction._txn_reference_id(stored) == reference
                    and Transaction._credential_announcement_of(stored) is not None
                ):
                    return stored
        return None

    async def assert_unique_claim(
        self, block_index=None, batch_txns=None, extra_blocks=None
    ):
        """A publisher may define a claim ID and version only once."""
        claim = self.relationship
        claim_id = claim.claim_id
        version = claim.claim_version
        my_sig = self.transaction_signature or ""
        my_tag = await Transaction._issuer_identity_tag(
            self, getattr(self, "public_key", "")
        )

        async def _check(txn, where):
            inner = Transaction._claim_announcement_of(txn)
            if inner is None:  # pragma: no cover - integration
                return
            if isinstance(inner, ClaimAnnouncement):
                other_id, other_version = inner.claim_id, inner.claim_version
            else:
                other_id = inner.get("claim_id")
                other_version = inner.get("claim_version")
            if other_id != claim_id or other_version != version:
                return
            if Transaction._txn_signature_of(txn) == my_sig:
                return
            other_tag = await Transaction._issuer_identity_tag(
                self, Transaction._txn_public_key(txn)
            )
            if other_tag == my_tag:
                raise InvalidTransactionException(
                    f"Duplicate claim announcement: {claim_id!r} version {version} "
                    f"already published by this publisher {where}"
                )

        for txn in batch_txns or []:
            await _check(txn, "in the same block/batch")
        for (
            extra_block
        ) in Transaction._extra_blocks_before(  # pragma: no cover - integration
            extra_blocks, block_index
        ):
            for txn in getattr(extra_block, "transactions", None) or []:
                await _check(txn, "in the candidate chain")
        query = {
            "transactions.relationship.claim.claim_id": claim_id,
            "transactions.relationship.claim.claim_version": version,
        }
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            for stored in doc.get("transactions") or []:
                await _check(stored, f"on-chain (block {doc.get('index')})")

    async def assert_delegate_references(
        self, block_index=None, batch_txns=None, extra_blocks=None
    ):
        """Every delegated claim must resolve to a claim announcement."""
        for reference in self.relationship.delegates or []:
            if await self._references_claim(
                reference,
                block_index=block_index,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
            ):
                continue
            raise InvalidTransactionException(
                f"Delegated claim {reference!r} is not a claim announcement "
                "on-chain, in the same block, or in the candidate chain"
            )

    async def assert_revocation_issuer(
        self, block_index=None, batch_txns=None, extra_blocks=None
    ):
        """A revocation must be signed by the issuer's/same identity's KEL.

        References may name a credential grant (existing behaviour) or any
        branch announcement transaction (device/peer/livestream/nested).
        Main-KEL keys are never revoked this way: non-branch, non-grant
        references are rejected.
        """
        reference = self.relationship.grant_transaction_id
        grant = await self._find_grant(
            reference,
            block_index=block_index,
            batch_txns=batch_txns,
            extra_blocks=extra_blocks,
        )
        if grant is None:
            referenced = await self._find_referenced_transaction(
                reference,
                block_index=block_index,
                batch_txns=batch_txns,
                extra_blocks=extra_blocks,
            )
            if referenced is None:
                raise InvalidTransactionException(
                    f"Revocation reference {reference!r} is not a credential "
                    "announcement or branch announcement on-chain, in the same "
                    "block, or in the candidate chain"
                )
            if Transaction._branch_announcement_of(referenced) is None:
                raise InvalidTransactionException(
                    f"Revocation reference {reference!r} is neither a credential "
                    "grant nor a branch announcement"
                )
            branch_key = Transaction._txn_public_key(referenced)
            if not branch_key:
                raise InvalidTransactionException(
                    "Revocation branch announcement is missing its signing public key"
                )
            branch_tag = await Transaction._issuer_identity_tag(self, branch_key)
            my_tag = await Transaction._issuer_identity_tag(
                self, getattr(self, "public_key", "")
            )
            if not branch_tag or my_tag != branch_tag:
                raise InvalidTransactionException(
                    "Revocation must be signed by the same identity's KEL as the "
                    "branch announcement"
                )
            # Branch keys share the identity tag; revoking a branch must be
            # done by a main-KEL key, not by another (possibly compromised or
            # revoked) branch key.
            revoker_pub = str(getattr(self, "public_key", "") or "")
            try:
                revoker_address = str(
                    P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(revoker_pub))
                )
                from yadacoin.core.keyeventlog import KeyEventLog

                tree_docs = await KeyEventLog.get_branch_tree_docs(branch_tag)
                branch_addresses = KeyEventLog.branch_tree_addresses_from_docs(
                    tree_docs
                )
                if revoker_address in branch_addresses:
                    raise InvalidTransactionException(
                        "Revocation must be signed by the main identity KEL, not a "
                        "branch key"
                    )
            except InvalidTransactionException:
                raise
            except Exception:
                pass
            return
        grant_key = Transaction._txn_public_key(grant)
        if not grant_key:  # pragma: no cover - integration
            raise InvalidTransactionException(
                "Revocation grant is missing its signing public key"
            )
        grant_tag = await Transaction._issuer_identity_tag(self, grant_key)
        my_tag = await Transaction._issuer_identity_tag(
            self, getattr(self, "public_key", "")
        )
        if my_tag != grant_tag:
            raise InvalidTransactionException(
                "Revocation must be signed by the grant issuer"
            )

    async def assert_claim_reference(
        self, block_index=None, extra_blocks=None, batch_txns=None
    ):
        """A credential's claim_transaction_id must name a claim announcement for the
        same claim ID: confirmed earlier, in the same block/batch, or in a candidate
        fork block below ``block_index``."""
        reference = self.relationship.claim_transaction_id
        claim = self.relationship.claim
        for txn in batch_txns or []:
            if (
                Transaction._txn_reference_id(txn) == reference
                and Transaction._claim_id_of(txn) == claim
            ):
                return
        query = {"transactions.id": reference}
        if block_index is not None:
            query["index"] = {"$lt": int(block_index)}
        cursor = self.config.mongo.async_db.blocks.find(
            query, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            for stored in doc.get("transactions") or []:
                if self._txn_reference_id(stored) != reference:
                    continue
                if self._claim_id_of(stored) == claim:
                    return
        for extra_block in self._extra_blocks_before(extra_blocks, block_index):
            for stored in getattr(extra_block, "transactions", None) or []:
                if self._txn_reference_id(stored) != reference:
                    continue
                if self._claim_id_of(stored) == claim:
                    return
        raise InvalidTransactionException(  # pragma: no cover - integration
            f"Credential references claim transaction {reference!r}, which is not a "
            f"confirmed claim announcement for {claim!r}"
        )

    async def is_already_onchain(self, block_index=None, extra_blocks=None):
        """True if this KEL entry already exists on the effective chain.

        When verifying an inbound / fork batch, pass ``extra_blocks``. Heights
        covered by those blocks are replaced by the fork view and must not
        count as an existing on-chain key event.
        """
        config = Config()
        query = []
        if self.twice_prerotated_key_hash:
            query.extend(
                mongo_field_clauses(
                    "transactions",
                    "twice_prerotated_key_hash",
                    self.twice_prerotated_key_hash,
                )
            )

        if self.prerotated_key_hash:
            query.extend(
                mongo_field_clauses(
                    "transactions", "prerotated_key_hash", self.prerotated_key_hash
                )
            )

        if self.public_key_hash:
            query.extend(
                mongo_field_clauses(
                    "transactions", "public_key_hash", self.public_key_hash
                )
            )

        # For a recovers-inception, prev_public_key_hash points to the LOST
        # delegator KEL's tip — a completely different KEL.  Once any prior
        # recovery for that same delegator has been mined, this query would
        # return True and silently discard a valid second recovery attempt.
        # The single-use invariant is already enforced by
        # verify_recovery_inception(); exclude prev_public_key_hash here so
        # the transaction is not dropped before reaching that validation.
        is_recovers = isinstance(self.relationship, (RecoveryProof, RecoveryTransition))
        is_branch = False
        if self.prev_public_key_hash and not is_recovers:
            from yadacoin.core.keyeventlog import IdentityChainView, is_branch_link

            try:
                _parent = await IdentityChainView(
                    block_index=block_index, extra_blocks=extra_blocks
                ).find_by_pkh(self.prev_public_key_hash)
                is_branch = bool(
                    _parent is not None
                    and _parent.transaction_signature
                    != self.transaction_signature
                    and is_branch_link(_parent, self)
                )
            except Exception:
                is_branch = False
            if not is_branch:
                query.extend(
                    mongo_field_clauses(
                        "transactions",
                        "prev_public_key_hash",
                        self.prev_public_key_hash,
                    )
                )
        if not query:
            return False

        fork_indices = set()
        for eb in extra_blocks or []:
            idx = getattr(eb, "index", None)
            if idx is not None:
                fork_indices.add(int(idx))

        my_sig = getattr(self, "transaction_signature", None) or ""
        my_twice = getattr(self, "twice_prerotated_key_hash", None) or ""
        my_pre = getattr(self, "prerotated_key_hash", None) or ""
        my_pkh = getattr(self, "public_key_hash", None) or ""
        my_prev = (
            ""
            if is_recovers or is_branch
            else (getattr(self, "prev_public_key_hash", None) or "")
        )

        def _txn_matches(t):
            if not isinstance(t, dict):
                return False
            if my_sig and t.get("id") == my_sig:
                # Same entry re-validation is not a conflicting on-chain hit.
                return False
            t_twice = document_kel_field(t, "twice_prerotated_key_hash") or ""
            t_pre = document_kel_field(t, "prerotated_key_hash") or ""
            t_pkh = document_kel_field(t, "public_key_hash") or ""
            t_prev = document_kel_field(t, "prev_public_key_hash") or ""
            if my_twice and t_twice == my_twice:
                return True
            if my_pre and t_pre == my_pre:
                return True
            if my_pkh and t_pkh == my_pkh:
                return True
            if my_prev and t_prev == my_prev:
                return True
            return False

        match = {"$or": query}
        if block_index is not None:
            match["index"] = {"$lt": block_index}
        cursor = config.mongo.async_db.blocks.find(
            match, {"index": 1, "transactions": 1}
        )
        async for doc in cursor:
            idx = doc.get("index")
            if idx is not None and int(idx) in fork_indices:
                continue
            for t in doc.get("transactions") or []:
                if _txn_matches(t):
                    return True
        return False

    async def is_already_in_mempool(self):
        query = []
        if self.twice_prerotated_key_hash:
            query.extend(
                mongo_field_clauses(
                    "", "twice_prerotated_key_hash", self.twice_prerotated_key_hash
                )
            )

        if self.prerotated_key_hash:
            query.extend(
                mongo_field_clauses("", "prerotated_key_hash", self.prerotated_key_hash)
            )

        if self.public_key_hash:
            query.extend(
                mongo_field_clauses("", "public_key_hash", self.public_key_hash)
            )

        if self.prev_public_key_hash:
            is_recovers = isinstance(
                self.relationship, (RecoveryProof, RecoveryTransition)
            )
            if is_recovers:
                # For recovery transactions, walk the mempool recovery chain
                # starting from prev_public_key_hash to find the current chain
                # tip.  A second recovery is valid only when prev_public_key_hash
                # IS that tip (nothing in the mempool has consumed it yet).
                # If it is stale — because a prior mempool recovery already
                # advanced the chain — treat it as a duplicate so the caller
                # knows to chain from the tip's public_key_hash instead.
                chain_tip = self.prev_public_key_hash
                seen: set = set()
                while chain_tip not in seen:
                    seen.add(chain_tip)
                    successor_doc = (
                        await self.config.mongo.async_db.miner_transactions.find_one(
                            {
                                "$or": mongo_field_clauses(
                                    "", "prev_public_key_hash", chain_tip
                                )
                            }
                        )
                    )
                    if not successor_doc:
                        break  # nothing consumed chain_tip → it IS the current tip
                    successor_txn = Transaction.from_dict(successor_doc)
                    if not isinstance(
                        successor_txn.relationship, (RecoveryProof, RecoveryTransition)
                    ):
                        break  # non-recovery successor — stop walking
                    if not successor_txn.public_key_hash:
                        break
                    chain_tip = successor_txn.public_key_hash

                if chain_tip != self.prev_public_key_hash:
                    # prev_public_key_hash is stale; the mempool chain has already
                    # advanced to chain_tip.  A valid second recovery must use
                    # chain_tip as its prev_public_key_hash.
                    query.extend(
                        mongo_field_clauses(
                            "",
                            "prev_public_key_hash",
                            self.prev_public_key_hash,
                        )
                    )
                # else: prev_public_key_hash IS the current chain tip → valid chain
            else:
                query.extend(
                    mongo_field_clauses(
                        "", "prev_public_key_hash", self.prev_public_key_hash
                    )
                )

        if not query:
            return False
        result = await self.config.mongo.async_db.miner_transactions.find_one(
            {
                "$or": query,
            }
        )
        if result:
            return True
        return False

    async def _verify_multi_rotation(
        self, verify_hash, block, check_multi_rotation=None
    ):
        """Consensus rules for version 8 multi-rotation transactions.

        Enforced unconditionally whenever a transaction carries a rotations
        array, because a malformed one can never be mined.  Legacy
        unconfirmed + confirming pairs are unaffected: rejecting them is the
        second half of the fork, described in
        docs/kel_dual_rotation_v8.md, and is gated on CHAIN.KEL_MULTI_ROTATION_FORK
        so old-format transactions keep flowing until activation.

        ``check_multi_rotation`` mirrors the other ``check_*`` verify flags:
        callers thread the fork state at their height so this function does
        not have to re-derive it.  ``None`` falls back to the height-derived
        value, preserving the pre-flag behaviour.
        """
        if getattr(self, "version", None) != CHAIN.MULTI_ROTATION_TXN_VERSION:
            raise InvalidTransactionException(
                f"rotations array requires transaction version "
                f"{CHAIN.MULTI_ROTATION_TXN_VERSION}"
            )
        if check_multi_rotation is None:
            fork_active = CHAIN.multi_rotation_fork_active(
                _relationship_verify_height(block)
            )
        else:
            fork_active = bool(check_multi_rotation)
        if not fork_active:
            raise InvalidTransactionException(
                f"Multi-rotation transactions (version "
                f"{CHAIN.MULTI_ROTATION_TXN_VERSION}) not allowed before fork "
                f"height {CHAIN.KEL_MULTI_ROTATION_FORK}"
            )
        try:
            self.validate_rotations_structure()
        except ValueError as exc:
            raise InvalidTransactionException(f"invalid rotations array: {exc}")
        self.verify_rotation_signatures(verify_hash)
        return True

    def is_kel_slot_scoped(self):
        if not self.are_kel_fields_populated():
            return False
        if getattr(self, "coinbase", False) or getattr(self, "template_kel", False):
            return False
        if self.is_plain_precommitted_v8():
            return False
        return bool(self.public_key_hash)

    def kel_slot_matches(self, other):
        if other is None or other is self:
            return False
        if other.transaction_signature == self.transaction_signature:
            return False
        if not other.is_kel_slot_scoped():
            return False
        own_slots = set(self.kel_rotation_slots())
        return bool(own_slots & set(other.kel_rotation_slots()))

    def kel_slot_in_batch(self, batch_txns):
        if not self.is_kel_slot_scoped():
            return False
        return any(self.kel_slot_matches(t) for t in batch_txns or [])

    async def is_kel_slot_taken(self):
        if not self.is_kel_slot_scoped():
            return False
        for prev_key_hash, key_hash in self.kel_rotation_slots():
            if not key_hash:  # pragma: no cover - defensive
                continue
            result = await self.config.mongo.async_db.miner_transactions.find_one(
                {
                    "$and": [
                        {"id": {"$ne": self.transaction_signature}},
                        mongo_transaction_match(
                            "",
                            {
                                "prev_public_key_hash": prev_key_hash or "",
                                "public_key_hash": key_hash,
                            },
                        ),
                    ]
                },
                {"id": 1},
            )
            if result is not None:
                return True
        if self.rotations:
            # A fused rotation also claims every key hash it commits, so a
            # pending legacy entry that already occupies one of those key
            # hashes collides even when its slot differs.
            claimed = {self.public_key_hash} | {
                value
                for element in self.rotations
                for value in (
                    element.public_key_hash,
                    element.prerotated_key_hash,
                    element.twice_prerotated_key_hash,
                )
            }
            for key_hash in sorted(h for h in claimed if h):
                result = await self.config.mongo.async_db.miner_transactions.find_one(
                    {
                        "$and": [
                            {"id": {"$ne": self.transaction_signature}},
                            mongo_transaction_match(
                                "",
                                {
                                    "public_key_hash": key_hash,
                                    "prerotated_key_hash": {"$nin": [None, ""]},
                                },
                            ),
                        ]
                    },
                    {"id": 1},
                )
                if result is not None:
                    return True
        return False

    async def reject_malformed_kel_mempool_entry(self):
        """Reject KEL entries that would poison block templates.

        Mempool admission validates signatures and ``(prev, pkh)`` slots, but
        a malformed self-referential event (``pre == pkh`` or ``prev == pkh``)
        or a second pending event with the same ``public_key_hash`` cannot be
        mined.  Block verification rejects the *entire* candidate on such a
        collision, so drop the offending entry at admission instead of letting
        it stall every future block.
        """
        from yadacoin.core.keyeventlog import (
            is_branch_root_entry,
            is_recovers_inception,
        )

        pkh = self.public_key_hash or ""
        if not pkh:
            return
        pre = self.prerotated_key_hash or ""
        prev = self.prev_public_key_hash or ""
        recovery = is_recovers_inception(self)
        branch_root = is_branch_root_entry(self)
        if pre and pre == pkh and not (recovery or branch_root):
            raise InvalidTransactionException(
                "KEL entry cannot prerotate to its own public key"
            )
        if prev and prev == pkh and not (recovery or branch_root):
            raise InvalidTransactionException(
                "KEL entry cannot reference itself as predecessor"
            )
        if (
            not prev
            and not self.inputs
            and pre
            and getattr(self, "counter", None) in (0, None)
        ):
            # KEL inception (non-spend): consensus requires a single output to
            # prerotated_key_hash.  Block selection discards malformed roots,
            # but without this check they persist in the mempool forever.
            if len(self.outputs) != 1:
                raise InvalidTransactionException(
                    "KEL inception must have exactly one output"
                )
            if self.outputs[0].to != pre:
                raise InvalidTransactionException(
                    "KEL inception output must equal prerotated_key_hash"
                )
        duplicate = await self.config.mongo.async_db.miner_transactions.find_one(
            {
                "$and": [
                    {"id": {"$ne": self.transaction_signature}},
                    mongo_transaction_match(
                        "",
                        {
                            "public_key_hash": pkh,
                            "prerotated_key_hash": {"$nin": [None, ""]},
                        },
                    ),
                ]
            },
            {"id": 1},
        )
        if duplicate:
            raise InvalidTransactionException(
                "Duplicate KEL public_key_hash already pending in mempool"
            )

    async def mempool_doc(self):
        collection = self.config.mongo.async_db.miner_transactions
        existing = await collection.find_one(
            {"id": self.transaction_signature}, {"first_seen": 1}
        )
        first_seen = existing.get("first_seen") if existing else None
        if first_seen is None:
            prior = await self.config.mongo.async_db.failed_transactions.find_one(
                {"txn.id": self.transaction_signature, "first_seen": {"$exists": True}},
                {"first_seen": 1},
            )
            first_seen = prior.get("first_seen") if prior else None
        doc = self.to_dict()
        doc["first_seen"] = first_seen or time.time()
        return doc

    async def upsert_mempool(self):
        doc = await self.mempool_doc()
        await self.config.mongo.async_db.miner_transactions.replace_one(
            {"id": self.transaction_signature}, doc, upsert=True
        )

    @staticmethod
    async def purge_kel_slot_siblings(async_db, txns):
        for txn in txns:
            if not txn.is_kel_slot_scoped():
                continue
            siblings = async_db.miner_transactions.find(
                {
                    "$and": [
                        {"id": {"$ne": txn.transaction_signature}},
                        mongo_transaction_match(
                            "",
                            {
                                "prev_public_key_hash": txn.prev_public_key_hash or "",
                                "public_key_hash": txn.public_key_hash,
                            },
                        ),
                    ]
                }
            )
            async for sibling in siblings:
                sibling.pop("_id", None)
                await async_db.failed_transactions.insert_one(
                    {
                        "reason": "KELSlotSuperseded",
                        "message": "KEL slot confirmed by another entry",
                        "first_seen": sibling.get("first_seen"),
                        "txn": sibling,
                    }
                )
                await async_db.miner_transactions.delete_one({"id": sibling["id"]})

    @staticmethod
    async def ensure_kel_slot_index(config):
        from pymongo import ASCENDING, IndexModel

        migration_id = "kel_slot_unique_v2"
        migrations = config.mongo.async_db.migrations
        if await migrations.find_one({"_id": migration_id, "complete": True}):
            return

        collection = config.mongo.async_db.miner_transactions
        slot_filter = {"public_key_hash": {"$gt": ""}}
        rotation_slot_filter = {"rotations.0.public_key_hash": {"$exists": True}}
        dup_groups = collection.aggregate(
            [
                {"$match": slot_filter},
                {
                    "$group": {
                        "_id": {
                            "prev": "$prev_public_key_hash",
                            "pkh": "$public_key_hash",
                        },
                        "docs": {
                            "$push": {
                                "id": "$id",
                                "_oid": "$_id",
                                "first_seen": "$first_seen",
                            }
                        },
                        "count": {"$sum": 1},
                    }
                },
                {"$match": {"count": {"$gt": 1}}},
            ]
        )
        async for group in dup_groups:
            ranked = sorted(
                group["docs"],
                key=lambda d: (
                    d.get("first_seen") or d["_oid"].generation_time.timestamp(),
                    d["id"],
                ),
            )
            for loser in ranked[1:]:
                doc = await collection.find_one({"id": loser["id"]})
                if doc is None:
                    continue
                await config.mongo.async_db.failed_transactions.insert_one(
                    {
                        "reason": "KELSlotDuplicate",
                        "message": "duplicate KEL slot; earlier arrival kept",
                        "first_seen": loser.get("first_seen")
                        or loser["_oid"].generation_time.timestamp(),
                        "txn": doc,
                    }
                )
                await collection.delete_one({"id": loser["id"]})

        # Canonical v8 rotations: enforce the same per-element (prev, pkh)
        # slot uniqueness across rotation elements and legacy root entries.
        rot_groups = collection.aggregate(
            [
                {"$match": rotation_slot_filter},
                {"$unwind": "$rotations"},
                {
                    "$group": {
                        "_id": {
                            "prev": "$rotations.prev_public_key_hash",
                            "pkh": "$rotations.public_key_hash",
                        },
                        "docs": {
                            "$push": {
                                "id": "$id",
                                "_oid": "$_id",
                                "first_seen": "$first_seen",
                            }
                        },
                        "count": {"$sum": 1},
                    }
                },
                {"$match": {"count": {"$gt": 1}}},
            ]
        )
        async for group in rot_groups:
            ranked = sorted(
                group["docs"],
                key=lambda d: (
                    d.get("first_seen") or d["_oid"].generation_time.timestamp(),
                    d["id"],
                ),
            )
            for loser in ranked[1:]:
                doc = await collection.find_one({"id": loser["id"]})
                if doc is None:
                    continue
                await config.mongo.async_db.failed_transactions.insert_one(
                    {
                        "reason": "KELSlotDuplicate",
                        "message": "duplicate KEL slot; earlier arrival kept",
                        "first_seen": loser.get("first_seen")
                        or loser["_oid"].generation_time.timestamp(),
                        "txn": doc,
                    }
                )
                await collection.delete_one({"id": loser["id"]})

        try:
            await collection.create_indexes(
                [
                    IndexModel(
                        [
                            ("prev_public_key_hash", ASCENDING),
                            ("public_key_hash", ASCENDING),
                        ],
                        name="__kel_slot_unique",
                        unique=True,
                        partialFilterExpression=slot_filter,
                    ),
                    IndexModel(
                        [
                            ("rotations.prev_public_key_hash", ASCENDING),
                            ("rotations.public_key_hash", ASCENDING),
                        ],
                        name="__kel_slot_unique_rotations",
                        unique=True,
                        partialFilterExpression=rotation_slot_filter,
                    ),
                ]
            )
        except Exception as exc:
            config.app_log.error(
                "ensure_kel_slot_index: index not created (%s); will retry", exc
            )
            return

        await migrations.update_one(
            {"_id": migration_id},
            {"$set": {"complete": True, "updated_at": time.time()}},
            upsert=True,
        )

    def _kel_walk_candidates(
        self, batch_txns=None, extra_blocks=None, block_index=None
    ):
        """KEL entries that may extend the tip (same-block + inbound fork)."""
        remaining = []
        seen_sigs = set()
        my_sig = getattr(self, "transaction_signature", None)

        def _add(t):
            if t is None or t is self:
                return
            if not getattr(t, "are_kel_fields_populated", lambda: False)():
                return
            sig = getattr(t, "transaction_signature", None)
            if my_sig and sig == my_sig:
                return
            if sig is not None:
                if sig in seen_sigs:
                    return
                seen_sigs.add(sig)
            remaining.append(t)

        for t in batch_txns or []:
            _add(t)

        for block in extra_blocks or []:
            idx = getattr(block, "index", None)
            if block_index is not None and idx is not None and idx > block_index:
                continue
            for t in getattr(block, "transactions", None) or []:
                _add(t)

        return remaining

    def _inception_tag_of(self, txn):
        if txn is None:
            return None
        return getattr(txn, "inception_public_key_hash", None) or getattr(
            txn, "public_key_hash", None
        )

    def _kel_tip_states_from_candidates(self, inception_pkh, candidates, mongo_latest):
        """Tip (pkh, pre) states for *inception_pkh* under a fork-aware view.

        Prefer tips present in inbound candidates. Fall back to the mongo tip
        when the inbound set has no entry for this inception.
        """

        starts = []
        if mongo_latest is not None:
            starts.append(
                (
                    getattr(mongo_latest, "public_key_hash", None),
                    getattr(mongo_latest, "prerotated_key_hash", None),
                )
            )

        matching = []
        for t in candidates:
            tag = getattr(t, "inception_public_key_hash", None)
            if tag and tag != inception_pkh:
                continue
            # Untagged inbound KEL entries still participate in the walk; they
            # are linked by prev/public_key_hash rather than inception tag.
            matching.append(t)

        # Seed from candidate entries that look like roots relative to matching:
        # no parent inside matching (prev not equal to some entry's pkh).
        pkhs = {
            getattr(t, "public_key_hash", None)
            for t in matching
            if getattr(t, "public_key_hash", None)
        }
        for t in matching:
            prev = getattr(t, "prev_public_key_hash", None) or ""
            if prev and prev in pkhs:
                continue
            starts.append(
                (
                    getattr(t, "public_key_hash", None),
                    getattr(t, "prerotated_key_hash", None),
                )
            )
            # Also allow walking from parent tip state into this entry.
            if prev:
                starts.append((prev, getattr(t, "public_key_hash", None)))

        # Dedup starts
        tip_states = []
        seen = set()
        for state in starts:
            if not state[0] and not state[1]:
                continue
            if state in seen:
                continue
            seen.add(state)
            tip_states.append(state)
        return tip_states, matching

    async def get_kel_cross_key_auth(
        self,
        address,
        block=None,
        mempool=False,
        batch_txns=None,
        extra_blocks=None,
    ):
        """Return True when this KEL-log txn may credit prior same-KEL UTXOs.

        Requires:
        * KEL fields populated (one-time-use keys — plain spends never qualify);
        * fork height;
        * signer *address* is the effective tip prerotated key after walking
          on-chain tip + same-block *batch_txns* + inbound *extra_blocks*
          (fork / sync batch).

        Inception is taken from this txn / batch tags first so unused tip keys
        (not yet on-chain as public_key_hash) still authorize.
        """
        if not self.are_kel_fields_populated():
            return False

        if block is not None:
            effective_index = block.index
        elif mempool:
            effective_index = self.config.LatestBlock.block.index + 1
        else:
            effective_index = self.config.LatestBlock.block.index

        if effective_index < CHAIN.KEL_CROSS_KEY_SPENDING_FORK:
            return False

        from collections import deque

        from yadacoin.core.keyeventlog import KeyEventLog

        if extra_blocks is None:
            extra_blocks = getattr(self, "extra_blocks", None) or []

        block_index = getattr(block, "index", None) if block is not None else None

        inception_pkh = getattr(self, "inception_public_key_hash", None) or None
        if not inception_pkh and batch_txns:
            for t in batch_txns:
                tag = getattr(t, "inception_public_key_hash", None)
                if tag:
                    inception_pkh = tag
                    break
        if not inception_pkh and extra_blocks:
            for block_obj in extra_blocks:
                idx = getattr(block_obj, "index", None)
                if block_index is not None and idx is not None and idx > block_index:
                    continue
                for t in getattr(block_obj, "transactions", None) or []:
                    tag = getattr(t, "inception_public_key_hash", None)
                    if tag:
                        inception_pkh = tag
                        break
                if inception_pkh:
                    break

        inception = None
        if not inception_pkh:
            for cand in (
                address,
                getattr(self, "prev_public_key_hash", None),
                getattr(self, "public_key_hash", None),
            ):
                if not cand:
                    continue
                inception = await KeyEventLog.get_inception(
                    address=cand, onchain_only=True
                )
                if inception is not None:
                    break
            if inception is None and batch_txns:
                for t in batch_txns:
                    for cand in (
                        getattr(t, "prev_public_key_hash", None),
                        getattr(t, "public_key_hash", None),
                        getattr(t, "prerotated_key_hash", None),
                    ):
                        if not cand:
                            continue
                        inception = await KeyEventLog.get_inception(
                            address=cand, onchain_only=True
                        )
                        if inception is not None:
                            break
                    if inception is not None:
                        break
            if inception is None and extra_blocks:
                for block_obj in extra_blocks:
                    idx = getattr(block_obj, "index", None)
                    if (
                        block_index is not None
                        and idx is not None
                        and idx > block_index
                    ):
                        continue
                    for t in getattr(block_obj, "transactions", None) or []:
                        for cand in (
                            getattr(t, "prev_public_key_hash", None),
                            getattr(t, "public_key_hash", None),
                            getattr(t, "prerotated_key_hash", None),
                        ):
                            if not cand:
                                continue
                            inception = await KeyEventLog.get_inception(
                                address=cand, onchain_only=True
                            )
                            if inception is not None:
                                break
                        if inception is not None:
                            break
                    if inception is not None:
                        break
            if inception is None:
                return False
            inception_pkh = getattr(
                inception, "inception_public_key_hash", None
            ) or getattr(inception, "public_key_hash", None)
        if not inception_pkh:
            return False

        latest = await KeyEventLog._latest_from_inception_tag(
            inception_pkh, onchain_only=True
        )
        if (
            latest is None
            and inception is not None
            and getattr(inception, "public_key", None)
        ):
            latest = await KeyEventLog.get_latest(
                public_key=inception.public_key, onchain_only=True
            )

        remaining = self._kel_walk_candidates(
            batch_txns=batch_txns,
            extra_blocks=extra_blocks,
            block_index=block_index,
        )

        tip_states, walk_txns = self._kel_tip_states_from_candidates(
            inception_pkh, remaining, latest
        )
        if not tip_states:
            return False

        queue = deque(tip_states)
        seen = set(tip_states)
        while queue:
            cur_pkh, cur_pre = queue.popleft()
            if cur_pre == address:
                return True
            if cur_pkh == address:
                # Signer may be the tip public_key_hash itself (coinbase path).
                return True
            for t in walk_txns:
                if (
                    getattr(t, "prev_public_key_hash", None) == cur_pkh
                    and getattr(t, "public_key_hash", None) == cur_pre
                ):
                    state = (t.public_key_hash, t.prerotated_key_hash)
                    if state not in seen:
                        seen.add(state)
                        queue.append(state)
                # Also accept direct prev==cur_pre when cur_pre is the live tip key
                # (some coinbase rotations only set prev to tip prerotated).
                elif getattr(t, "prev_public_key_hash", None) == cur_pre and getattr(
                    t, "public_key_hash", None
                ):
                    state = (t.public_key_hash, t.prerotated_key_hash)
                    if state not in seen:
                        seen.add(state)
                        queue.append(state)
        return False

    def _kel_txn_matching_address(
        self, address, batch_txns=None, extra_blocks=None, block=None
    ):
        """Find a KEL txn whose public_key_hash is *address*."""
        block_index = getattr(block, "index", None) if block is not None else None

        def _matches(t):
            if not t or not getattr(t, "are_kel_fields_populated", lambda: False)():
                return False
            return address == getattr(t, "public_key_hash", None)

        for t in batch_txns or []:
            if _matches(t):
                return t
        for block_obj in extra_blocks or []:
            idx = getattr(block_obj, "index", None)
            if block_index is not None and idx is not None and idx > block_index:
                continue
            for t in getattr(block_obj, "transactions", None) or []:
                if _matches(t):
                    return t
        return None

    async def _output_owned_by_kel_spender(
        self,
        out_to,
        spender_address,
        kel_log_spend,
        extra_blocks=None,
        batch_txns=None,
        block=None,
    ):
        """True if *out_to* is spendable by this KEL-log txn's signer."""
        if out_to == str(spender_address):
            return True
        if not kel_log_spend:
            return False

        from yadacoin.core.keyeventlog import KeyEventLog

        if extra_blocks is None:
            extra_blocks = getattr(self, "extra_blocks", None) or []

        # Fast path: same inception tag on this txn vs output address.
        my_inc = getattr(self, "inception_public_key_hash", None)
        if my_inc:
            # Inbound fork first: parent coinbase/UTXO may only exist there.
            inbound = self._kel_txn_matching_address(
                out_to, batch_txns=batch_txns, extra_blocks=extra_blocks, block=block
            )
            inb_inc = (
                getattr(inbound, "inception_public_key_hash", None) if inbound else None
            )
            if (
                inbound is not None
                and inb_inc
                and inb_inc == my_inc
                and out_to == getattr(inbound, "public_key_hash", None)
            ):
                return True

            # Output may itself be a KEL-tagged coinbase with inception field.
            # Prefer that over get_inception when the parent is in-memory.
            out_inc = await KeyEventLog.get_inception(address=out_to, onchain_only=True)
            if out_inc is not None:
                out_tag = getattr(
                    out_inc, "inception_public_key_hash", None
                ) or getattr(out_inc, "public_key_hash", None)
                if out_tag == my_inc:
                    return True

        # is_same_kel works when both addresses resolve on-chain.
        if await KeyEventLog.is_same_kel(
            out_to, str(spender_address), onchain_only=True
        ):
            return True

        # Last resort: if spender doesn't resolve but my_inc matches out via
        # prerotated/public_key_hash appearance on any tagged entry.
        if my_inc:
            # Direct equality: coinbase prerotated often equals a prior tip.
            # Already handled by out_to == spender.  Check parent inception
            # field when input_txn is available is caller's job.
            pass
        return False

    async def has_key_event_log(
        self, block=None, mempool=False, include_offchain=False
    ):
        from yadacoin.core.keyeventlog import KeyEventLogQueryFields

        if self.is_plain_precommitted_v8():
            return False

        # this function is the primary method for catching transactions which attempt
        # sign a transaction with a stolen key. We must check if the transaction's
        # public key is logged in the
        if not self.public_key:
            return False
        try:
            from yadacoin.core.keyeventlog import public_key_address

            address = public_key_address(self.public_key)
        except Exception:
            # Unparseable public key (e.g. a coinbase transaction which has no
            # signing public key) cannot be part of a key event log.
            return False
        query = {
            "$or": [
                *mongo_field_clauses(
                    "transactions", "twice_prerotated_key_hash", address
                ),
                *mongo_field_clauses("transactions", "prerotated_key_hash", address),
                {
                    "transactions.relationship.branch.prerotated_key_hash": address
                },
                {
                    "transactions.relationship.branch.twice_prerotated_key_hash": address
                },
            ],
        }
        if block:
            query["index"] = {"$lte": block.index}

        result = await self.config.mongo.async_db.blocks.find_one(query)
        if result:
            return True
        elif self.extra_blocks:
            for extra_block in self.extra_blocks:
                if extra_block.index >= block.index:
                    return False
                for xtxn in extra_block.transactions:
                    if xtxn.transaction_signature == self.transaction_signature:
                        return False
                    rel = getattr(xtxn, "relationship", None)
                    if (
                        xtxn.twice_prerotated_key_hash == address
                        or xtxn.prerotated_key_hash == address
                        or (
                            isinstance(rel, BranchAnnouncement)
                            and address
                            in (
                                rel.prerotated_key_hash,
                                rel.twice_prerotated_key_hash,
                            )
                        )
                    ):
                        return True
        elif mempool:
            query = {
                "$or": [
                    *mongo_field_clauses("", "twice_prerotated_key_hash", address),
                    *mongo_field_clauses("", "prerotated_key_hash", address),
                    {"relationship.branch.prerotated_key_hash": address},
                    {"relationship.branch.twice_prerotated_key_hash": address},
                ],
            }
            result = await self.config.mongo.async_db.miner_transactions.find_one(query)
            if result:
                return True
            # Also check key_event_log — off-chain ratchet steps store parent
            # commitments there rather than in miner_transactions.
            # Only when include_offchain=True (P2P auth path); skip for UTXO
            # output rule enforcement which doesn't apply to off-chain steps.
            if include_offchain:
                kel_result = await self.config.mongo.async_db.key_event_log.find_one(
                    {KeyEventLogQueryFields.PREROTATED_KEY_HASH.value: address}
                )
                if kel_result:
                    return True
        return False

    async def verify_kel_output_rules(self, block=None, mempool=False):
        from yadacoin.core.keyeventlog import (
            KELDoesNotSpendAllUTXOsException,
            KELMissingParentUTXOException,
            KELSelfSendException,
        )

        if self.is_plain_precommitted_v8():
            return

        # If KEL fields indicate this is a key event, it must not send back to its own address
        if self.are_kel_fields_populated():
            output_addresses = {output.to for output in self.outputs}
            if self.public_key_hash in output_addresses:
                raise KELSelfSendException(
                    f"Key event tx sends to its own public_key_hash ({self.public_key_hash}) instead of prerotated_key_hash."
                )

        # Only enforce spend rules when this key's address is tracked in an existing
        # on-chain or mempool log — off-chain ratchet steps have no UTXOs to check.
        if not await self.has_key_event_log(
            block=block, mempool=mempool, include_offchain=False
        ):
            return

        if self.public_key_hash in {output.to for output in self.outputs}:
            raise KELSelfSendException(
                f"Key event tx sends to its own public_key_hash ({self.public_key_hash}) instead of prerotated_key_hash."
            )

        # UTXO completeness check is only meaningful for mempool submissions.
        # During block verification the miner has already assembled the transactions,
        # and counting sibling block entries creates cascading removal dependencies.
        if block is not None:
            return

        if mempool:
            effective_index = self.config.LatestBlock.block.index + 1
        else:
            effective_index = self.config.LatestBlock.block.index

        # After cross-key spending: value may sit on earlier same-KEL tip
        # addresses. Tip-local "spend all UTXOs at public_key_hash" is no longer
        # required. Only ensure each declared input resolves to a real parent;
        # ownership / same-KEL auth is enforced in normal input verification.
        if effective_index >= CHAIN.KEL_CROSS_KEY_SPENDING_FORK:
            for inputx in self.inputs:
                if getattr(inputx, "input_txn", None):
                    continue
                parent = await self.config.BU.get_transaction_by_id(inputx.id)
                if not parent:
                    parent = (
                        await self.config.mongo.async_db.miner_transactions.find_one(
                            {"id": inputx.id}
                        )
                    )
                if not parent:
                    raise KELMissingParentUTXOException(
                        f"Key event tx input {inputx.id!r} not found on-chain or in mempool "
                        f"(spender public_key_hash={self.public_key_hash})."
                    )
            return

        all_inputs = [
            x
            async for x in self.config.mongo.async_db.blocks.aggregate(
                [
                    {"$match": {"transactions.outputs.to": self.public_key_hash}},
                    {"$unwind": "$transactions"},
                    {
                        "$match": {
                            "transactions.outputs.to": self.public_key_hash,
                            "transactions.outputs.value": {"$gt": 0},
                        }
                    },
                ]
            )
        ]

        all_mempool_inputs = [
            x
            async for x in self.config.mongo.async_db.miner_transactions.aggregate(
                [
                    {
                        "$match": {
                            "outputs.to": self.public_key_hash,
                            "outputs.value": {"$gt": 0},
                        }
                    },
                ]
            )
        ]
        total_spent = 0
        for x in all_inputs + all_mempool_inputs:
            if x.get("transactions"):
                tx = Transaction.from_dict(x["transactions"])
            else:
                tx = Transaction.from_dict(x)
            if await self.config.BU.is_input_spent(
                tx.transaction_signature,
                self.public_key,
                inc_mempool=False,
                spender_inception=getattr(self, "inception_public_key_hash", None),
            ):
                total_spent += 1
        mempool_chain_input_sum = len(all_inputs) + len(all_mempool_inputs)
        if (
            mempool_chain_input_sum > 0
            and mempool_chain_input_sum - total_spent != len(self.inputs)
        ):
            raise KELDoesNotSpendAllUTXOsException(
                f"Key event tx spends {len(self.inputs)} input(s) but "
                f"{mempool_chain_input_sum - total_spent} unspent UTXO(s) exist for public_key_hash={self.public_key_hash}."
            )
        if len(self.inputs) > 0 and mempool_chain_input_sum == 0:
            for inputx in self.inputs:
                if not inputx.input_txn:
                    raise KELMissingParentUTXOException(
                        f"Key event tx input {inputx.id!r} has no matching on-chain or mempool UTXO for public_key_hash={self.public_key_hash}."
                    )

    def to_dict(self):
        relationship = self.relationship
        if hasattr(relationship, "to_dict"):
            relationship = relationship.to_dict()
            if isinstance(self.relationship, NodeAnnouncement):
                relationship = {NodeAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, AgentAnnouncement):
                relationship = {AgentAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, ContentTakedownAnnouncement):
                relationship = {
                    ContentTakedownAnnouncement.RELATIONSHIP_KEY: relationship
                }
            elif isinstance(self.relationship, TokenOperation):
                relationship = {TokenOperation.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, IdentityAnnouncement):
                relationship = {IdentityAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, RotationAnnouncement):
                relationship = {RotationAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, BranchAnnouncement):
                relationship = {BranchAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, FileAnnouncement):
                relationship = {FileAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, SecretAnnouncement):
                relationship = {SecretAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, CredentialAnnouncement):
                relationship = {CredentialAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, RevocationAnnouncement):
                relationship = {RevocationAnnouncement.RELATIONSHIP_KEY: relationship}
            elif isinstance(self.relationship, ClaimAnnouncement):
                relationship = {ClaimAnnouncement.RELATIONSHIP_KEY: relationship}
        ret = {
            "time": int(self.time),
            "rid": self.rid,
            "id": self.transaction_signature,  # Beware: changing name between object/dict view is very error prone
            "relationship": relationship,
            "relationship_hash": self.relationship_hash,
            "public_key": self.public_key,
            "dh_public_key": self.dh_public_key,
            "fee": float(self.fee),
            "masternode_fee": float(self.masternode_fee),
            "hash": self.hash,
            "inputs": [x.to_dict() for x in self.inputs],
            "outputs": [x.to_dict() for x in self.outputs],
            "version": self.version,
            "private": self.private,
            "never_expire": self.never_expire,
        }
        ret["prerotated_key_hash"] = self.prerotated_key_hash
        ret["twice_prerotated_key_hash"] = self.twice_prerotated_key_hash
        ret["public_key_hash"] = self.public_key_hash
        ret["prev_public_key_hash"] = self.prev_public_key_hash
        if self.dh_public_key:
            ret["dh_public_key"] = self.dh_public_key
        if self.requester_rid:
            ret["requester_rid"] = self.requester_rid
        if self.requested_rid:
            ret["requested_rid"] = self.requested_rid
        if self.miner_signature:
            ret["miner_signature"] = self.miner_signature
        if getattr(self, "counter", None) is not None:
            ret["counter"] = self.counter
        if getattr(self, "inception_public_key_hash", None):
            ret["inception_public_key_hash"] = self.inception_public_key_hash
        if getattr(self, "branch_public_key_hash_path", None):
            ret["branch_public_key_hash_path"] = self.branch_public_key_hash_path
        if getattr(self, "version", None) == CHAIN.MULTI_ROTATION_TXN_VERSION:
            if self.rotations:
                first = self.rotations[0]
                ret["prev_public_key_hash"] = first.prev_public_key_hash
                ret["public_key_hash"] = first.public_key_hash
                ret["prerotated_key_hash"] = first.prerotated_key_hash
                ret["twice_prerotated_key_hash"] = (
                    first.twice_prerotated_key_hash
                )
                if first.public_key:
                    ret["public_key"] = first.public_key
                # Derive the confirming_* flat fields from rotations[1] at
                # serialization time so they cannot go stale when a rotation
                # signature/public_key is assigned after __init__ (e.g. PQ
                # inception/multi-rotation builders sign rotations[1] later).
                second = self.rotations[1] if len(self.rotations) > 1 else None
                ret["confirming_prev_public_key_hash"] = (
                    second.prev_public_key_hash
                    if second is not None
                    else (self.confirming_prev_public_key_hash or "")
                )
                ret["confirming_public_key_hash"] = (
                    second.public_key_hash
                    if second is not None
                    else (self.confirming_public_key_hash or "")
                )
                ret["confirming_prerotated_key_hash"] = (
                    second.prerotated_key_hash
                    if second is not None
                    else (self.confirming_prerotated_key_hash or "")
                )
                ret["confirming_twice_prerotated_key_hash"] = (
                    second.twice_prerotated_key_hash
                    if second is not None
                    else (self.confirming_twice_prerotated_key_hash or "")
                )
                ret["confirming_public_key"] = (
                    second.public_key if second is not None else (self.confirming_public_key or "")
                )
                ret["confirming_signature"] = (
                    second.signature if second is not None else (self.confirming_signature or "")
                )
        return ret

    def to_json(self):
        return json.dumps(self.to_dict(), indent=4)


class Input(object):
    def __init__(self, signature, input_txn=None):
        self.id = signature
        self.input_txn = input_txn

    @classmethod
    def from_dict(cls, txn):
        # Parents are a local lookup cache, never part of the signed input.
        return cls(signature=txn.get("id", ""))

    def to_dict(self):
        return {"id": self.id}


class Output(object):
    def __init__(self, to, value):
        self.to = to
        self.value = value

    @classmethod
    def from_dict(cls, txn):
        return cls(to=txn.get("to", ""), value=txn.get("value", ""))

    def to_dict(self):
        return {"to": self.to, "value": self.value}


class Relationship(object):
    def __init__(
        self,
        dh_private_key=None,
        their_username_signature=None,
        their_username=None,
        my_username_signature=None,
        my_username=None,
        their_public_key=None,
        their_address=None,
        group=None,
        reply=None,
        topic=None,
        my_public_key=None,
    ):
        self.dh_private_key = dh_private_key
        self.their_username_signature = their_username_signature
        self.their_username = their_username
        self.my_username_signature = my_username_signature
        self.my_username = my_username
        self.their_public_key = their_public_key
        self.their_address = their_address
        self.group = group
        self.reply = reply
        self.topic = topic
        self.my_public_key = my_public_key

    def to_dict(self):
        return {
            "dh_private_key": self.dh_private_key,
            "their_username_signature": self.their_username_signature,
            "their_username": self.their_username,
            "my_username_signature": self.my_username_signature,
            "my_username": self.my_username,
            "their_public_key": self.their_public_key,
            "their_address": self.their_address,
            "group": self.group,
            "reply": self.reply,
            "topic": self.topic,
            "my_public_key": self.my_public_key,
        }

    def to_json(self):
        return json.dumps(self.to_dict())
