"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

# Secret announcement — on-chain anchor for a secretvault record.
#
# Wire format: {"secret": {...}}
#
# The ciphertext lives on Sia (private, no share key); this announcement
# commits the chain of versions: secret_id, version, content_hash (sha256 of
# the canonical ciphertext envelope), owner, key_version, acl_root, the
# transaction id of the version it supersedes, and the tombstone flag.
#
# Every field is part of to_string() (the relationship_hash preimage), and
# unknown extra fields, when present, are appended as canonical JSON so they
# are committed too.  No plaintext and no key material is ever placed here.

from __future__ import annotations

import json
import re

SECRET_ANNOUNCEMENT_KEY = "secret"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_REF_LEN = 256
_MAX_OWNER_LEN = 512

_PAYLOAD_KEYS = (
    "secret_id",
    "version",
    "content_hash",
    "owner",
    "key_version",
    "acl_root",
    "supersedes",
    "tombstone",
)
_REQUIRED_KEYS = frozenset(
    ("secret_id", "version", "content_hash", "owner", "key_version")
)


class SecretAnnouncementError(ValueError):
    pass


def _valid_ref(value, *, allow_empty=False, max_len=_MAX_REF_LEN) -> bool:
    if value is None:
        return allow_empty
    if not isinstance(value, str):
        return False
    if value == "":
        return allow_empty
    if len(value) > max_len:
        return False
    if "|" in value:
        return False
    return not any(ch.isspace() for ch in value)


def _require_int(value, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SecretAnnouncementError(f"{name} must be an integer")
    if value < minimum:
        raise SecretAnnouncementError(f"{name} must be >= {minimum}")
    return value


class SecretAnnouncement:
    """On-chain anchor for one version of a vault secret.

    Fields
    ------
    secret_id     : vault secret identifier (e.g. ``sec_...``)
    version       : positive integer version within the secret's chain
    content_hash  : lowercase hex sha256 of the canonical ciphertext envelope
    owner         : identity that owns/anchored the secret (username or address)
    key_version   : KEL rotation index used at seal time (>= 0)
    acl_root      : optional access-control commitment ("" when unused)
    supersedes    : optional transaction id of the previous anchor version
    tombstone     : True marks the version deleted (revoked)
    """

    RELATIONSHIP_KEY = SECRET_ANNOUNCEMENT_KEY

    def __init__(
        self,
        secret_id,
        version,
        content_hash,
        owner,
        key_version,
        acl_root="",
        supersedes="",
        tombstone=False,
        **kwargs,
    ):
        if not _valid_ref(secret_id):
            raise SecretAnnouncementError("secret_id is invalid")
        version = _require_int(version, "version", minimum=1)
        if not isinstance(content_hash, str) or not _HEX64_RE.match(content_hash):
            raise SecretAnnouncementError(
                "content_hash must be a 64-character lowercase hex sha256"
            )
        if not _valid_ref(owner, max_len=_MAX_OWNER_LEN):
            raise SecretAnnouncementError("owner is invalid")
        key_version = _require_int(key_version, "key_version", minimum=0)
        if acl_root is None:
            acl_root = ""
        if not _valid_ref(acl_root, allow_empty=True):
            raise SecretAnnouncementError("acl_root is invalid")
        if supersedes is None:
            supersedes = ""
        if not _valid_ref(supersedes, allow_empty=True):
            raise SecretAnnouncementError("supersedes is invalid")
        if not isinstance(tombstone, bool):
            raise SecretAnnouncementError("tombstone must be a bool")
        for key in kwargs:
            if not isinstance(key, str) or not key:
                raise SecretAnnouncementError("extra field name is invalid")

        self.secret_id = secret_id
        self.version = version
        self.content_hash = content_hash
        self.owner = owner
        self.key_version = key_version
        self.acl_root = acl_root
        self.supersedes = supersedes
        self.tombstone = tombstone
        self.extra_fields = dict(kwargs)

    @staticmethod
    def from_dict(data: dict) -> "SecretAnnouncement":
        if not isinstance(data, dict):
            raise SecretAnnouncementError("data must be a dict")
        missing = sorted(_REQUIRED_KEYS - set(data))
        if missing:
            raise SecretAnnouncementError(f"{missing[0]} field is required")
        return SecretAnnouncement(**data)

    @staticmethod
    def from_relationship(rel: dict) -> "SecretAnnouncement":
        if (
            not isinstance(rel, dict)
            or SecretAnnouncement.RELATIONSHIP_KEY not in rel
        ):
            raise SecretAnnouncementError(
                "relationship does not contain a 'secret' key"
            )
        return SecretAnnouncement.from_dict(
            rel[SecretAnnouncement.RELATIONSHIP_KEY]
        )

    def to_dict(self) -> dict:
        result = {
            "secret_id": self.secret_id,
            "version": self.version,
            "content_hash": self.content_hash,
            "owner": self.owner,
            "key_version": self.key_version,
            "acl_root": self.acl_root,
            "supersedes": self.supersedes,
            "tombstone": self.tombstone,
        }
        if self.extra_fields:
            result.update(self.extra_fields)
        return result

    def to_string(self) -> str:
        """Deterministic preimage for the relationship_hash.

        All anchor fields are covered; optional strings default to "" so the
        preimage is stable.  Unknown extra fields are appended as canonical
        JSON so they are committed (and therefore authenticated) too.
        """
        base = "|".join(
            (
                self.secret_id,
                str(self.version),
                self.content_hash,
                self.owner,
                str(self.key_version),
                self.acl_root,
                self.supersedes,
                "1" if self.tombstone else "0",
            )
        )
        if self.extra_fields:
            return base + "|" + json.dumps(
                self.extra_fields, sort_keys=True, separators=(",", ":")
            )
        return base

    def __repr__(self) -> str:
        return (
            f"SecretAnnouncement(secret_id={self.secret_id!r}, "
            f"version={self.version!r}, tombstone={self.tombstone!r})"
        )
