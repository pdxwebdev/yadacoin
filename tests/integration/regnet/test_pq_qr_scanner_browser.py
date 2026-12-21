import base64
import hashlib
import json
import os
import socket
import subprocess
import time
import urllib.request
import zlib
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("YADA_REGNET") != "1",
    reason="set YADA_REGNET=1 to run live regnet scenarios",
)

APP_DIR = Path("/home/t/yadakeyeventwallet")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _frames(key_bytes, address, pre, twice, prev, rotation, session):
    frames = [
        f"YADA-PQ1|H|{session}|21|mldsa65|{rotation}|{len(key_bytes)}|{_b64url(hashlib.sha256(key_bytes).digest())}",
        f"YADA-PQ1|M|{session}|{address}|{pre}|{twice}|{prev}",
    ]
    total = (len(key_bytes) + 191) // 192
    for idx in range(total):
        chunk = key_bytes[idx * 192 : (idx + 1) * 192]
        frames.append(
            f"YADA-PQ1|D|{session}|{idx}/{total}|{_b64url(chunk)}|{zlib.crc32(chunk) & 0xffffffff:08x}"
        )
    return frames


def _qr_svg_data_url(text):
    import io

    import qrcode
    import qrcode.image.svg

    image = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage)
    buffer = io.BytesIO()
    image.save(buffer)
    return "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode()


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_pq_frames_scan_through_real_browser_capture():
    playwright = pytest.importorskip("playwright.sync_api")
    if not APP_DIR.exists():
        pytest.skip("yadakeyeventwallet checkout not present")

    from yadacoin.core import pqcrypto
    from yadacoin.core.pqaddress import encode_pq_address

    seed = bytes(range(32))
    pre_seed = bytes([31]) * 32
    twice_seed = bytes([32]) * 32
    node_script = """
import { ml_dsa65 } from "@noble/post-quantum/ml-dsa.js";
import { encodePQFrames, pqAddressFromPublicKey } from "./src/shared/pqQr.js";
const key = ml_dsa65.keygen(Buffer.from(process.argv[1], "hex"));
const pre = ml_dsa65.keygen(Buffer.from(process.argv[2], "hex"));
const twice = ml_dsa65.keygen(Buffer.from(process.argv[3], "hex"));
const address = pqAddressFromPublicKey(key.publicKey);
const frames = encodePQFrames({
  session: "a1b2c3d4",
  keyBytes: key.secretKey,
  address,
  prerotatedKeyHash: pqAddressFromPublicKey(pre.publicKey),
  twicePrerotatedKeyHash: pqAddressFromPublicKey(twice.publicKey),
  prevPublicKeyHash: "",
  rotation: 0,
});
console.log(JSON.stringify({ address, keyHex: Buffer.from(key.secretKey).toString("hex"), frames }));
"""
    generated = json.loads(
        subprocess.check_output(
            [
                "node",
                "--input-type=module",
                "-e",
                node_script,
                seed.hex(),
                pre_seed.hex(),
                twice_seed.hex(),
            ],
            cwd=str(APP_DIR),
            text=True,
        )
    )
    frames = generated["frames"]
    address = generated["address"]
    key_hex = generated["keyHex"]
    _, pub = pqcrypto.pq_keypair_from_seed(seed)
    assert encode_pq_address(pub) == address
    assert len(frames) == 23
    qr_urls = [_qr_svg_data_url(frame) for frame in frames]

    port = _free_port()
    env = dict(os.environ)
    env["VITE_API_URL"] = "http://127.0.0.1:1"
    proc = subprocess.Popen(
        ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(APP_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        import ssl

        ssl_ctx = ssl._create_unverified_context()
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                urllib.request.urlopen(
                    f"https://127.0.0.1:{port}/wallet/tests/pq-scanner-test.html",
                    timeout=2,
                    context=ssl_ctx,
                ).read()
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise AssertionError("Vite dev server did not start")

        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(ignore_https_errors=True)
            page = context.new_page()
            page.goto(f"https://127.0.0.1:{port}/wallet/tests/pq-scanner-test.html")
            page.evaluate("(urls) => window.__setPQFrames(urls)", qr_urls)
            result = page.evaluate("() => window.__runPQScan()")
            parsed = page.evaluate(
                "async (value) => { const m = await import('/wallet/src/shared/pqQr.js'); return m.parseSerializedPQPayload(value); }",
                result,
            )
            assert parsed["address"] == address
            assert parsed["keyHex"] == key_hex
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
