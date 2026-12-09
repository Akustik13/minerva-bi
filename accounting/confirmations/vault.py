"""Пароль бухгалтерії й відкриття даних.

Пароль бухгалтерії — лише хеш у базі (Django make_password); пускає в розділ «Бухгалтерія», даних не відкриває.
Дані відкриває пароль ключа власника (inbox.key) → ключ даних. Поки розділ відкритий, ключ даних розділено:
    сесія (база):   ключ даних, зашифрований випадковим ключем k1 (+ строк, + людина)
    cookie браузера: k1 (HttpOnly, SameSite=Strict)
Окремо жодна половина нічого не дає; на диск ключ даних у відкритому вигляді не пишеться. Строк — «без дій»
(кожне звернення продовжує), «🔒 Закрити» й вихід з Minerva стирають половину в сесії.
Невдалі спроби — 5 на 15 хв для людини й для адреси (core.shared_cache).
"""
from __future__ import annotations

import base64
import os
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from core.shared_cache import cache
from core.utils import client_ip

from . import crypto

GATE_SESSION = "acc_gate"
DATA_SESSION = "acc_data"
COOKIE = "mv_acc"
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
MIN_GATE_PASSWORD = 8


class VaultError(Exception):
    """Зрозуміла людині причина."""


def vault():
    from accounting.models import PaymentVault
    return PaymentVault.get()


def _minutes(v=None) -> int:
    v = v or vault()
    return max(5, min(int(v.unlock_minutes or 30), 480))


# ── невдалі спроби ─────────────────────────────────────────────────────────────

def _fail_keys(request, kind: str) -> list[str]:
    return [f"acc-fail:{kind}:u{request.user.pk}", f"acc-fail:{kind}:ip{client_ip(request) or '-'}"]


