"""Шифрування підтверджень оплат.

Файл із сайту (його пише private/inbox-export.php, той самий формат читає C:\\Kontoauszug\\tools\\inbox_crypto.py):
    MAGIC "SVBX1" (5) | key_id (8) | ephemeral public key (32) | nonce (12) | ciphertext + tag (16)
    shared = X25519(ephemeral, recipient public), key = BLAKE2b-256(shared || eph public || recipient public)
    ChaCha20-Poly1305 IETF, aad = 57 байт заголовка; key_id = перші 8 байт SHA-256(recipient public)

Ключ власника (inbox.key) — JSON "sevskiy-bank-key": публічний ключ відкрито, приватний — зашифрований паролем
(scrypt N=2^15, r=8, p=1 → ChaCha20-Poly1305). Minerva зберігає файл як є; пароль не зберігається ніде.

Ключ даних бази (32 випадкові байти) створює Minerva. У базі — лише зашифрований публічним ключем власника (той самий
SVBX1), тож відкривається лише inbox.key + пароль. Записи й правила шифруються ключем даних:
    nonce (12) | ChaCha20-Poly1305(підключ, aad = "minerva-acc1|<вид>|<ідентифікатор>")
Відбиток операції для захисту від повторів — keyed BLAKE2b (без ключа даних нічого не означає).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"SVBX1"
HEADER_LEN = len(MAGIC) + 8 + 32 + 12          # 57
KEY_FORMAT = "sevskiy-bank-key"
STATEMENT_FORMAT = "sevskiy-bank-statement"
DATA_KEY_FORMAT = "minerva-accounting-data-key"
MAX_SCRYPT_N = 2 ** 20                          # чужий файл ключа не змусить сервер рахувати вічно


class CryptoError(Exception):
    """Зрозуміла людині помилка, без технічних подробиць і без вмісту."""


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: str) -> bytes:
    return base64.b64decode(str(text).encode("ascii"), validate=True)


def raw_public(public: X25519PublicKey) -> bytes:
    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def raw_secret(secret: X25519PrivateKey) -> bytes:
    return secret.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())


def key_id(public_raw: bytes) -> bytes:
    return hashlib.sha256(public_raw).digest()[:8]


def _derive(shared: bytes, eph_public: bytes, recipient_public: bytes) -> bytes:
    return hashlib.blake2b(shared + eph_public + recipient_public, digest_size=32).digest()


# ── ключ власника (inbox.key) ──────────────────────────────────────────────────

def parse_key_file(text: str) -> dict:
    """Вміст inbox.key → dict. Лише ключ, захищений паролем (незахищений приватний ключ у базу не кладемо)."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise CryptoError("Це не файл ключа (inbox.key).")
    if not isinstance(data, dict) or data.get("format") != KEY_FORMAT or data.get("version") != 1:
        raise CryptoError("Це не файл ключа (inbox.key).")
    if not data.get("protected"):
        raise CryptoError("Ключ без пароля не приймається: створіть ключ із паролем (make_keys.bat).")
    try:
        public = unb64(data["public"])
        kdf = data["kdf"]
        if kdf.get("name") != "scrypt" or not (2 <= int(kdf["n"]) <= MAX_SCRYPT_N) or int(kdf["r"]) > 32 \
                or int(kdf["p"]) > 16:
            raise CryptoError("Невідомий спосіб захисту ключа.")
        unb64(kdf["salt"]), unb64(data["nonce"]), unb64(data["secret_enc"])
    except (KeyError, ValueError, TypeError):
        raise CryptoError("Файл ключа пошкоджений.")
    if len(public) != 32 or str(data.get("key_id")) != key_id(public).hex():
        raise CryptoError("Файл ключа пошкоджений.")
    return data


def open_key(data: dict, passphrase: str) -> X25519PrivateKey:
    """Приватний ключ з inbox.key паролем (CryptoError — невірний пароль або пошкоджений файл)."""
    try:
        kdf = data["kdf"]
        wrapping = Scrypt(salt=unb64(kdf["salt"]), length=32, n=int(kdf["n"]), r=int(kdf["r"]),
                          p=int(kdf["p"])).derive((passphrase or "").encode("utf-8"))
        sec = ChaCha20Poly1305(wrapping).decrypt(unb64(data["nonce"]), unb64(data["secret_enc"]),
                                                 str(data["key_id"]).encode("ascii"))
        secret = X25519PrivateKey.from_private_bytes(sec)
    except InvalidTag:
        raise CryptoError("Невірний пароль ключа.")
    except (KeyError, ValueError, TypeError):
        raise CryptoError("Файл ключа пошкоджений.")
    if raw_public(secret.public_key()) != unb64(data["public"]):
        raise CryptoError("Файл ключа пошкоджений.")
    return secret


