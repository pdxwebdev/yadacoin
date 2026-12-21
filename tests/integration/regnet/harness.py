"""Agnostic regnet integration harness.

Runs a 4-node regnet cluster on a mainnet-derived chain. Scenarios use this
to position the chain at a height, start/stop nodes, mine blocks through the
node's pool/mine-block path, and check that nodes converge.

Requirements (provided by the local setup):
  - mongod on localhost:27017 with a mainnet snapshot in DB ``yadacoin``
    (blocks + indexes) and regnet node configs in ``REGNET_DIR``.
  - Python env with the yadacoin requirements; ``PYTHON`` and ``REPO`` below.
"""
from __future__ import annotations


import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

from bip32utils import BIP32Key
from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey
from mnemonic import Mnemonic
from pymongo import MongoClient

from yadacoin.core.keyrotation import derive_secure_path

REPO = Path(os.environ.get("YADA_REPO", str(Path(__file__).resolve().parents[3])))
REGNET_DIR = Path(os.environ.get("YADA_REGNET_DIR", "/home/t/yadacoin-testnet"))
PYTHON = os.environ.get("YADA_PYTHON", "/home/t/yadacoin/venv.bak/bin/python")
PYRX = os.environ.get("YADA_PYRX", "/home/t/yadacoin/venv.bak/src/pyrx")
MONGO_URI = os.environ.get("YADA_MONGO", "mongodb://localhost:27017")
SNAPSHOT_DB = "yadacoin"
MIGRATION_ID = "fork_reverify_605075"
NODE_INDICES = (1, 2, 3, 4)
MINING_NODE = 4

RESET_COLLECTIONS = [
    "consensus",
    "miner_transactions",
    "failed_transactions",
    "key_event_log",
    "txn_tracking",
    "node_status",
    "shares",
    "share_payout",
    "pool_stats",
    "transactions_by_rid_cache",
    "unspent_cache",
    "wallet_unspent_cache",
    "wallet_balance_cache",
    "reversed_public_keys",
    "messages_cache",
    "tested_nodes",
    "file_announcements",
    "file_announcement_retractions",
    "file_upload_history",
    "password_auth_homes",
    "password_auth_sessions",
    "user_collection_last_activity",
]


def _addr(priv: bytes) -> str:
    pub = PrivateKey(priv).public_key.format(compressed=True)
    return str(P2PKHBitcoinAddress.from_pubkey(pub))


class NodeConfig:
    def __init__(self, index: int):
        self.index = index
        self.path = REGNET_DIR / f"node{index}.json"
        self.data = json.loads(self.path.read_text())
        self.second_factor = (REGNET_DIR / f"second_factor{index}").read_text().strip()
        self.db_name = self.data["database"]
        self.port = int(self.data["serve_port"])
        self.url = f"http://127.0.0.1:{self.port}"

    def db(self, client: MongoClient):
        return client[self.db_name]

    def kel_tip_private_key(self, db, retries: int = 45, delay: float = 2.0) -> bytes:
        deadline = time.time() + retries * delay
        while True:
            try:
                return self._kel_tip_private_key_once(db)
            except RuntimeError:
                if time.time() > deadline:
                    raise
                time.sleep(delay)

    def _kel_tip_private_key_once(self, db) -> bytes:
        from yadacoin.core.keyrotation import derive_secure_path

        root = BIP32Key.fromEntropy(Mnemonic("english").to_entropy(self.data["seed"]))
        k0 = derive_secure_path(root.PrivateKey(), root.ChainCode(), self.second_factor)
        k0_addr = _addr(k0["private_key"])
        k0_pub = PrivateKey(k0["private_key"]).public_key.format(compressed=True).hex()
        from yadacoin.core.dualrotation import document_kel_field

        entries = []
        pipeline = [
            {"$match": {"transactions.inception_public_key_hash": k0_addr}},
            {"$unwind": "$transactions"},
            {"$match": {"transactions.inception_public_key_hash": k0_addr}},
            {
                "$project": {
                    "public_key_hash": {
                        "$ifNull": [
                            "$transactions.rotations.0.public_key_hash",
                            "$transactions.public_key_hash",
                        ]
                    },
                    "counter": "$transactions.counter",
                }
            },
        ]
        for d in db.blocks.aggregate(pipeline):
            if d.get("public_key_hash"):
                entries.append(
                    {
                        "public_key_hash": d["public_key_hash"],
                        "counter": int(d.get("counter") or 0),
                    }
                )
        for d in db.miner_transactions.find(
            {"inception_public_key_hash": k0_addr},
            {"public_key_hash": 1, "rotations": 1, "counter": 1, "_id": 0},
        ):
            pkh = document_kel_field(d, "public_key_hash")
            if pkh:
                entries.append(
                    {
                        "public_key_hash": pkh,
                        "counter": int(d.get("counter") or 0),
                    }
                )
        entries.extend(
            {
                "public_key_hash": d["public_key_hash"],
                "counter": int(d.get("counter") or 0),
            }
            for d in db.key_event_log.find(
                {"anchor_public_key": k0_pub},
                {"public_key_hash": 1, "counter": 1, "_id": 0},
            )
        )
        if not entries:
            raise RuntimeError(f"node{self.index}: no KEL entries visible yet")
        tip = max(entries, key=lambda e: e["counter"])
        cur = k0
        max_steps = int(os.environ.get("YADA_KEL_DERIVE_MAX_STEPS", "10000"))
        for _ in range(max_steps):
            if _addr(cur["private_key"]) == tip["public_key_hash"]:
                return cur["private_key"]
            cur = derive_secure_path(
                cur["private_key"], cur["chain_code"], self.second_factor
            )
        raise RuntimeError(
            f"node{self.index}: KEL tip {tip['public_key_hash']} not derivable"
        )