def locked_for(request, kind: str) -> int:
    """Скільки хвилин ще чекати (0 — можна пробувати)."""
    now = time.time()
    for key in _fail_keys(request, kind):
        item = cache.get(key) or {}
        if item.get("n", 0) >= MAX_FAILS and item.get("until", 0) > now:
            return max(1, int((item["until"] - now + 59) // 60))
    return 0


def _note_fail(request, kind: str):
    now = time.time()
    for key in _fail_keys(request, kind):
        item = cache.get(key) or {}
        if item.get("until", 0) <= now:
            item = {"n": 0}
        item["n"] = item.get("n", 0) + 1
        item["until"] = now + LOCK_SECONDS
        cache.set(key, item, LOCK_SECONDS)


def _clear_fails(request, kind: str):
    for key in _fail_keys(request, kind):
        cache.delete(key)


def _audit(request, what: str, ok: bool, **extra):
    try:
        from core.models import AuditLog
        AuditLog.objects.create(
            user=request.user if request.user.is_authenticated else None,
            action=AuditLog.Action.LOGIN if what in ("gate", "data") else AuditLog.Action.SETTINGS,
            object_repr={"gate": "Бухгалтерія: пароль бухгалтерії", "data": "Підтвердження оплат: пароль ключа"}
            .get(what, f"Підтвердження оплат: {what}"),
            ip_address=client_ip(request), extra={"accounting": what, "ok": ok, **extra})
    except Exception:  # noqa: BLE001 — журнал не зупиняє вхід
        pass


# ── пароль бухгалтерії ─────────────────────────────────────────────────────────

def gate_required(v=None) -> bool:
    return bool((v or vault()).gate_hash)


def gate_ok(request) -> bool:
    item = request.session.get(GATE_SESSION) or {}
    if item.get("u") != request.user.pk or float(item.get("until", 0)) < time.time():
        return False
    item["until"] = time.time() + _minutes() * 60
    request.session[GATE_SESSION] = item
    return True


def gate_open(request, password: str):
    wait = locked_for(request, "gate")
    if wait:
        raise VaultError(f"Забагато невдалих спроб. Спробуйте через {wait} хв.")
    v = vault()
    if not v.gate_hash:
        raise VaultError("Пароль бухгалтерії ще не задано.")
    if not password or not check_password(password, v.gate_hash):
        _note_fail(request, "gate")
        _audit(request, "gate", False)
        raise VaultError("Невірний пароль бухгалтерії.")
    _clear_fails(request, "gate")
    request.session[GATE_SESSION] = {"u": request.user.pk, "until": time.time() + _minutes(v) * 60}
    request.session.cycle_key()          # нова сесія після входу в розділ
    _audit(request, "gate", True)


def set_gate_password(request, password: str, repeat: str):
    if len(password or "") < MIN_GATE_PASSWORD:
        raise VaultError(f"Пароль бухгалтерії — щонайменше {MIN_GATE_PASSWORD} символів.")
    if password != repeat:
        raise VaultError("Паролі не збігаються.")
    from accounting.models import PaymentVault
    PaymentVault.get()
    PaymentVault.objects.filter(pk=1).update(gate_hash=make_password(password), gate_set_at=timezone.now())
    request.session[GATE_SESSION] = {"u": request.user.pk, "until": time.time() + _minutes() * 60}
    _audit(request, "gate_password", True)


def close(request, gate: bool = False):
    request.session.pop(DATA_SESSION, None)
    if gate:
        request.session.pop(GATE_SESSION, None)


# ── дані (пароль ключа) ───────────────────────────────────────────────────────

def _open_secret(v, password: str):
    if not v.key_file:
        raise VaultError("Ключ ще не завантажено.")
    try:
        return crypto.open_key(crypto.parse_key_file(v.key_file), password)
    except crypto.CryptoError as e:
        raise VaultError(str(e))


def data_open(request, password: str) -> str:
    """Пароль ключа → ключ даних у сесії (половина) і значення cookie (друга половина)."""
    wait = locked_for(request, "data")
    if wait:
        raise VaultError(f"Забагато невдалих спроб. Спробуйте через {wait} хв.")
    v = vault()
    if not v.has_key:
        raise VaultError("Ключ ще не завантажено.")
    try:
        secret = _open_secret(v, password)
        dek = crypto.unwrap_data_key(v.data_key, secret)
    except (VaultError, crypto.CryptoError) as e:
        _note_fail(request, "data")
        _audit(request, "data", False)
        raise VaultError(str(e))
    _clear_fails(request, "data")
    _remember_secret(v, dek, secret)
    k1 = os.urandom(32)
    nonce = os.urandom(12)
    sealed = ChaCha20Poly1305(k1).encrypt(nonce, dek, f"u{request.user.pk}".encode())
    request.session[DATA_SESSION] = {"u": request.user.pk, "n": crypto.b64(nonce), "c": crypto.b64(sealed),
                                     "until": time.time() + _minutes(v) * 60, "check": crypto.check_value(dek)}
    _audit(request, "data", True)
    return base64.urlsafe_b64encode(k1).decode("ascii")


def set_cookie(response, request, value: str):
    response.set_cookie(COOKIE, value, httponly=True, samesite="Strict", secure=request.is_secure(), path="/")


def data_key(request) -> bytes | None:
    """Ключ даних, якщо розділ відкритий цією людиною в цьому браузері; інакше None."""
    item = request.session.get(DATA_SESSION) or {}
    raw = request.COOKIES.get(COOKIE, "")
    if not item or not raw or item.get("u") != request.user.pk or float(item.get("until", 0)) < time.time():
        return None
    try:
        k1 = base64.urlsafe_b64decode(raw.encode("ascii"))
        dek = ChaCha20Poly1305(k1).decrypt(crypto.unb64(item["n"]), crypto.unb64(item["c"]),
                                           f"u{request.user.pk}".encode())
    except (InvalidTag, ValueError, KeyError, TypeError):
        return None
    if len(dek) != 32:
        return None
    item["until"] = time.time() + _minutes() * 60
    request.session[DATA_SESSION] = item
    return dek


def data_until(request) -> float:
    return float((request.session.get(DATA_SESSION) or {}).get("until", 0))


def _remember_secret(v, dek: bytes, secret):
    """Приватний ключ — у зв'язку ключів, зашифрованій ключем даних: поки розділ відкритий, нові файли з сайту
    розшифровуються без повторного пароля. Кілька ключів (після заміни inbox.key) — усі."""
    ring = keyring(v, dek)
    kid = crypto.key_id(crypto.raw_public(secret.public_key())).hex()
    if kid not in ring:
        ring[kid] = crypto.b64(crypto.raw_secret(secret))
        _save_keyring(dek, ring)


def keyring(v, dek: bytes) -> dict:
    if not v.keyring:
        return {}
    try:
        ring = crypto.decrypt_obj(dek, "keyring", "1", v.keyring)
    except crypto.CryptoError:
        return {}
    return ring if isinstance(ring, dict) else {}


def _save_keyring(dek: bytes, ring: dict):
    from accounting.models import PaymentVault
    PaymentVault.objects.filter(pk=1).update(keyring=crypto.encrypt_obj(dek, "keyring", "1", ring))


def secrets(v, dek: bytes) -> dict:
    """{key_id: приватний ключ X25519} зі зв'язки."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    out = {}
    for kid, raw in keyring(v, dek).items():
        try:
            out[kid] = X25519PrivateKey.from_private_bytes(crypto.unb64(raw))
        except (ValueError, TypeError):
            continue
    return out


# ── ключ власника: перший раз і заміна ────────────────────────────────────────

def install_key(request, key_text: str, password: str, old_password: str = ""):
    """Завантажити inbox.key. Перший раз — Minerva створює ключ даних і закриває його цим ключем.
    Заміна ключа — потрібен і пароль поточного ключа: ключ даних перешифровується новим ключем, записи — ні."""
    try:
        data = crypto.parse_key_file(key_text)
        secret = crypto.open_key(data, password)
    except crypto.CryptoError as e:
        raise VaultError(str(e))
    public = crypto.unb64(data["public"])
    from accounting.models import PaymentVault
    with transaction.atomic():
        v = PaymentVault.objects.select_for_update().get(pk=PaymentVault.get().pk)
        if v.data_key:
            if v.key_id == data["key_id"]:
                dek = crypto.unwrap_data_key(v.data_key, secret)
            else:
                if not old_password:
                    raise VaultError("Це інший ключ. Щоб замінити ключ, введіть ще й пароль поточного ключа.")
                try:
                    old_secret = _open_secret(v, old_password)
                    dek = crypto.unwrap_data_key(v.data_key, old_secret)
                except (VaultError, crypto.CryptoError) as e:
                    _audit(request, "key", False)
                    raise VaultError(f"Поточний ключ: {e}")
                _remember_secret(v, dek, old_secret)
                v.refresh_from_db()
        else:
            dek = crypto.new_data_key()
        v.key_file = key_text.strip()
        v.key_id = data["key_id"]
        v.key_set_at = timezone.now()
        v.data_key = crypto.wrap_data_key(dek, public)
        v.save(update_fields=["key_file", "key_id", "key_set_at", "data_key"])
        _remember_secret(v, dek, secret)
    _audit(request, "key", True, key_id=data["key_id"])
    return dek
