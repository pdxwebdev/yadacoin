"""Post-quantum signature proofs bound to a YadaCoin PQ address."""

from yadacoin.core import pqcrypto
from yadacoin.core.pqaddress import (
    PQAddressError,
    encode_pq_address,
    is_pq_address,
)


class PQSignatureError(ValueError):
    pass


class PQSignatureProof:
    """An ML-DSA public key and signature bound to a ``yada1`` address."""

    def __init__(self, public_key: str, signature: str):
        if not isinstance(public_key, str) or not public_key:
            raise PQSignatureError("public_key must be a hex string")
        if not isinstance(signature, str) or not signature:
            raise PQSignatureError("signature must be a base64 string")
        self.public_key = public_key
        self.signature = signature

    @property
    def address(self) -> str:
        try:
            return encode_pq_address(bytes.fromhex(self.public_key))
        except (ValueError, PQAddressError) as exc:
            raise PQSignatureError(str(exc))

    @classmethod
    def sign(cls, message: bytes, private_key, public_key: bytes = None):
        public = (
            bytes(public_key)
            if public_key is not None
            else pqcrypto.mldsa_public_key_bytes(private_key)
        )
        return cls(
            public_key=public.hex(),
            signature=pqcrypto.mldsa_sign(message, private_key),
        )

    def verify(self, message: bytes, address: str = None) -> bool:
        try:
            if address is not None:
                if not is_pq_address(address):
                    return False
                if self.address != address:
                    return False
            return pqcrypto.mldsa_verify(
                self.signature, message, bytes.fromhex(self.public_key)
            )
        except (ValueError, PQAddressError, TypeError):
            return False

    def to_dict(self) -> dict:
        return {
            "public_key": self.public_key,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data) -> "PQSignatureProof":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            raise PQSignatureError("proof must be a dict")
        return cls(
            public_key=data.get("public_key", ""),
            signature=data.get("signature", ""),
        )

    def __repr__(self):
        return f"PQSignatureProof(address={self.address!r})"
