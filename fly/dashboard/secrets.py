"""Dashboard-only secrets. No plaintext fallback, per-process transport key."""

from base64 import b64decode, b64encode
import json
from threading import Lock

from fly.model import check, keys


def _encode(data):
    return b64encode(data).decode("ascii")


def _decode(value):
    check(isinstance(value, str), "INVALID_ENVELOPE")
    return b64decode(value, validate=True)


def _context(fields):
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")


def encrypt(data, key, fields):
    from Crypto.Cipher import AES
    from Crypto.Random import get_random_bytes

    iv = get_random_bytes(12)
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    cipher.update(_context(fields))
    body, tag = cipher.encrypt_and_digest(data.encode("utf-8"))
    return dict(iv=_encode(iv), ciphertext=_encode(body + tag))


def decrypt(envelope, key, fields):
    from Crypto.Cipher import AES

    iv, body = _decode(envelope["iv"]), _decode(envelope["ciphertext"])
    check(len(key) == 32 and len(iv) == 12 and 16 < len(body) <= 4112, "INVALID_ENVELOPE")
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    cipher.update(_context(fields))
    return cipher.decrypt_and_verify(body[:-16], body[-16:]).decode("utf-8")


class WrappingKey:
    def __init__(self):
        self._lock = Lock()
        self._key = None

    def public(self):
        from Crypto.PublicKey import RSA

        with self._lock:
            if self._key is None:
                self._key = RSA.generate(2048)
            return {"spki": _encode(self._key.public_key().export_key(format="DER"))}

    def unseal(self, body):
        from Crypto.Cipher import PKCS1_OAEP
        from Crypto.Hash import SHA256

        fields = dict(body)
        envelope = fields.pop("envelope")
        try:
            keys(envelope, "wrapped iv ciphertext")
            check(self._key is not None, "EXPIRED_ENVELOPE")
            cipher = PKCS1_OAEP.new(self._key, hashAlgo=SHA256)
            return decrypt(envelope, cipher.decrypt(_decode(envelope["wrapped"])), fields)
        except (TypeError, ValueError, IndexError):
            raise ValueError("INVALID_ENVELOPE") from None
