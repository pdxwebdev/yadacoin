"""Bech32m post-quantum addresses for YadaCoin.

A PQ address is a typed, checksummed hash of an ML-DSA-65 public key:

    yada1<bech32m(version || sha256(domain || 0x00 || public_key))>

The address does not embed the public key. The spender reveals the public key
in its witness; the verifier hashes it and compares it to the address. The
``version`` byte leaves room for future address/hash algorithms.
"""

import hashlib

PQ_ADDRESS_HRP = "yada"
PQ_ADDRESS_VERSION = 1
PQ_ADDRESS_HASH_SIZE = 32
PQ_ADDRESS_PAYLOAD_SIZE = 1 + PQ_ADDRESS_HASH_SIZE
PQ_ADDRESS_MAX_LENGTH = 90
PQ_PUBLIC_KEY_SIZE = 1952
_PQ_ADDRESS_DOMAIN = b"yadacoin/pq-address/v1"

_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32M_CONST = 0x2BC830A3
_BECH32_GENERATOR = (
    0x3B6A57B2,
    0x26508E6D,
    0x1EA119FA,
    0x3D4233DD,
    0x2A1462B3,
)


class PQAddressError(ValueError):
    pass


def _polymod(values):
    checksum = 1
    for value in values:
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index in range(5):
            if (top >> index) & 1:
                checksum ^= _BECH32_GENERATOR[index]
    return checksum


def _hrp_expand(hrp):
    return [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]


def _convert_bits(data, from_bits, to_bits, pad):
    accumulator = 0
    bits = 0
    result = []
    max_value = (1 << to_bits) - 1
    max_accumulator = (1 << (from_bits + to_bits - 1)) - 1
    for value in data:
        if value < 0 or (value >> from_bits):
            raise PQAddressError("invalid data value")
        accumulator = ((accumulator << from_bits) | value) & max_accumulator
        bits += from_bits
        while bits >= to_bits:
            bits -= to_bits
            result.append((accumulator >> bits) & max_value)
    if pad:
        if bits:
            result.append((accumulator << (to_bits - bits)) & max_value)
    elif bits >= from_bits or ((accumulator << (to_bits - bits)) & max_value):
        raise PQAddressError("invalid padding")
    return result


def _create_checksum(hrp, data):
    values = _hrp_expand(hrp) + list(data) + [0, 0, 0, 0, 0, 0]
    polymod = _polymod(values) ^ _BECH32M_CONST
    return [(polymod >> (5 * (5 - index))) & 31 for index in range(6)]


def _bech32m_encode(hrp, data):
    combined = list(data) + _create_checksum(hrp, data)
    return hrp + "1" + "".join(_BECH32_CHARSET[value] for value in combined)


def _bech32m_decode(address):
    if not isinstance(address, str):
        raise PQAddressError("address must be a string")
    if len(address) > PQ_ADDRESS_MAX_LENGTH:
        raise PQAddressError("address too long")
    if address.lower() != address and address.upper() != address:
        raise PQAddressError("mixed case address")
    address = address.lower()
    separator = address.rfind("1")
    if separator < 1 or separator + 7 > len(address):
        raise PQAddressError("invalid address separator")
    hrp = address[:separator]
    data = address[separator + 1 :]
    try:
        values = [_BECH32_CHARSET.index(char) for char in data]
    except ValueError:
        raise PQAddressError("invalid address character")
    if _polymod(_hrp_expand(hrp) + values) ^ _BECH32M_CONST:
        raise PQAddressError("invalid checksum")
    payload = _convert_bits(values[:-6], 5, 8, False)
    return hrp, bytes(payload)


def pq_public_key_hash(public_key):
    """Return the 32-byte PQ address hash for an ML-DSA-65 public key."""
    if isinstance(public_key, str):
        try:
            public_key = bytes.fromhex(public_key)
        except ValueError:
            raise PQAddressError("public key must be bytes or hex")
    if not isinstance(public_key, (bytes, bytearray)):
        raise PQAddressError("public key must be bytes or hex")
    if len(public_key) != PQ_PUBLIC_KEY_SIZE:
        raise PQAddressError(
            "ML-DSA-65 public key must be {} bytes".format(PQ_PUBLIC_KEY_SIZE)
        )
    return hashlib.sha256(_PQ_ADDRESS_DOMAIN + b"\x00" + bytes(public_key)).digest()


def encode_pq_address(public_key, version=PQ_ADDRESS_VERSION):
    if version != PQ_ADDRESS_VERSION:
        raise PQAddressError("unsupported PQ address version")
    payload = bytes([version]) + pq_public_key_hash(public_key)
    words = _convert_bits(payload, 8, 5, True)
    return _bech32m_encode(PQ_ADDRESS_HRP, words)


def decode_pq_address(address):
    hrp, payload = _bech32m_decode(address)
    if hrp != PQ_ADDRESS_HRP:
        raise PQAddressError("wrong address prefix")
    if len(payload) != PQ_ADDRESS_PAYLOAD_SIZE:
        raise PQAddressError("invalid PQ address payload")
    version = payload[0]
    if version != PQ_ADDRESS_VERSION:
        raise PQAddressError("unsupported PQ address version")
    return {
        "version": version,
        "key_hash": payload[1:].hex(),
        "hrp": hrp,
    }


def is_pq_address(address):
    try:
        decode_pq_address(address)
        return True
    except (PQAddressError, TypeError):
        return False


def verify_pq_address(address, public_key):
    try:
        decoded = decode_pq_address(address)
    except (PQAddressError, TypeError):
        return False
    return decoded["key_hash"] == pq_public_key_hash(public_key).hex()


def address_key_type(address):
    """Return 'pq' for yada1 addresses and 'secp' for unprefixed legacy ones."""
    if not isinstance(address, str) or not address:
        raise PQAddressError("address must be a non-empty string")
    return "pq" if is_pq_address(address) else "secp"


def validate_upgrade_sequence(addresses):
    """Reject secp precommitments after a PQ address has appeared."""
    upgraded = False
    for address in addresses:
        kind = address_key_type(address)
        if kind == "secp" and upgraded:
            raise PQAddressError(
                "secp precommitment after PQ upgrade is not allowed"
            )
        if kind == "pq":
            upgraded = True
    return upgraded
