"""Host benchmarks for the ML-DSA-65 PQ primitives and v8 transaction path.

Run from the repository root with the project venv::

    /home/t/yadacoin/venv/bin/python utils/bench_pq.py
    /home/t/yadacoin/venv/bin/python utils/bench_pq.py --iterations 100 --json

The numbers are host baselines for release-gate evidence alongside the ESP32
device measurements.  Each benchmark reports p50, p95, mean and max latency in
milliseconds.
"""

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coincurve import PrivateKey

from yadacoin.core import pqcrypto
from yadacoin.core.config import Config
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.pqkeychain import pq_kel_precommitments
from yadacoin.core.pqv8 import build_pq_v8_transaction, verify_pq_v8_transaction

_PRIVATE_KEY = "11" * 32


def _init_config():
    Config(
        {
            "private_key": _PRIVATE_KEY,
            "public_key": PrivateKey.from_hex(_PRIVATE_KEY).public_key.format().hex(),
            "mongodb_host": "localhost",
            "database": "yadacoin",
            "site_database": "yadacoinsite",
            "peer_host": "203.0.113.1",
            "peer_port": 8000,
            "serve_host": "127.0.0.1",
            "serve_port": 8001,
            "callbackurl": "http://127.0.0.1:8001/create-relationship",
        }
    )


def _stats(samples_ms):
    ordered = sorted(samples_ms)
    p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "iterations": len(ordered),
        "mean_ms": round(statistics.fmean(ordered), 3),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[p95_index], 3),
        "max_ms": round(ordered[-1], 3),
    }


def _measure(fn, iterations):
    samples = []
    for i in range(iterations):
        start = time.perf_counter()
        fn(i)
        samples.append((time.perf_counter() - start) * 1000)
    return _stats(samples)


def benchmark(iterations=50):
    if iterations < 1:
        raise ValueError("iterations must be at least 1")
    _init_config()

    seed_bytes = pqcrypto.pq_seed_from_material("bench-seed", "bench-factor")
    private_key, public_key = pqcrypto.pq_keypair_from_seed(seed_bytes)
    address = encode_pq_address(public_key)
    message = b"yadacoin pq benchmark"
    signature = pqcrypto.mldsa_sign(message, private_key)

    results = {}

    def keygen(i):
        material = pqcrypto.pq_seed_from_material(f"bench-seed-{i}", "bench-factor")
        return pqcrypto.pq_keypair_from_seed(material)

    results["keygen"] = _measure(keygen, iterations)
    results["address"] = _measure(lambda i: encode_pq_address(public_key), iterations)
    results["sign"] = _measure(
        lambda i: pqcrypto.mldsa_sign(message, private_key), iterations
    )
    results["verify"] = _measure(
        lambda i: pqcrypto.mldsa_verify(signature, message, public_key), iterations
    )
    results["kel_precommitments_3"] = _measure(
        lambda i: pq_kel_precommitments("bench-seed", "bench-factor", 0),
        iterations,
    )

    def v8_round_trip(i):
        txn = asyncio.run(
            build_pq_v8_transaction(
                inputs=[{"id": f"{i:064x}"}],
                outputs=[{"to": address, "value": 1.25}],
                private_key=private_key,
                public_key=public_key,
                txn_time=1234567890 + i,
            )
        )
        asyncio.run(verify_pq_v8_transaction(txn))

    results["v8_build_sign_verify"] = _measure(v8_round_trip, iterations)
    return results


def _print_table(results):
    print(
        f"{'benchmark':<24}{'n':>4}{'p50 ms':>10}{'p95 ms':>10}{'mean ms':>10}{'max ms':>10}"
    )
    for name, stats in results.items():
        print(
            f"{name:<24}{stats['iterations']:>4}{stats['p50_ms']:>10.3f}"
            f"{stats['p95_ms']:>10.3f}{stats['mean_ms']:>10.3f}{stats['max_ms']:>10.3f}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=50)
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    args = parser.parse_args(argv)
    results = benchmark(args.iterations)
    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        _print_table(results)
    return results


if __name__ == "__main__":
    main()
