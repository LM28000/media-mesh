"""Identifiant de source : doit rester identique à gateway/app/library.py:source_id."""

from __future__ import annotations

import hashlib
import uuid

SOURCE_NAMESPACE = uuid.UUID("6f1c2a4e-8d3b-4f5a-9c7e-2b1d0e9f8a71")
HASH_CHUNK = 4 * 1024 * 1024


def source_id(node_id: str, rel_path: str) -> str:
    return str(uuid.uuid5(SOURCE_NAMESPACE, f"{node_id}:{rel_path}"))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()