# ── SVBX1: файли сайту й ключ даних ───────────────────────────────────────────

def seal(plain: bytes, recipient_public: bytes) -> bytes:
    """Зашифрувати публічним ключем — так само, як сайт (PHP libsodium)."""
    eph = X25519PrivateKey.generate()
    eph_public = raw_public(eph.public_key())
    shared = eph.exchange(X25519PublicKey.from_public_bytes(recipient_public))
    nonce = os.urandom(12)
    header = MAGIC + key_id(recipient_public) + eph_public + nonce
    return header + ChaCha20Poly1305(_derive(shared, eph_public, recipient_public)).encrypt(nonce, plain, header)


def file_key_id(blob: bytes) -> str:
    """key_id із заголовка файлу ('' — не наш формат)."""
    if len(blob) < HEADER_LEN + 16 or not blob.startswith(MAGIC):
        return ""
    return blob[5:13].hex()


def unseal(blob: bytes, secret: X25519PrivateKey) -> bytes:
    if not file_key_id(blob):
        raise CryptoError("Це не зашифрований файл підтверджень (SVBX1).")
    header, body = blob[:HEADER_LEN], blob[HEADER_LEN:]
    eph_public, nonce = header[13:45], header[45:57]
    recipient_public = raw_public(secret.public_key())
    if header[5:13] != key_id(recipient_public):
        raise CryptoError("Файл зашифровано іншим ключем.")
    try:
        shared = secret.exchange(X25519PublicKey.from_public_bytes(eph_public))
        return ChaCha20Poly1305(_derive(shared, eph_public, recipient_public)).decrypt(nonce, body, header)
    except (InvalidTag, ValueError):
        raise CryptoError("Файл пошкоджений або змінений.")


def read_statement(blob: bytes, secret: X25519PrivateKey) -> dict:
    try:
        doc = json.loads(unseal(blob, secret).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CryptoError("Усередині файлу — не підтвердження оплат.")
    if not isinstance(doc, dict) or doc.get("format") != STATEMENT_FORMAT:
        raise CryptoError("Усередині файлу — не підтвердження оплат.")
    if not isinstance(doc.get("bookings") or [], list):
        raise CryptoError("Усередині файлу — не підтвердження оплат.")
    return doc


def new_data_key() -> bytes:
    return os.urandom(32)


def wrap_data_key(dek: bytes, recipient_public: bytes) -> bytes:
    return seal(json.dumps({"format": DATA_KEY_FORMAT, "version": 1, "key": b64(dek)}).encode("ascii"),
                recipient_public)


def unwrap_data_key(blob: bytes, secret: X25519PrivateKey) -> bytes:
    try:
        doc = json.loads(unseal(bytes(blob), secret).decode("ascii"))
        dek = unb64(doc["key"]) if doc.get("format") == DATA_KEY_FORMAT else b""
    except CryptoError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        dek = b""
    if len(dek) != 32:
        raise CryptoError("Ключ даних пошкоджений.")
    return dek


# ── записи в базі (ключ даних) ────────────────────────────────────────────────

def _subkey(dek: bytes, purpose: bytes) -> bytes:
    return hashlib.blake2b(purpose, key=dek, digest_size=32, person=b"minerva-acc1").digest()


def encrypt_obj(dek: bytes, kind: str, ident: str, obj) -> bytes:
    nonce = os.urandom(12)
    aad = f"minerva-acc1|{kind}|{ident}".encode("utf-8")
    plain = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return nonce + ChaCha20Poly1305(_subkey(dek, b"enc")).encrypt(nonce, plain, aad)


def decrypt_obj(dek: bytes, kind: str, ident: str, blob):
    blob = bytes(blob or b"")
    if len(blob) < 12 + 16:
        raise CryptoError("Запис пошкоджений.")
    aad = f"minerva-acc1|{kind}|{ident}".encode("utf-8")
    try:
        plain = ChaCha20Poly1305(_subkey(dek, b"enc")).decrypt(blob[:12], blob[12:], aad)
    except InvalidTag:
        raise CryptoError("Запис не відкривається цим ключем даних.")
    return json.loads(plain.decode("utf-8"))


def fingerprint(dek: bytes, canonical: str) -> str:
    return hashlib.blake2b(canonical.encode("utf-8"), key=_subkey(dek, b"fp"), digest_size=16).hexdigest()


def check_value(dek: bytes) -> str:
    """Короткий відбиток ключа даних — перевірити, що сесія тримає саме його (не секрет)."""
    return hashlib.blake2b(b"check", key=_subkey(dek, b"check"), digest_size=8).hexdigest()
