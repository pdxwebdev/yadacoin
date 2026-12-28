"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import json
import random
import uuid
from logging import getLogger
from time import time
from traceback import format_exc

from yadacoin.core.block import Block
from yadacoin.core.blockchain import Blockchain
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.job import Job
from yadacoin.core.peer import Peer
from yadacoin.core.processingqueue import BlockProcessingQueueItem
from yadacoin.tcpsocket.pool import StratumServer


class MiningPool(object):
    @classmethod
    async def init_async(cls):
        self = cls()
        self.config = Config()
        self.mongo = self.config.mongo
        self.app_log = getLogger("tornado.application")
        self.target_block_time = CHAIN.target_block_time(self.config.network)
        self.max_target = CHAIN.MAX_TARGET
        self.inbound = {}
        self.connected_ips = {}
        self.last_block_time = 0
        self.index = 0
        last_block = await self.config.LatestBlock.block.copy()
        self.refreshing = False
        if last_block:
            self.last_block_time = int(last_block.time)
            self.index = last_block.index
        self.last_refresh = 0
        self.block_factory = None
        # After accept_block, tip may lag the won height until insert_block.
        # Block rebuilds at that height until LatestBlock catches up.
        self.pending_won_index = None
        self.excluded = []
        # Sticky reason when KEL ratchet cannot build a real mining template.
        self.template_error = None
        try:
            await self.refresh()
        except Exception as exc:
            from traceback import format_exc

            from yadacoin.core.keyrotation import KelMiningRatchetNotReady

            self.block_factory = None
            if isinstance(exc, KelMiningRatchetNotReady):
                self.template_error = str(exc)
            else:
                self.template_error = "initial refresh failed"
            self.app_log.error(
                "MiningPool initial refresh failed (will retry): {}".format(
                    format_exc()
                )
            )
        return self

    def get_status(self):
        """Returns pool status as explicit dict"""
        status = {
            "miners": len(self.inbound),
            "ips": len(self.connected_ips),
            "template_ready": self.block_factory is not None,
            "template_error": self.template_error,
        }
        return status

    async def process_nonce_queue(self):
        item = self.config.processing_queues.nonce_queue.pop()
        i = 0  # max loops
        while item:
            self.config.processing_queues.nonce_queue.inc_num_items_processed()
            body = item.body
            stream = item.stream
            miner = item.miner
            nonce = body["params"].get("nonce")
            job = stream.jobs[body["params"]["id"] or body["params"]["job_id"]]
            if type(nonce) is not str:
                result = {"error": True, "message": "nonce is wrong data type"}
            if len(nonce) > CHAIN.MAX_NONCE_LEN:
                result = {"error": True, "message": "nonce is too long"}
            data = {
                "id": body.get("id"),
                "method": body.get("method"),
                "jsonrpc": body.get("jsonrpc"),
            }
            data["result"] = await self.process_nonce(miner, nonce, job, body)
            if not data["result"]:
                data["error"] = {"message": "Invalid hash for current block"}
            try:
                await stream.write("{}\n".format(json.dumps(data)).encode())
            except:
                pass
            if "error" in data:
                try:
                    await StratumServer.send_job(stream)
                except Exception:
                    self.config.app_log.warning(format_exc())

            await StratumServer.block_checker()

            i += 1
            if i >= 1000:
                self.config.app_log.info(
                    "process_nonce_queue: max loops exceeded, exiting"
                )
                return

            item = self.config.processing_queues.nonce_queue.pop()

    async def _record_share(self, miner, hash_value, nonce, job, index):
        """Record a share if it meets the pool share target. Returns True if recorded."""
        target = int(
            "0x"
            + (
                f"0000000000000000000000000000000000000000000000000000000000000000"
                + f"{hex(0x10000000000000001 // self.config.pool_diff)[2:64]}FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF"[
                    :64
                ]
            )[-64:],
            16,
        )
        if index >= CHAIN.BLOCK_V5_FORK:
            test_hash = int(Blockchain.little_hash(hash_value), 16)
        else:
            test_hash = int(hash_value, 16)

        if test_hash < target:
            await self.mongo.async_db.shares.update_one(
                {"hash": hash_value},
                {
                    "$set": {
                        "address": miner.address,
                        "address_only": miner.address_only,
                        "index": index,
                        "hash": hash_value,
                        "nonce": nonce,
                        "weight": job.miner_diff,
                        "time": int(time()),
                    }
                },
                upsert=True,
            )
            return True
        return False

    def _v8_block_signing_pair(self, block_candidate):
        """Return the ML-DSA pair matching the block's coinbase chain index."""
        from yadacoin.core import pqcrypto as _pqcrypto

        pair = self.config.kel_manager.node_pq_keypair()
        if not pair:
            return None
        root_priv, root_pub = pair
        counter = None
        try:
            coinbase = block_candidate.get_coinbase()
            if coinbase is not None and getattr(coinbase, "counter", None) is not None:
                counter = int(coinbase.counter)
        except Exception:
            counter = None
        if counter:
            try:
                candidate_pair = _pqcrypto.pq_chain_keypair_at(root_priv, counter)
                if getattr(block_candidate, "public_key", "").lower() == (
                    candidate_pair[1].hex()
                ):
                    return candidate_pair
            except Exception:
                pass
        return pair

    async def process_nonce(self, miner, nonce, job, body):
        await self.ensure_fresh_factory()
        if self.block_factory is None:
            return False
        # Job was built for a prior height/header — drop it so stratum re-jobs.
        if int(getattr(job, "index", -1)) != int(self.block_factory.index):
            return False
        nonce = nonce + job.extra_nonce
        header = self.block_factory.header
        job_header = getattr(job, "header", None)
        if not isinstance(job_header, str) or not job_header:
            job_header = header
        self.config.app_log.debug(f"Extra Nonce for job {job.index}: {job.extra_nonce}")
        self.config.app_log.debug(f"Nonce for job {job.index}: {nonce}")

        hash1 = await self.block_factory.generate_hash_from_header(
            job.index, job_header, nonce
        )
        if hash1 != body["params"]["result"]:
            self.app_log.warning(
                "Hashes do no match: hash1 {} body->hash {} nonce {} index {}".format(
                    hash1, body["params"]["result"], nonce, job.index
                )
            )
            return False

        if job_header != header:
            accepted = await self._record_share(
                miner, hash1, nonce, job, int(job.index)
            )
            self.config.app_log.debug(
                "Stale job header for index %s (job %s); recorded share=%s",
                job.index,
                job.id,
                accepted,
            )
            return {
                "accepted": accepted,
                "hash": hash1,
                "nonce": nonce,
                "height": job.index,
            }

        self.config.app_log.info(f"Hash1 for job {job.index}: {hash1}")

        if self.block_factory.index >= CHAIN.BLOCK_V5_FORK:
            hash1_test = Blockchain.little_hash(hash1)
        else:
            hash1_test = hash1

        if (
            int(hash1_test, 16) > self.block_factory.target
            and self.config.network != "regnet"
            and (
                self.block_factory.special_min
                and int(hash1, 16) > self.block_factory.special_target
            )
        ):
            return False
        block_candidate = await self.block_factory.copy()
        block_candidate.private_key = self.block_factory.private_key
        block_candidate.hash = hash1
        block_candidate.nonce = nonce

        if block_candidate.special_min:
            delta_t = int(block_candidate.time) - int(self.last_block_time)
            special_target = CHAIN.special_target(
                block_candidate.index,
                block_candidate.target,
                delta_t,
                self.config.network,
            )
            block_candidate.special_target = special_target

        if (
            block_candidate.index >= 35200
            and (int(block_candidate.time) - int(self.last_block_time)) < 600
            and block_candidate.special_min
            and self.config.network == "mainnet"
        ):
            self.app_log.warning(
                "Special min block too soon: hash {} header {} nonce {}".format(
                    block_candidate.hash, block_candidate.header, block_candidate.nonce
                )
            )
            return False

        accepted = await self._record_share(
            miner, block_candidate.hash, nonce, job, block_candidate.index
        )

        if block_candidate.index >= CHAIN.BLOCK_V5_FORK:
            test_hash = int(Blockchain.little_hash(block_candidate.hash), 16)
        else:
            test_hash = int(block_candidate.hash, 16)

        if test_hash < int(block_candidate.target) or self.config.network == "regnet":
            from yadacoin.core import pqcrypto as _pqcrypto

            if (
                block_candidate.index >= CHAIN.KEL_MULTI_ROTATION_FORK
            ):  # pragma: no cover - regnet
                pair = self._v8_block_signing_pair(block_candidate)
                if not pair:
                    self.app_log.error(
                        "v8 block signing requires an ML-DSA node key; "
                        "upgrade the node before KEL_MULTI_ROTATION_FORK"
                    )
                    return False
                pq_priv, pq_pub = pair
                block_candidate.sign_pq_block(pq_priv, pq_pub)
            else:
                block_candidate.signature = self.config.kel_manager._sign(
                    block_candidate.private_key,
                    block_candidate.hash,
                    pq_keypair=False,
                )

            if header != block_candidate.header:
                return {
                    "hash": block_candidate.hash,
                    "nonce": nonce,
                    "height": block_candidate.index,
                    "id": block_candidate.signature,
                }
            try:
                await block_candidate.verify()
            except Exception as e:
                # Never accept an invalid block into consensus/local chain.
                # Returning a share-style ack for pool miners must not insert
                # a broken KEL coinbase (skipped keys) into the blockchain.
                self.app_log.warning(
                    f"Winning block candidate verify() failed "
                    f"(block rejected, not inserted): {e}"
                )
                # Drop this template so miners stop hashing KEL-invalid
                # coinbase / mempool chains (e.g. parent already has on-chain
                # child).  Rebuild when tip allows; otherwise wait for insert.
                await self._invalidate_factory_and_refresh(reason=f"verify failed: {e}")
                if accepted and self.config.network == "mainnet":
                    return {
                        "hash": hash1,
                        "nonce": nonce,
                        "height": job.index,
                        "id": block_candidate.signature,
                    }
                return False
            # accept winning block
            await self.accept_block(block_candidate)
            # Conversion to dict is important, or the object may change
            self.app_log.debug("block ok")

            return {
                "accepted": accepted,
                "hash": block_candidate.hash,
                "nonce": nonce,
                "height": block_candidate.index,
                "id": block_candidate.signature,
            }
        elif (
            block_candidate.special_min
            and (int(block_candidate.special_target) > int(block_candidate.hash, 16))
            or (
                block_candidate.index >= CHAIN.BLOCK_V5_FORK
                and block_candidate.special_min
                and (
                    int(block_candidate.special_target)
                    > int(Blockchain.little_hash(block_candidate.hash), 16)
                )
            )
        ):
            from yadacoin.core import pqcrypto as _pqcrypto

            if (
                block_candidate.index >= CHAIN.KEL_MULTI_ROTATION_FORK
            ):  # pragma: no cover - regnet
                pair = self._v8_block_signing_pair(block_candidate)
                if not pair:
                    self.app_log.error(
                        "v8 block signing requires an ML-DSA node key; "
                        "upgrade the node before KEL_MULTI_ROTATION_FORK"
                    )
                    return False
                pq_priv, pq_pub = pair
                block_candidate.sign_pq_block(pq_priv, pq_pub)
            else:
                block_candidate.signature = self.config.kel_manager._sign(
                    block_candidate.private_key,
                    block_candidate.hash,
                    pq_keypair=False,
                )

            try:
                await block_candidate.verify()
            except Exception as e:
                self.app_log.warning(
                    "Verify error {} - hash {} header {} nonce {}".format(
                        e,
                        block_candidate.hash,
                        block_candidate.header,
                        block_candidate.nonce,
                    )
                )
                await self._invalidate_factory_and_refresh(
                    reason=f"special_min verify failed: {e}"
                )
                if accepted:
                    return {
                        "hash": hash1,
                        "nonce": nonce,
                        "height": job.index,
                        "id": block_candidate.signature,
                    }
                return False
            # accept winning block
            await self.accept_block(block_candidate)
            # Conversion to dict is important, or the object may change
            self.app_log.debug("block ok - special_min")

            return {
                "hash": block_candidate.hash,
                "nonce": nonce,
                "height": block_candidate.index,
                "id": block_candidate.signature,
            }

        if accepted:
            return {
                "hash": block_candidate.hash,
                "nonce": nonce,
                "height": block_candidate.index,
                "id": block_candidate.signature,
            }

    def _factory_is_stale(self):
        """True when cached template height is at or behind the chain tip.

        Missing factory is not stale — callers that need a factory use
        ``ensure_fresh_factory``; ``refresh`` still honors ``is_synced`` for
        the initial build.
        """
        if self.block_factory is None:
            return False
        tip = getattr(self.config.LatestBlock, "block", None)
        if tip is None:
            return False
        return int(self.block_factory.index) <= int(tip.index)

    def _tip_ready_for_template(self):
        """False while a won block is still awaiting insert_block tip update."""
        pending = self.pending_won_index
        if pending is None:
            return True
        tip = getattr(self.config.LatestBlock, "block", None)
        if tip is None:
            return False
        if int(tip.index) >= int(pending):
            self.pending_won_index = None
            return True
        return False

    async def _invalidate_factory_and_refresh(self, reason=""):
        """Drop the live template and rebuild when the chain tip allows it.

        Used after accept_block (won height not yet tip) and after verify()
        rejects a candidate so miners are not left hashing a KEL-invalid
        template (on-chain parent already has a child, skipped keys, etc.).
        """
        if reason:
            self.app_log.info("Invalidating pool block factory (%s)", reason)
        self.block_factory = None
        if self._tip_ready_for_template():
            try:
                await self.refresh()
            except Exception:
                from traceback import format_exc

                self.app_log.warning(
                    "Pool factory refresh after invalidate failed: %s",
                    format_exc(),
                )

    async def refresh(self):
        """Refresh computes a new bloc to mine. The block is stored in self.block_factory and contains
        the transactions at the time of the refresh. Since tx hash is in the header, a refresh here means we have to
        trigger the events for the pools, even if the block index did not change."""
        # TODO: to be taken care of, no refresh atm between blocks
        try:
            if self.refreshing:
                return
            # Do not rebuild at height H while a won H is still only in the
            # consensus queue — coinbase would re-parent off the pre-win tip.
            if not self._tip_ready_for_template():
                self.app_log.debug(
                    "mp.refresh deferred: waiting for tip to reach won index %s",
                    self.pending_won_index,
                )
                return
            # Stale templates must rebuild even while peers report unsynced;
            # otherwise miners keep hashing a coinbase whose KEL parent is
            # already spent by the tip we just accepted.
            if (
                self.block_factory is not None
                and not self._factory_is_stale()
                and not await Peer.is_synced()
            ):
                return
            self.refreshing = True
            self.excluded = []
            await self.config.LatestBlock.block_checker()
            if not self._tip_ready_for_template():
                self.refreshing = False
                return
            if self.block_factory:
                self.last_block_time = int(self.block_factory.time)
            self.block_factory = await Block.generate(
                index=self.config.LatestBlock.block.index + 1,
            )
            self.block_factory.header = self.block_factory.generate_header()
            self.template_error = None
            self.refreshing = False
        except Exception as exc:
            self.refreshing = False
            self.block_factory = None
            from traceback import format_exc

            from yadacoin.core.keyrotation import KelMiningRatchetNotReady

            if isinstance(exc, KelMiningRatchetNotReady):
                self.template_error = str(exc)
            else:
                self.template_error = "refresh failed"
            self.app_log.error("Exception {} mp.refresh".format(format_exc()))
            raise

    async def purge_onchain_mempool_txs(self):
        """Remove mempool entries whose id is already confirmed in a block."""
        db = self.config.mongo.async_db
        ids = [
            doc.get("id")
            async for doc in db.miner_transactions.find({}, {"id": 1})
            if doc.get("id")
        ]
        if not ids:
            return
        confirmed = set(
            await db.blocks.distinct(
                "transactions.id", {"transactions.id": {"$in": ids}}
            )
        )
        if confirmed:
            await db.miner_transactions.delete_many(
                {"id": {"$in": list(confirmed)}}
            )

    async def ensure_fresh_factory(self):
        """Rebuild block_factory when missing or targeting an already-mined height."""
        if self.block_factory is None or self._factory_is_stale():
            try:
                await self.refresh()
            except Exception:
                # template_error already set in refresh; callers tolerate None factory
                pass

    async def block_to_mine_info(self):
        """Returns info for current block to mine"""
        await self.ensure_fresh_factory()
        if self.block_factory is None:
            return {}

        def _txn_summary(txn):
            relationship = txn.relationship
            if hasattr(relationship, "to_dict"):
                relationship = relationship.to_dict()
            return {
                "version": txn.version,
                "id": txn.transaction_signature,
                "hash": txn.hash,
                "inputs": [x.to_dict() for x in txn.inputs],
                "outputs": [x.to_dict() for x in txn.outputs],
                "relationship": relationship,
                "public_key": txn.public_key,
                "prerotated_key_hash": txn.prerotated_key_hash,
                "twice_prerotated_key_hash": txn.twice_prerotated_key_hash,
                "public_key_hash": txn.public_key_hash,
                "prev_public_key_hash": txn.prev_public_key_hash,
            }

        res = {
            "public_key": self.block_factory.public_key,
            "target": hex(int(self.block_factory.target))[2:].rjust(
                64, "0"
            ),  # target is now in hex format
            "special_target": hex(int(self.block_factory.special_target))[2:].rjust(
                64, "0"
            ),  # target is now in hex format
            # TODO this is the network target, maybe also send some pool target?
            "special_min": self.block_factory.special_min,
            "header": self.block_factory.header,
            "version": self.block_factory.version,
            "height": self.block_factory.index,  # This is the height of the one we are mining
            "previous_time": self.config.LatestBlock.block.time,  # needed for miner to recompute the real diff
            "transactions": [_txn_summary(t) for t in self.block_factory.transactions],
            "excluded": self.excluded,
        }
        return res

    async def block_template(self, agent, peer_id):
        """Returns info for current block to mine"""
        await self.ensure_fresh_factory()
        if self.block_factory is None:
            return None
        if not self.block_factory.target:
            await self.set_target_from_last_non_special_min(
                self.config.LatestBlock.block
            )

        job = await self.generate_job(agent, peer_id)
        return job

    async def generate_job(self, agent, peer_id):
        difficulty = int(self.max_target / (self.block_factory.target or 1))
        custom_diff = None
        miner_diff = (
            max(int(custom_diff), 50000)
            if custom_diff is not None
            else self.config.pool_diff
        )
        seed_hash = "4181a493b397a733b083639334bc32b407915b9a82b7917ac361816f0a1f5d4d"  # sha256(yadacoin65000)
        job_id = str(uuid.uuid4())
        extra_nonce = str(random.randrange(100001, 999999))
        header = self.block_factory.header
        blob = header.encode().hex().replace("7b6e6f6e63657d", "00000000" + extra_nonce)

        lower_agent = agent.lower()

        if (
            "xmrigcc/3" in lower_agent
            or "xmrigcc-proxy/3" in lower_agent
            or "xmrig/3" in lower_agent
            or "xmrig/6" in lower_agent
            or "xmrig-proxy/6" in lower_agent
        ):
            target = hex(0x10000000000000001 // miner_diff)
        elif miner_diff <= 69905:
            target = hex(0x10000000000000001 // miner_diff - 0x0000F00000000000)[
                2:
            ].zfill(48)
        else:
            target = "-" + hex(0x10000000000000001 // miner_diff - 0x0000F00000000000)[
                3:
            ].zfill(48)

        res = {
            "job_id": job_id,
            "peer_id": peer_id,
            "difficulty": difficulty,
            "target": target,  # can only be 16 characters long
            "blob": blob,
            "seed_hash": seed_hash,
            "height": self.config.LatestBlock.block.index
            + 1,  # This is the height of the one we are mining
            "extra_nonce": extra_nonce,
            "miner_diff": miner_diff,
            "algo": "rx/yada",
            "header": header,
        }
        return await Job.from_dict(res)

    async def set_target_as_previous_non_special_min(self):
        """TODO: this is not correct, should use a cached version of the current target somewhere, and recalc on
        new block event if we cross a boundary (% 2016 currently). Beware, at boundary we need to recalc the new diff one block ahead
        that is, if we insert block before a boundary, we have to calc the diff for the next one right away.
        """
        self.app_log.error(
            "set_target_as_previous_non_special_min should not be called anymore"
        )
        res = await self.mongo.async_db.blocks.find_one(
            {
                "special_min": False,
            },
            {"target": 1},
            sort=[("index", -1)],
        )

        if res:
            self.block_factory.target = int(res["target"], 16)

    async def set_target_from_last_non_special_min(self, latest_block):
        if self.index >= CHAIN.FORK_10_MIN_BLOCK:
            self.block_factory.target = await CHAIN.get_target_10min(
                latest_block, self.block_factory
            )
        else:
            self.block_factory.target = await CHAIN.get_target(
                self.index, latest_block, self.block_factory
            )

    async def get_inputs(self, inputs):
        for x in inputs:
            yield x

    async def accept_block(self, block):
        """Accept a pool-mined block into local consensus and broadcast.

        Runs the same ``Blockchain.test_block`` path peers use on inbound
        blocks *before* consensus insert / P2P broadcast, so the pool cannot
        push a KEL-invalid template onto its own chain or the network.
        ``process_nonce`` already calls ``block.verify()``; this catches the
        fuller per-txn KEL / double-spend checks that only live in test_block.
        """
        self.app_log.info("Candidate submitted for index: {}".format(block.index))
        self.app_log.info("Transactions:")
        for x in block.transactions:
            self.app_log.info(x.transaction_signature)

        if not await Blockchain.test_block(block):
            self.app_log.warning(
                "Pool candidate failed Blockchain.test_block at index %s — "
                "not inserting, not broadcasting",
                block.index,
            )
            raise Exception(f"Pool block failed test_block at index {block.index}")

        # Template won: record share_payout for any settlement embedded in it.
        meta = getattr(block, "pool_settlement_meta", None)
        if meta and getattr(self.config, "pp", None) is not None:
            try:
                await self.config.pp.record_template_settlement(meta, block)
            except Exception as exc:
                self.app_log.warning(
                    "accept_block: failed to record template settlement: %s", exc
                )

        await self.config.consensus.insert_consensus_block(block, self.config.peer)

        self.config.processing_queues.block_queue.add(
            BlockProcessingQueueItem(Blockchain(block.to_dict()))
        )

        if self.config.network != "regnet":
            await self.config.nodeShared.send_block_to_peers(block)

            await self.config.websocketServer.send_block(block)

        # Won block is only in consensus/queue until insert_block updates
        # LatestBlock.  Drop the live template immediately so further nonces
        # cannot re-submit the same KEL coinbase, and block rebuilds at this
        # height until the tip advances (see pending_won_index).
        self.pending_won_index = int(block.index)
        await self._invalidate_factory_and_refresh(
            reason=f"accepted block {block.index}"
        )
