"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import datetime
import logging
from time import time
from traceback import format_exc

from tornado.iostream import StreamClosedError

from yadacoin.core.block import Block
from yadacoin.core.blockchain import Blockchain
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.processingqueue import BlockProcessingQueueItem
from yadacoin.tcpsocket.pool import StratumServer


class MaxIterationsExceededException(Exception):
    pass


class Consensus(object):
    lowest = CHAIN.MAX_TARGET

    @classmethod
    async def init_async(
        cls, debug=False, prevent_genesis=False, target=None, special_target=None
    ):
        self = cls()
        self.app_log = logging.getLogger("tornado.application")
        self.debug = debug
        self.config = Config()
        self.mongo = self.config.mongo
        self.prevent_genesis = prevent_genesis
        self.target = target
        self.special_target = special_target
        self.syncing = False
        self.last_network_search = 0
        from yadacoin.core.tokenstate import TokenState

        self.token_state = TokenState(self.mongo.async_db, self.app_log)

        if self.config.LatestBlock.block:
            self.latest_block = self.config.LatestBlock.block
        else:
            if not self.prevent_genesis:
                await self.config.BU.insert_genesis()
                self.latest_block = self.config.LatestBlock.block
        return self

    async def verify_existing_blockchain(self, reset=False):
        self.app_log.info("verifying existing blockchain")
        existing_blockchain = Blockchain(
            self.config.mongo.async_db.blocks.find({}).sort([("index", 1)])
        )
        result = await existing_blockchain.verify()
        if result.get("verified"):
            print(
                "Block height: %s | time: %s"
                % (
                    self.latest_block.index,
                    datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
            )
            return True
        else:
            self.app_log.critical(result)
            if reset:
                if "last_good_block" in result:
                    await self.mongo.async_db.blocks.delete_many(
                        {"index": {"$gt": result["last_good_block"].index}}
                    )
                else:
                    await self.mongo.async_db.blocks.delete_many({"index": {"$gt": 0}})
                self.app_log.debug("{} {}".format(result["message"], "...truncating"))
            else:
                self.app_log.critical(
                    "{} - reset False, not truncating - DID NOT VERIFY".format(
                        result.get("message")
                    )
                )
            self.config.BU.latest_block = None

    async def process_block_queue(self):
        item = self.config.processing_queues.block_queue.pop()
        i = 0  # max loops
        while item:
            try:
                await self.process_block_queue_item(item)
            except Exception:
                self.app_log.error(format_exc())

            i += 1
            if i >= 100:
                self.config.app_log.info(
                    "process_block_queue: max loops exceeded, exiting"
                )
                return

            item = self.config.processing_queues.block_queue.pop()

    async def process_block_queue_item(self, item):
        self.config.processing_queues.block_queue.inc_num_items_processed()
        stream = item.stream
        body = item.body
        if body:
            if body["method"] == "blockresponse":
                payload = body.get("result", {})
                block = payload.get("block")
                if not block:
                    return
                block = await Block.from_dict(block)

                if block.index > (self.config.LatestBlock.block.index + 100):
                    self.config.app_log.info(
                        "blockresponse, block index greater than latest block + 100"
                    )
                    return

                on_chain = await self.mongo.async_db.blocks.find_one(
                    {"hash": block.hash}, {"_id": 1}
                )
                if not on_chain:
                    try:
                        inserted = await self.config.consensus.insert_consensus_block(
                            block, stream.peer
                        )
                    except Exception as e:
                        self.config.app_log.info(
                            "blockresponse, error inserting consensus block: {}".format(
                                e
                            )
                        )
                        return
                    if not inserted:
                        self.config.app_log.info(
                            "blockresponse, error inserting consensus block"
                        )
                        return
                    await self.queue_consensus_tips(stream)

            elif body["method"] == "newblock":
                payload = body.get("params", {}).get("payload", {})
                block = payload.get("block")
                if stream.peer.protocol_version > 1:
                    await self.config.nodeShared.write_result(
                        stream, "newblock_confirmed", body.get("params", {}), body["id"]
                    )
                if not block:
                    return

                block = await Block.from_dict(block)

                stream.peer.block = block

                if block.time > time():
                    self.config.app_log.info("newblock, block time greater than now")
                    return

                if block.index > (self.config.LatestBlock.block.index + 100):
                    self.config.app_log.info(
                        "newblock, block index greater than latest block + 100"
                    )
                    return

                if block.index < self.config.LatestBlock.block.index:
                    await self.config.nodeShared.write_params(
                        stream,
                        "newblock",
                        {"payload": {"block": self.config.LatestBlock.block.to_dict()}},
                    )
                    self.config.app_log.info(
                        f"block index less than our latest block index: {block.index} < {self.config.LatestBlock.block.index} | {stream.peer.identity.to_dict}"
                    )
                    return

                if not await self.config.consensus.insert_consensus_block(
                    block, stream.peer
                ):
                    self.config.app_log.info(
                        "newblock, error inserting consensus block"
                    )
                    return

        self.config.processing_queues.block_queue.time_sum_start()
        if isinstance(item.blockchain.init_blocks, list):
            first_block = await Block.from_dict(item.blockchain.first_block)
        else:
            first_block = await Block.from_dict(await item.blockchain.async_first_block)

        if isinstance(item.blockchain.init_blocks, list):
            final_block = await Block.from_dict(item.blockchain.final_block)
        else:
            final_block = await Block.from_dict(await item.blockchain.async_final_block)

        first_existing = await self.mongo.async_db.blocks.find_one(
            {
                "hash": first_block.hash,
            }
        )

        final_existing = await self.mongo.async_db.blocks.find_one(
            {
                "hash": final_block.hash,
            }
        )

        if first_existing and final_existing:
            return

        count = await item.blockchain.count

        if count < 1:
            return
        elif count == 1:
            await self.integrate_block_with_existing_chain(first_block, stream)
        else:
            await self.integrate_blocks_with_existing_chain(item.blockchain, stream)

    async def remove_pending_transactions_now_in_chain(self, block):
        # remove transactions from miner_transactions collection in the blockchain
        await self.mongo.async_db.miner_transactions.delete_many(
            {"id": {"$in": [x["id"] for x in block["block"]["transactions"]]}}
        )

    async def insert_consensus_block(self, block, peer):
        if not getattr(block, "hash", ""):
            self.app_log.warning(
                "Refusing consensus block at index %s with an empty hash",
                getattr(block, "index", "?"),
            )
            return False
        existing = await self.mongo.async_db.consensus.find_one(
            {
                "index": block.index,
                "id": block.signature,
            }
        )

        if existing:
            ignore_reason = existing.get("ignore_reason") or ""
            # Orphan gaps are transient (parents still inbound). Allow retry so
            # a heavier fork is not permanently poisoned after the first miss.
            if existing.get("ignore") and not str(ignore_reason).startswith("orphan:"):
                self.app_log.debug(
                    "Block with index %s, id %s previously failed verify; ignored."
                    % (block.index, block.signature)
                )
                return False
            if existing.get("ignore") and str(ignore_reason).startswith("orphan:"):
                await self.mongo.async_db.consensus.delete_many(
                    {
                        "index": block.index,
                        "id": block.signature,
                        "ignore": True,
                    }
                )
            else:
                self.app_log.debug(
                    "Block with index %s, id %s already exists in consensus."
                    % (block.index, block.signature)
                )
                return True

        self.app_log.debug(
            "Inserting new consensus block for index %s, id %s for peer %s."
            % (block.index, block.signature, peer.to_string())
        )

        await self.mongo.async_db.consensus.delete_many(
            {"index": block.index, "ignore": {"$ne": True}}
        )

        await self.mongo.async_db.consensus.insert_one(
            {
                "block": block.to_dict(),
                "index": block.index,
                "id": block.signature,
                "peer": peer.to_dict(),
            }
        )

        return True

    async def queue_consensus_tips(self, stream=None):
        tip_index = self.config.LatestBlock.block.index
        queued = False
        for index in (tip_index + 1, tip_index):
            version = CHAIN.get_version_for_height(index)
            records = await self.mongo.async_db.consensus.find(
                {
                    "index": index,
                    "block.version": version,
                    "ignore": {"$ne": True},
                }
            ).to_list(length=100)
            for record in sorted(
                records, key=lambda x: Block._coerce_target(x["block"]["target"])
            ):
                peer_stream = stream
                if peer_stream is None or not (
                    hasattr(peer_stream, "peer") and peer_stream.peer.authenticated
                ):
                    peer_stream = await self.config.peer.get_peer_by_id(
                        record["peer"]["rid"]
                    )
                if not (
                    peer_stream
                    and hasattr(peer_stream, "peer")
                    and peer_stream.peer.authenticated
                ):
                    continue
                self.config.processing_queues.block_queue.add(
                    BlockProcessingQueueItem(Blockchain(record["block"]), peer_stream)
                )
                queued = True
        return queued

    async def sync_bottom_up(self, synced):
        # bottom up syncing

        last_latest = self.latest_block
        self.latest_block = self.config.LatestBlock.block
        if last_latest:
            if self.latest_block.index > last_latest.index:
                self.app_log.info(
                    "Block height: %s | time: %s"
                    % (
                        self.latest_block.index,
                        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                )
        self.config.health.consensus.last_activity = time()

        tip_index = self.latest_block.index
        has_next = await self.mongo.async_db.consensus.find_one(
            {
                "index": tip_index + 1,
                "ignore": {"$ne": True},
            }
        )
        has_tip = await self.mongo.async_db.consensus.find_one(
            {
                "index": tip_index,
                "ignore": {"$ne": True},
            }
        )
        if has_next or has_tip:
            if has_next:
                await self.remove_pending_transactions_now_in_chain(has_next)
            if self.debug:
                candidate = has_next or has_tip
                candidate_block = await Block.from_dict(candidate["block"])
                self.app_log.info(
                    "Latest consensus_block {}".format(candidate_block.index)
                )

            stream_found = await self.queue_consensus_tips()
            if has_next and stream_found:
                return True
            if stream_found and has_tip and not has_next:
                if (time() - self.last_network_search) > 30 or not synced:
                    self.last_network_search = time()
                    await self.search_network_for_new()
                return True
            if not stream_found:
                if (time() - self.last_network_search) > 30 or not synced:
                    self.last_network_search = time()
                    return await self.search_network_for_new()
            return True
        else:
            #  this path is for syncing only.
            #  Stack:
            #    search_network_for_new
            #    request_blocks
            #    getblocks <--- rpc request
            #    blocksresponse <--- rpc response
            #    process_block_queue
            if (time() - self.last_network_search) > 30 or not synced:
                self.last_network_search = time()
                return await self.search_network_for_new()

    async def search_network_for_new(self):
        if self.config.network == "regnet":
            return False

        if self.syncing:
            return False

        async for peer in self.config.peer.get_sync_peers():
            peer_block = getattr(peer, "block", None)
            peer_index = getattr(peer_block, "index", None) if peer_block else None
            our_index = self.config.LatestBlock.block.index
            try:
                peer_ahead = peer_index is not None and int(peer_index) > int(our_index)
            except (TypeError, ValueError):
                peer_ahead = False
            if peer.synced and peer_ahead:
                peer.synced = False
            if (
                not peer.authenticated
                or peer.synced
                or peer.message_queue.get("getblocks")
            ):
                continue
            try:
                peer.syncing = True
                await self.request_blocks(peer)
            except StreamClosedError:
                peer.close()
            except Exception as e:
                self.config.app_log.warning(e)
            self.config.health.consensus.last_activity = time()

    async def request_blocks(self, peer):
        await self.config.nodeShared.write_params(
            peer,
            "getblocks",
            {
                "start_index": int(self.config.LatestBlock.block.index) + 1,
                "end_index": int(self.config.LatestBlock.block.index) + 100,
            },
        )

    async def build_local_chain(self, block: Block):
        local_blocks = self.config.mongo.async_db.blocks.find(
            {"index": {"$gte": block.index}}
        ).sort([("index", 1)])
        return Blockchain(local_blocks, partial=True)

    async def build_remote_chain(self, block: Block):
        # now we just need to see how far this chain extends
        blocks = [block]
        max_iterations = CHAIN.MAX_BLOCKS_PER_MESSAGE
        i = 0
        while True:
            # get the heighest block from this chain
            local_block = await self.config.mongo.async_db.blocks.find_one(
                {"prevHash": block.hash}, {"_id": 0}
            )
            consensus_block = None
            if local_block:
                try:
                    local_block = await Block.from_dict(local_block)
                except Exception as exc:
                    self.app_log.warning("build_remote_chain: bad local block: %s", exc)
                    break
                block = local_block
                blocks.append(local_block)
            else:
                consensus_block = await self.config.mongo.async_db.consensus.find_one(
                    {"block.prevHash": block.hash}, {"_id": 0}
                )
                if consensus_block and not consensus_block["block"].get("hash"):
                    break
                if consensus_block:
                    try:
                        consensus_block = await Block.from_dict(
                            consensus_block["block"]
                        )
                    except Exception as exc:
                        self.app_log.warning(
                            "build_remote_chain: bad consensus block: %s", exc
                        )
                        break
                    block = consensus_block
                    blocks.append(consensus_block)
            if not local_block and not consensus_block:
                break
            i += 1
            if i >= max_iterations:
                self.app_log.warning(
                    "build_remote_chain: truncated after %s blocks at index %s",
                    len(blocks),
                    block.index,
                )
                break

        blocks.sort(key=lambda x: x.index)

        return Blockchain(blocks, partial=True)

    async def get_previous_consensus_block_from_local(self, block):
        # table cleanup
        new_blocks = self.mongo.async_db.consensus.find(
            {
                "block.hash": block.prev_hash,
                "block.index": (block.index - 1),
                "block.version": CHAIN.get_version_for_height((block.index - 1)),
                "ignore": {"$ne": True},
            }
        )
        async for new_block in new_blocks:
            new_block = await Block.from_dict(new_block["block"])
            yield new_block

    async def get_previous_consensus_block(self, block, stream=None):
        had_results = False
        async for local_block in self.get_previous_consensus_block_from_local(block):
            had_results = True
            yield local_block
        if stream and not had_results:
            await self.config.nodeShared.write_params(
                stream, "getblock", {"hash": block.prev_hash, "index": block.index - 1}
            )

    async def build_backward_from_block_to_fork(
        self, block, blocks, stream=None, depth=0
    ):
        if blocks is None:
            blocks = []
        else:
            blocks = list(blocks)

        if depth > 100:
            self.app_log.warning(
                "build_backward_from_block_to_fork: max depth exceeded at index %s"
                % block.index
            )
            return blocks, False

        prev_hash = getattr(block, "prev_hash", None)
        if not prev_hash:
            return blocks, False

        local_parent = await self.mongo.async_db.blocks.find_one(
            {"hash": prev_hash}, {"_id": 0, "hash": 1}
        )
        if local_parent:
            self.app_log.debug(
                "build_backward_from_block_to_fork: %s connected", block.index
            )
            return blocks, True

        tip_index = int(block.index)
        search_limit = CHAIN.MAX_BLOCKS_PER_MESSAGE * 10
        low = max(0, tip_index - search_limit)
        consensus_cursor = self.mongo.async_db.consensus.find(
            {
                "index": {"$gte": low, "$lt": tip_index},
                "ignore": {"$ne": True},
            },
            {
                "_id": 0,
                "block.hash": 1,
                "block.prevHash": 1,
                "block.index": 1,
                "block.version": 1,
            },
        )
        consensus_docs = await consensus_cursor.to_list(length=search_limit * 2)

        by_hash = {}
        for doc in consensus_docs:
            raw = doc.get("block") or {}
            block_hash = raw.get("hash")
            if not block_hash:
                continue
            idx = raw.get("index", doc.get("index"))
            version = raw.get("version")
            if idx is not None and version is not None:
                if version != CHAIN.get_version_for_height(idx):
                    continue
            by_hash[block_hash] = raw

        walked = []
        current_hash = prev_hash
        current_index = tip_index - 1
        missing_hash = None
        missing_index = None
        for _ in range(search_limit):
            raw = by_hash.get(current_hash)
            if not raw:
                missing_hash = current_hash
                missing_index = current_index
                break
            walked.append(raw)
            current_hash = raw.get("prevHash")
            try:
                current_index = int(raw.get("index")) - 1
            except (TypeError, ValueError):
                current_index = current_index - 1
            if not current_hash:
                break
        else:
            missing_hash = current_hash
            missing_index = current_index

        parent_hashes = [raw.get("prevHash") for raw in walked if raw.get("prevHash")]
        local_hits = set()
        if parent_hashes:
            local_cursor = self.mongo.async_db.blocks.find(
                {"hash": {"$in": parent_hashes}},
                {"_id": 0, "hash": 1},
            )
            local_docs = await local_cursor.to_list(length=len(parent_hashes))
            local_hits = {doc.get("hash") for doc in local_docs}

        cut = None
        for i, raw in enumerate(walked):
            if raw.get("prevHash") in local_hits:
                cut = i
                break

        if cut is not None:
            segment = list(reversed(walked[: cut + 1]))
            hashes = [raw.get("hash") for raw in segment if raw.get("hash")]
            full_cursor = self.mongo.async_db.consensus.find(
                {"block.hash": {"$in": hashes}, "ignore": {"$ne": True}},
                {"_id": 0, "block": 1},
            )
            full_docs = await full_cursor.to_list(length=len(hashes))
            full_by_hash = {
                (doc.get("block") or {}).get("hash"): doc.get("block")
                for doc in full_docs
            }
            parsed = []
            for raw in segment:
                full = full_by_hash.get(raw.get("hash"))
                if not full:
                    self.app_log.warning(
                        "build_backward_from_block_to_fork: incomplete consensus block %s",
                        raw.get("hash"),
                    )
                    break
                try:
                    parsed.append(await Block.from_dict(full))
                except Exception as exc:
                    self.app_log.warning(
                        "build_backward_from_block_to_fork: bad consensus block %s: %s",
                        raw.get("hash"),
                        exc,
                    )
                    break
            if not parsed:
                return blocks, False
            self.app_log.debug(
                "build_backward_from_block_to_fork: %s connected after %s blocks",
                block.index,
                len(parsed),
            )
            return blocks + parsed, True

        self.app_log.debug(
            "build_backward_from_block_to_fork: %s no fork in %s consensus blocks",
            block.index,
            len(walked),
        )
        if stream is not None:
            if len(walked) >= search_limit and walked:
                low_index = walked[-1].get("index")
                try:
                    low_index = int(low_index)
                except (TypeError, ValueError):
                    low_index = tip_index - search_limit
                await self.config.nodeShared.write_params(
                    stream,
                    "getblocks",
                    {
                        "start_index": max(0, low_index - CHAIN.MAX_BLOCKS_PER_MESSAGE),
                        "end_index": max(0, low_index - 1),
                    },
                )
            elif missing_hash:
                await self.config.nodeShared.write_params(
                    stream,
                    "getblock",
                    {"hash": missing_hash, "index": missing_index},
                )
        return blocks, False

    async def _mark_consensus_block_ignored(self, block, reason):
        """Stop retrying an unintegrable consensus tip / orphan chain."""
        if block is None:
            return
        await self.mongo.async_db.consensus.update_many(
            {
                "$or": [
                    {"id": block.signature},
                    {"index": block.index, "block.hash": block.hash},
                ]
            },
            {
                "$set": {
                    "ignore": True,
                    "ignore_reason": str(reason)[:500],
                }
            },
        )

    async def integrate_block_with_existing_chain(self, block: Block, stream):
        self.app_log.debug("integrate_block_with_existing_chain")
        backward_blocks, status = await self.build_backward_from_block_to_fork(
            block, [], stream
        )

        if not status:
            self.app_log.debug("integrate_block_with_existing_chain: status is false")
            # Missing parents: build_backward already issued getblock when a
            # stream is present. Do NOT mark ignore yet — that permanently
            # blocks heavier hash-fork tips until parents arrive.
            if stream is not None:
                return
            # No peer to fetch parents from; stop retrying this orphan segment.
            reason = "orphan: cannot connect to local chain"
            await self._mark_consensus_block_ignored(block, reason)
            for orphan in backward_blocks or []:
                await self._mark_consensus_block_ignored(orphan, reason)
            return

        forward_blocks_chain = await self.build_remote_chain(block)  # contains block

        inbound_blockchain = Blockchain(
            sorted(
                backward_blocks + [x async for x in forward_blocks_chain.blocks],
                key=lambda x: x.index,
            )
        )

        if not await inbound_blockchain.is_consecutive:
            self.app_log.debug(
                "integrate_block_with_existing_chain: inbound_blockchain.is_consecutive is false"
            )
            return False

        await self.integrate_blocks_with_existing_chain(inbound_blockchain, stream)

    async def integrate_blocks_with_existing_chain(self, blockchain, stream):
        self.app_log.debug("integrate_blocks_with_existing_chain")

        extra_blocks = [x async for x in blockchain.blocks]
        prev_block = None
        i = 0
        async for block in blockchain.blocks:
            if self.config.network == "regnet":
                break
            if not await Blockchain.test_block(
                block, extra_blocks=extra_blocks, simulate_last_block=prev_block
            ):
                good_blocks = [x async for x in blockchain.get_blocks(0, i)]
                if good_blocks:
                    blockchain = Blockchain(good_blocks, True)
                    break
                else:
                    return
            prev_block = block
            i += 1

        if isinstance(blockchain.init_blocks, list):
            first_block = await Block.from_dict(blockchain.first_block)
        else:
            first_block = await Block.from_dict(await blockchain.async_first_block)

        existing_blockchain = Blockchain(
            self.config.mongo.async_db.blocks.find(
                {"index": {"$gte": first_block.index}}
            ),
            partial=True,
        )

        if not await existing_blockchain.test_inbound_blockchain(blockchain):
            if isinstance(blockchain.init_blocks, list):
                final_block = blockchain.final_block
            else:
                final_block = await blockchain.async_final_block
            if stream:
                await self.config.nodeShared.write_params(
                    stream, "getblock", {"index": final_block.index + 1}
                )
            return

        async for block in blockchain.blocks:
            if (
                not await Blockchain.test_block(block, extra_blocks=extra_blocks)
                and self.config.network == "mainnet"
            ):
                return
            await self.insert_block(block, stream)

        if stream:
            stream.syncing = False
            stream.synced = False
            try:
                await self.request_blocks(stream)
            except Exception:
                pass

    async def insert_block(self, block, stream):
        self.app_log.debug("insert_block")
        try:
            doomed_tags = []
            try:
                from yadacoin.core.keyeventlog import KeyEventLog

                doomed_tags = await KeyEventLog.clear_output_tags_for_reorg(block.index)
            except Exception:
                doomed_tags = []
            if block.index >= CHAIN.TOKEN_OPERATIONS_FORK:
                latest_index = 0
                try:
                    if self.config.LatestBlock.block is not None:
                        latest_index = int(self.config.LatestBlock.block.index)
                except Exception:
                    latest_index = 0
                if block.index > latest_index:
                    await self.token_state.validate_block(block)
                await self.token_state.reverse_from(block.index)
            await self.mongo.async_db.blocks.delete_many(
                {"index": {"$gte": block.index}}
            )
            try:
                from yadacoin.core.keyeventlog import KeyEventLog

                await KeyEventLog.apply_reorg_output_tag_clear(doomed_tags)
            except Exception:
                pass

            # Tags were stripped/derived in test_block; re-derive for persistence
            # so insert remains correct if called without test_block.
            try:
                await Block.ensure_kel_tags(block.transactions, clear_untrusted=False)
            except Exception as exc:
                self.app_log.warning(
                    "insert_block: ensure_kel_tags failed at height %s: %s",
                    getattr(block, "index", "?"),
                    exc,
                )
                raise

            if not getattr(block, "hash", ""):
                self.app_log.warning(
                    "Refusing to persist block at index %s with an empty hash",
                    getattr(block, "index", "?"),
                )
                return False
            db_block = block.to_dict()

            db_block["updated_at"] = time()

            await self.mongo.async_db.blocks.replace_one(
                {"index": block.index}, db_block, upsert=True
            )
            try:
                from yadacoin.core.keyeventlog import KeyEventLog

                await KeyEventLog.stamp_known_block_outputs(
                    block.index, block.transactions
                )
            except Exception:
                pass

            await self.mongo.async_db.miner_transactions.delete_many(
                {"id": {"$in": [x.transaction_signature for x in block.transactions]}}
            )
            from yadacoin.core.transaction import Transaction

            await Transaction.purge_kel_slot_siblings(
                self.mongo.async_db, block.transactions
            )

            if block.index >= CHAIN.CONTENT_TAKEDOWN_FORK:
                await self._apply_content_takedowns(block)

            if block.index >= CHAIN.TOKEN_OPERATIONS_FORK:
                await self.token_state.apply_block(block)

            await self.config.LatestBlock.update_latest_block()

            self.app_log.info("New block inserted for height: {}".format(block.index))

            if hasattr(self.config, "notifier"):
                try:
                    await self.config.notifier.notify_new_block(block)
                except Exception:
                    self.app_log.warning(
                        "notify_new_block failed: {}".format(format_exc())
                    )

            if self.config.mp:
                if self.syncing or (hasattr(stream, "syncing") and stream.syncing):
                    return True
                try:
                    await self.config.mp.refresh()
                except Exception:
                    self.app_log.warning("{}".format(format_exc()))

                try:
                    await StratumServer.block_checker()
                except Exception:
                    self.app_log.warning("{}".format(format_exc()))

            return True
        except Exception:
            self.app_log.warning("{}".format(format_exc()))

    async def _apply_content_takedowns(self, block):
        """Process ContentTakedownAnnouncement transactions in an accepted block.

        Called from insert_block after the block has been persisted.  For each
        takedown request, checks the node's content_takedown_policy:

        - auto_comply      : clear the relationship field on the target
                             transaction in every stored block document that
                             contains it.
        - comply_and_save  : same as auto_comply, AND archive the original
                             relationship value in the
                             ``content_takedown_archive`` collection.
        - no_comply        : skip (do nothing).  Must be explicitly configured;
                             never the default.
        """
        from yadacoin.core.contenttakedown import ContentTakedownAnnouncement

        config = self.config
        auto_comply = config.content_takedown_auto_comply
        comply_and_save = config.content_takedown_comply_and_save
        no_comply = config.content_takedown_no_comply

        for txn in block.transactions:
            if not isinstance(txn.relationship, ContentTakedownAnnouncement):
                continue

            takedown = txn.relationship
            reason = takedown.reason_code.value

            # no_comply is an explicit opt-out and always takes precedence.
            if reason in no_comply:
                continue

            should_comply = reason in auto_comply or reason in comply_and_save
            should_save = reason in comply_and_save

            if not should_comply:
                continue

            target_id = takedown.transaction_id

            target_block = await self.mongo.async_db.blocks.find_one(
                {"transactions.id": target_id},
                {"index": 1, "transactions": 1},
            )
            original_relationship = ""
            found_target = False
            token_target = False
            if target_block:
                for stored_txn in target_block.get("transactions", []):
                    if stored_txn.get("id") == target_id:
                        original_relationship = stored_txn.get("relationship", "")
                        found_target = True
                        token_target = (
                            isinstance(original_relationship, dict)
                            and "token" in original_relationship
                        )
                        break

            # Token operations are consensus state and are exempt from the
            # node-local content-takedown policy.  Never clear their carrier.
            if token_target:
                continue

            # If archiving, locate and save the original relationship value first.
            if should_save and found_target:
                await self.mongo.async_db.content_takedown_archive.insert_one(
                    {
                        "takedown_txn_id": txn.transaction_signature,
                        "target_txn_id": target_id,
                        "reason_code": reason,
                        "original_relationship": original_relationship,
                        "block_index": target_block["index"],
                        "takedown_block_index": block.index,
                    }
                )

            # Clear only the relationship field. relationship_hash must NOT be
            # touched — it is part of the transaction hash and clearing it would
            # invalidate the chain.  Use update_many (without block index filter)
            # to catch any edge case where the same transaction_id appears in
            # more than one block document (e.g. due to a bug or reorg artifact).
            result = await self.mongo.async_db.blocks.update_many(
                {"transactions.id": target_id},
                {"$set": {"transactions.$.relationship": ""}},
            )
            self.app_log.info(
                f"ContentTakedown: cleared relationship on txn {target_id!r} "
                f"(reason={reason!r}, takedown_block={block.index}, "
                f"docs_modified={result.modified_count}, comply_and_save={should_save})"
            )