class RegnetCluster:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
        self.nodes = {i: NodeConfig(i) for i in NODE_INDICES}
        self.procs: dict[int, subprocess.Popen] = {}
        self.forks: dict[str, int] = {}

    @staticmethod
    def kill_stray_nodes() -> None:
        """Terminate any live processes running the regnet node configs.

        Scenario runs must own the full cluster; the dashboard node itself is
        one of the four, so its own helper process must do the killing.
        """
        import subprocess

        for i in NODE_INDICES:
            pattern = f"yadacoin.app --config={REGNET_DIR}/node{i}.json"
            subprocess.run(["pkill", "-f", pattern], check=False)
        time.sleep(3)

    # ---- chain positioning -------------------------------------------------

    def db(self, index: int):
        return self.nodes[index].db(self.client)

    def prepare(
        self,
        start_height: int,
        drop_migration: bool = False,
        window: int | None = None,
    ) -> None:
        """Reset every node DB to the snapshot prefix ending at start_height-1.

        ``window`` copies only the most recent N blocks (plus the KEL cache),
        which is enough to start nodes at a future height without copying the
        entire 600k-block chain.
        """
        self.stop()
        if os.environ.get("REGNET_LAB_NO_KILL") != "1":
            self.kill_stray_nodes()
        snapshot = self.client[SNAPSHOT_DB]["blocks"]
        lo = max(0, start_height - window) if window else 0
        block_filter = {"index": {"$lt": start_height}}
        if lo:
            block_filter = {"index": {"$gte": lo, "$lt": start_height}}
        for i in NODE_INDICES:
            db = self.db(i)
            for name in RESET_COLLECTIONS:
                db.drop_collection(name)
            if drop_migration:
                db["migrations"].delete_many({"_id": MIGRATION_ID})
            db["blocks"].drop()
            snapshot.aggregate(
                [
                    {"$match": block_filter},
                    {"$merge": {"into": {"db": db.name, "coll": "blocks"}}},
                ]
            )
            self._seed_kel_cache(i, db, start_height, snapshot)

    @staticmethod
    def _create_block_indexes(db) -> None:
        db.command(
            "createIndexes",
            "blocks",
            indexes=[
                {"key": {"index": 1}, "name": "index_1", "unique": True},
                {"key": {"hash": 1}, "name": "hash_1"},
                {"key": {"transactions.id": 1}, "name": "transactions.id_1"},
                {
                    "key": {"transactions.inception_public_key_hash": 1},
                    "name": "transactions.inception_public_key_hash_1",
                },
            ],
        )

    def _seed_kel_cache(self, index: int, db, start_height: int, snapshot) -> None:
        """Seed the node's KEL cache with its latest on-chain KEL entry.

        ``prepare`` rebuilds node DBs from the raw snapshot prefix, which has
        no ``key_event_log`` collection. Nodes bootstrap their auth ratchet from
        that cache, so without a tip they would restart the KEL at k0.
        """
        node = self.nodes[index]
        root = BIP32Key.fromEntropy(Mnemonic("english").to_entropy(node.data["seed"]))
        k0 = derive_secure_path(root.PrivateKey(), root.ChainCode(), node.second_factor)
        k0_addr = _addr(k0["private_key"])
        k0_pub = PrivateKey(k0["private_key"]).public_key.format(compressed=True).hex()
        pipeline = [
            {"$match": {"index": {"$lt": start_height}}},
            {"$unwind": "$transactions"},
            {
                "$match": {
                    "transactions.inception_public_key_hash": k0_addr,
                    "$or": [
                        {
                            "transactions.rotations.public_key_hash": {
                                "$exists": True,
                                "$ne": "",
                            }
                        },
                        {"transactions.public_key_hash": {"$exists": True, "$ne": ""}},
                    ],
                }
            },
            {"$sort": {"transactions.counter": -1}},
            {"$limit": 1},
            {"$replaceRoot": {"newRoot": "$transactions"}},
        ]
        txn = next(snapshot.aggregate(pipeline), None)
        if not txn:
            return
        from yadacoin.core.dualrotation import document_kel_fields

        entry = dict(txn)
        entry.update(document_kel_fields(txn))
        entry.update(
            {
                "anchor_public_key": k0_pub,
                "main_kel_cache": True,
                "txn": txn,
                "timestamp": txn.get("time", 0),
            }
        )
        db.key_event_log.insert_one(entry)

    @staticmethod
    def _resync_recent_prefix(
        db, snapshot, start_height: int, window: int = 5000
    ) -> None:
        """Mined blocks from earlier runs can sit below start_height. Find the
        first height in the window whose hash differs from the snapshot and
        replace everything from there up to start_height with snapshot blocks."""
        lo = max(0, start_height - window)
        local = {
            d["index"]: d["hash"]
            for d in db["blocks"].find(
                {"index": {"$gte": lo, "$lt": start_height}},
                {"index": 1, "hash": 1, "_id": 0},
            )
        }
        remote = {
            d["index"]: d["hash"]
            for d in snapshot.find(
                {"index": {"$gte": lo, "$lt": start_height}},
                {"index": 1, "hash": 1, "_id": 0},
            )
        }
        diverge = next(
            (h for h in range(lo, start_height) if local.get(h) != remote.get(h)), None
        )
        if diverge is None:
            return
        db["blocks"].delete_many({"index": {"$gte": diverge}})
        refill = list(snapshot.find({"index": {"$gte": diverge, "$lt": start_height}}))
        if refill:
            db["blocks"].insert_many(refill, ordered=False)

    def tip(self, index: int):
        doc = self.db(index)["blocks"].find_one(
            {}, sort=[("index", -1)], projection={"index": 1, "hash": 1, "_id": 0}
        )
        return (doc["index"], doc["hash"]) if doc else (None, None)

    def tips(self) -> dict:
        return {i: self.tip(i) for i in NODE_INDICES}

    def wait_converged(self, timeout: float = 120.0) -> tuple:
        deadline = time.time() + timeout
        while True:
            tips = self.tips()
            values = set(tips.values())
            if len(values) == 1 and None not in next(iter(values)):
                return next(iter(values))
            if time.time() > deadline:
                raise AssertionError(f"nodes did not converge: {tips}")
            time.sleep(2)

    def wait_tip_at_least(self, index: int, nodes=None, timeout: float = 120.0) -> None:
        nodes = nodes or NODE_INDICES
        deadline = time.time() + timeout
        while True:
            if all((self.tip(i)[0] or -1) >= index for i in nodes):
                return
            if time.time() > deadline:
                raise AssertionError(f"tip {index} not reached: {self.tips()}")
            time.sleep(1)

    # ---- node lifecycle ----------------------------------------------------

    def start(self, timeout: float = 240.0) -> None:
        env = {
            **os.environ,
            "PYTHONPATH": f"{REPO}:{PYRX}",
        }
        if self.forks:
            env["YADA_REGNET_FORK_OVERRIDES"] = json.dumps(self.forks, sort_keys=True)
        else:
            env.pop("YADA_REGNET_FORK_OVERRIDES", None)
        for i in NODE_INDICES:
            node = self.nodes[i]
            env_i = {**env, "SECOND_FACTOR_FILE": str(REGNET_DIR / f"second_factor{i}")}
            log = open(self.log_dir / f"node{i}.log", "w")
            self.procs[i] = subprocess.Popen(
                [
                    PYTHON,
                    "-m",
                    "yadacoin.app",
                    f"--config={node.path}",
                    "--network=regnet",
                ],
                cwd=str(REPO),
                env=env_i,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        for i in NODE_INDICES:
            self._wait_http(self.nodes[i].url, timeout)

    def _wait_http(self, url: str, timeout: float) -> None:
        deadline = time.time() + timeout
        while True:
            try:
                with urllib.request.urlopen(url + "/", timeout=5) as r:
                    if r.status < 500:
                        return
            except urllib.error.HTTPError as exc:
                # Any HTTP response below 500 means the web stack is serving.
                if exc.code < 500:
                    return
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            if time.time() > deadline:
                raise AssertionError(f"{url} did not become ready")
            time.sleep(2)

    def stop(self) -> None:
        for proc in self.procs.values():
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for proc in self.procs.values():
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
        self.procs = {}

    # ---- mining and HTTP ---------------------------------------------------

    def wallet_opener(self, index: int):
        """Return an opener with an operator session cookie for ``index``."""
        node = self.nodes[index]
        jar = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        body = json.dumps(
            {"key_or_wif": node.data.get("private_key") or node.data.get("wif")}
        ).encode()
        request = urllib.request.Request(
            f"{node.url}/unlock",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=30) as response:
            response.read()
        return opener

    def mine(
        self, count: int = 1, index: int = MINING_NODE, timeout: float = 180.0
    ) -> list:
        """Mine ``count`` blocks on ``index`` through its /mine-block endpoint."""
        node = self.nodes[index]
        mined = []
        for _ in range(count):
            before = self.tip(index)[0]
            try:
                key = node.kel_tip_private_key(self.db(index))
                url = f"{node.url}/mine-block?private_key={key.hex()}"
                opener = None
            except RuntimeError:
                key = None
                opener = self.wallet_opener(index)
                url = f"{node.url}/mine-block"
            deadline = time.time() + timeout
            while True:
                if opener is None:
                    body = self._get_json(url, timeout=timeout)
                else:
                    with opener.open(url, timeout=timeout) as response:
                        body = json.loads(response.read())
                if body.get("status"):
                    break
                message = str(body.get("message", "") or body.get("error", ""))
                if "not authorized" in message and time.time() < deadline:
                    try:
                        key = node.kel_tip_private_key(self.db(index))
                        url = f"{node.url}/mine-block?private_key={key.hex()}"
                        opener = None
                    except RuntimeError:
                        opener = self.wallet_opener(index)
                        url = f"{node.url}/mine-block"
                    time.sleep(1)
                    continue
                if (
                    not message.startswith("Mining pool not initialized")
                    or time.time() > deadline
                ):
                    raise AssertionError(f"mine-block failed on node{index}: {body}")
                time.sleep(2)
            expected = before + 1
            self.wait_tip_at_least(expected, timeout=timeout)
            mined.append(self.tip(index))
        return mined

    def post_json(
        self, index: int, path: str, payload: dict, timeout: float = 60.0
    ) -> dict:
        req = urllib.request.Request(
            self.nodes[index].url + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._open_json(req, timeout)

    def get_json(self, index: int, path: str, timeout: float = 60.0) -> dict:
        return self._get_json(self.nodes[index].url + path, timeout=timeout)

    def _get_json(self, url: str, timeout: float) -> dict:
        return self._open_json(urllib.request.Request(url), timeout)

    @staticmethod
    def _open_json(req, timeout: float) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return json.loads(exc.read().decode() or "{}")
