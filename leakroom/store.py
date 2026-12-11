"""Where a signed-in user's saved record goes. OFF unless the server is configured, so a plain deploy saves nothing.

    LEAKROOM_STORE      "file" (local folder, for development and tests) or "firestore" (Google Cloud). Unset = off.
    LEAKROOM_KEY        a Fernet key. When set, the record is encrypted before it leaves this process, so whoever can read
                        the database (or the folder) still cannot read anyone's transactions without the key.
    LEAKROOM_STORE_DIR  folder for the file store (default .leakroom_store, which is git-ignored).

Firestore is required to have a key: the record holds bank transactions. Without one it stays off and says why.
One record per user, keyed by a hash of their email, so no email appears in a document id.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path

MAX_BLOB_BYTES = 900_000   # Firestore documents top out at 1 MiB


class StoreTooLarge(Exception):
    pass


class StoreUnavailable(Exception):
    """The storage service itself failed (not enabled, no permission, network). Different from a record we cannot decrypt."""


def user_key(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:40]


class Codec:
    """json -> gzip -> (optional) Fernet encryption."""

    def __init__(self, key: str | None):
        self.fernet = None
        if key:
            from cryptography.fernet import Fernet
            self.fernet = Fernet(key.encode())

    @property
    def encrypted(self) -> bool:
        return self.fernet is not None

    def encode(self, rec: dict) -> bytes:
        blob = gzip.compress(json.dumps(rec, separators=(",", ":")).encode())
        blob = self.fernet.encrypt(blob) if self.fernet else blob
        if len(blob) > MAX_BLOB_BYTES:
            raise StoreTooLarge("This is more history than can be saved in one record.")
        return blob

    def decode(self, blob: bytes) -> dict:
        data = self.fernet.decrypt(blob) if self.fernet else blob
        return json.loads(gzip.decompress(data))


class FileBackend:
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)       # only this user account may read saved records

    def get(self, k: str) -> bytes | None:
        p = self.root / f"{k}.bin"
        return p.read_bytes() if p.exists() else None

    def put(self, k: str, blob: bytes) -> None:
        tmp = self.root / f"{k}.tmp"
        tmp.write_bytes(blob)
        tmp.chmod(0o600)
        tmp.replace(self.root / f"{k}.bin")        # a crash mid-write never leaves half a record

    def delete(self, k: str) -> None:
        (self.root / f"{k}.bin").unlink(missing_ok=True)


class FirestoreBackend:
    COLLECTION = "leakroom_users"

    def __init__(self):
        from google.cloud import firestore      # imported here so a deploy without it still starts
        self._fs = firestore
        self.client = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or None)

    def _doc(self, k: str):
        return self.client.collection(self.COLLECTION).document(k)

    def get(self, k: str) -> bytes | None:
        snap = self._doc(k).get()
        return snap.to_dict()["blob"] if snap.exists else None

    def put(self, k: str, blob: bytes) -> None:
        self._doc(k).set({"blob": blob, "updated": self._fs.SERVER_TIMESTAMP})

    def delete(self, k: str) -> None:
        self._doc(k).delete()


class Store:
    def __init__(self, backend, codec: Codec, kind: str):
        self.backend, self.codec, self.kind = backend, codec, kind

    def get(self, email: str) -> dict | None:
        try:
            blob = self.backend.get(user_key(email))
        except Exception as e:
            raise StoreUnavailable(type(e).__name__) from e
        return self.codec.decode(blob) if blob else None     # a failure here means the record cannot be read

    def put(self, email: str, rec: dict) -> None:
        blob = self.codec.encode(rec)                         # may raise StoreTooLarge
        try:
            self.backend.put(user_key(email), blob)
        except Exception as e:
            raise StoreUnavailable(type(e).__name__) from e

    def delete(self, email: str) -> None:
        try:
            self.backend.delete(user_key(email))
        except Exception as e:
            raise StoreUnavailable(type(e).__name__) from e

    def info(self) -> dict:
        return {"enabled": True, "kind": self.kind, "encrypted": self.codec.encrypted}


def make_store() -> tuple[Store | None, str]:
    """(store or None, a plain-words reason when it is off). Never raises: a bad setting must not stop the app."""
    kind = os.environ.get("LEAKROOM_STORE", "").strip().lower()
    key = os.environ.get("LEAKROOM_KEY", "").strip() or None
    if not kind:
        return None, "Saving is not configured on this server."
    try:
        if kind == "file":
            return Store(FileBackend(os.environ.get("LEAKROOM_STORE_DIR", ".leakroom_store")), Codec(key), "file"), ""
        if kind == "firestore":
            if not key:
                return None, "Saving is off: LEAKROOM_KEY is required so saved transactions are encrypted."
            return Store(FirestoreBackend(), Codec(key), "firestore"), ""
        return None, f"Saving is off: unknown LEAKROOM_STORE {kind!r}."
    except Exception as e:
        return None, f"Saving is off: could not start the {kind} store ({type(e).__name__})."
