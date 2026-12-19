import hashlib
import re
import subprocess
from pathlib import Path

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import encode_pq_address

SEED = "8c06ee4bc939e523fc4de0ea63d1dc928a54cee406e5602ca02c7c31a7956ea3"
PUB_PREFIX = "98c5f49d86a609a6c2a6"
ADDRESS = "yada1qye9hk9jm7kevwxyplwyy8dla8gh5zm6n5qfhnh68rypneqwguryxd6p5v6"
TX_HASH = "3d4fb5ffb88fa120b025493de32521526cc006b734c133cb6236be560f19f413"


def test_python_pq_vector():
    seed = pqcrypto.pq_seed_from_material("yada pq test mnemonic", "1234")
    assert seed.hex() == SEED
    _, pub = pqcrypto.pq_keypair_from_seed(seed)
    assert pub.hex().startswith(PUB_PREFIX)
    assert encode_pq_address(pub) == ADDRESS
    pk = pub.hex()
    preimage = (
        pk
        + "1234567890"
        + ""
        + ""
        + ""
        + "0.00000000"
        + "0.00000000"
        + ""
        + ""
        + "ab"
        + (ADDRESS + "1.25000000")
        + "8"
        + ""
        + ""
        + ""
        + ""
        + ""
        + f"|pq:{pk}|"
    )
    assert hashlib.sha256(preimage.encode()).hexdigest() == TX_HASH


def test_c_poc_matches_python_vector():
    poc = Path("/home/t/yada-wallet/pq_poc/pq_keygen_poc")
    if not poc.exists():
        pytest.skip("host C POC binary not present")
    output = subprocess.check_output(
        [str(poc), "yada pq test mnemonic", "1234"], text=True
    )
    pub = re.search(r"^public_key=([0-9a-f]+)$", output, re.M)
    addr = re.search(r"^address=(\S+)$", output, re.M)
    assert pub and pub.group(1).startswith(PUB_PREFIX)
    assert addr and addr.group(1) == ADDRESS
