"""Забрати нові зашифровані файли підтверджень оплат із сайту (пароль не потрібен — файли лишаються зашифрованими).

Сайт: <адреса вебхука сайту з «webhook.php» → «confirmations.php»>, POST, підпис X-Minerva-Signature тим самим
секретом, що й вебхук сайту (api.webhooks.sign). {"action": "list"} → назви, розміри, SHA-256; {"action": "get",
"name": …} → файл (base64). У базу файл потрапляє як є; SHA-256 і заголовок SVBX1 перевіряються.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import timedelta

import requests
from django.db.models import Q
from django.utils import timezone

from . import crypto

NAME_RE = re.compile(r"^\d{8}-\d{6}\.enc$")
TIMEOUT = 30
MAX_PER_RUN = 300
MAX_BYTES = 8_000_000
STALE_MINUTES = 10
HOOK_TAIL = "/api/shop/webhook.php"


class FetchError(Exception):
    pass


def site_hooks():
    from api.models import Webhook
    return [h for h in Webhook.objects.filter(is_active=True).order_by("pk") if h.url.endswith(HOOK_TAIL)]


def hook_for(v):
    if v.webhook_id and v.webhook and v.webhook.is_active:
        return v.webhook
    hooks = site_hooks()
    return hooks[0] if len(hooks) == 1 else None


def endpoint(hook) -> str:
    return hook.url[: -len("webhook.php")] + "confirmations.php"


def _post(hook, payload: dict) -> dict:
    from api.webhooks import sign, unsafe_target
    url = endpoint(hook)
    if not url.startswith("https://") and not url.startswith("http://"):
        raise FetchError("Некоректна адреса сайту.")
    why = unsafe_target(url, allow_private=True)
    if why:
        raise FetchError(why)
    body = json.dumps(payload, separators=(",", ":"))
    try:
        r = requests.post(url, data=body.encode("ascii"), timeout=TIMEOUT, allow_redirects=False,
                          headers={"Content-Type": "application/json", "X-Minerva-Signature": sign(hook.secret, body),
                                   "User-Agent": "Minerva"})
    except requests.RequestException as e:
        raise FetchError(f"Сайт не відповів ({type(e).__name__}).")
    if r.status_code == 401:
        raise FetchError("Сайт не прийняв підпис: секрет вебхука в Minerva і на сайті різний.")
    if r.status_code == 404 and "not_found" not in r.text:
        raise FetchError("На сайті немає api/shop/confirmations.php — файл ще не залито.")
    if 300 <= r.status_code < 400:
        raise FetchError(f"Сайт переадресовує запит ({r.status_code}) — перевірте адресу вебхука.")
    try:
        data = r.json()
    except ValueError:
        raise FetchError(f"Сайт відповів не JSON (HTTP {r.status_code}).")
    if r.status_code != 200 or not data.get("ok"):
        raise FetchError(f"Сайт відмовив (HTTP {r.status_code}, {str(data.get('error') or '')[:40]}).")
    return data


def fetch_new(v) -> dict:
    """Нові файли з сайту → ConfirmationFile. {'new', 'site', 'skipped'}."""
    from accounting.models import ConfirmationFile
    hook = hook_for(v)
    if not hook:
        raise FetchError("Не вибрано сайт: «⚙️ Налаштування» → сайт (вебхук сайту).")
    listing = _post(hook, {"action": "list"})
    files = [f for f in listing.get("files") or [] if isinstance(f, dict) and NAME_RE.match(str(f.get("name", "")))]
    have = dict(ConfirmationFile.objects.filter(name__in=[f["name"] for f in files]).values_list("name", "sha256"))
    new = skipped = 0
    for f in files:
        name = f["name"]
        if name in have:
            continue
        if new >= MAX_PER_RUN:
            break
        try:
            got = _post(hook, {"action": "get", "name": name})
        except FetchError:
            skipped += 1          # файл зник між списком і запитом (сайт прибирає старі) — наступного разу
            continue
        try:
            blob = base64.b64decode(str(got.get("data") or ""), validate=True)
        except ValueError:
            skipped += 1
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if got.get("name") != name or not blob or len(blob) > MAX_BYTES or digest != str(f.get("sha256")) \
                or digest != str(got.get("sha256")) or not crypto.file_key_id(blob):
            skipped += 1
            continue
        ConfirmationFile.objects.get_or_create(name=name, defaults={
            "sha256": digest, "size": len(blob), "data": blob, "key_id": crypto.file_key_id(blob)})
        new += 1
    return {"new": new, "site": len(files), "skipped": skipped}


def due(v, now=None) -> bool:
    now = now or timezone.now()
    if not v.fetch_enabled or not hook_for(v):
        return False
    return not v.last_fetch_at or now - v.last_fetch_at >= timedelta(minutes=max(5, v.fetch_minutes or 30))


def run(force: bool = False) -> dict | None:
    """Забір з бронюванням (два процеси одночасно не тягнуть). None — не час / уже йде."""
    from accounting.models import PaymentVault
    v = PaymentVault.get()
    now = timezone.now()
    if not force and not due(v, now):
        return None
    claimed = PaymentVault.objects.filter(pk=1).filter(
        Q(fetch_started_at__isnull=True) | Q(fetch_started_at__lt=now - timedelta(minutes=STALE_MINUTES))
    ).update(fetch_started_at=now)
    if not claimed:
        return None
    try:
        result = fetch_new(v)
        note = f"нових файлів: {result['new']}, на сайті: {result['site']}" + \
               (f", пропущено (не збіглась контрольна сума): {result['skipped']}" if result["skipped"] else "")
        ok = True
    except FetchError as e:
        result, note, ok = {"error": str(e)}, str(e), False
    except Exception as e:  # noqa: BLE001 — збій не ламає cron
        result, note, ok = {"error": type(e).__name__}, f"Збій: {type(e).__name__}", False
    PaymentVault.objects.filter(pk=1).update(fetch_started_at=None, last_fetch_at=timezone.now(), last_fetch_ok=ok,
                                             last_fetch_note=note[:300])
    return result
