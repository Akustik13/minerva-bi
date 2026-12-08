"""
suppliers/services/digikey_parts.py — 🟥 DigiKey для оцінки BOM: деталі, ціни за ступенями, наявність через
ProductSearch v4 — той самий доступ, що «Зі складу на DigiKey» (Client ID / Secret, мова, валюта, сайт — «Налаштування
DigiKey», bots.services.digikey.get_token / _headers; OAuth client credentials).

  Client(config=None)   — той самий інтерфейс, що suppliers.services.mouser.Client для bom.py і mouser_alt.py:
                          search_numbers(numbers, exact=True), search_keyword(text, limit);
  part(product, var, currency) — товар DigiKey × варіант пакування (Cut Tape, Tape & Reel, Digi-Reel…) → словник
                          деталі як у mouser.part(): "mouser_pn" — номер деталі DigiKey (історична назва ключа = номер
                          деталі на платформі оцінки), "platform" = digikey, "package" — пакування, "marketplace";
  ready()               — є Client ID / Secret.

Номер — POST /products/v4/search/keyword (Keywords = номер; ExactMatches — точний збіг MPN або номера DigiKey),
один запит на номер, пауза MIN_INTERVAL (DigiKey — 120 запитів на хвилину), денний лічильник DAY_LIMIT, кеш на номер
CACHE_TTL. Котушка (Tape & Reel, Digi-Reel) — reel; Tape & Reel — кратно стандартному пакуванню. Помилки —
mouser.MouserError з тими самими кодами (no_key / bad_key / rate_limited / day_limit), тож bom.match, заміни й пошук
працюють однаково для обох платформ.
"""
from __future__ import annotations

import re
import threading
import time

import requests

from suppliers.services.mouser import OBSOLETE_WORDS, MouserError, norm, to_decimal, to_int

PATH = "/products/v4/search/keyword"
TIMEOUT = 25
MIN_INTERVAL = 0.6              # тести — 0
DAY_LIMIT = 1000
CACHE_TTL = 6 * 3600
RECORDS = 10                    # товарів на один номер
KEYWORD_MAX = 50
OBSOLETE = OBSOLETE_WORDS + ("not for new designs", "discontinued at digi-key")
_lock = threading.Lock()
_last_call = [0.0]


def ready() -> bool:
    from bots.models import DigiKeyConfig
    cfg = DigiKeyConfig.get()
    return bool(cfg.client_id and cfg.client_secret)


def _day_key():
    from django.utils import timezone
    return f"dk-parts-calls:{timezone.localdate():%Y%m%d}"


def calls_today() -> int:
    from core.shared_cache import cache
    return int(cache.get(_day_key()) or 0)


def _count_call():
    from core.shared_cache import cache
    key = _day_key()
    try:
        cache.add(key, 0, 2 * 86400)
        cache.incr(key)
    except Exception:  # noqa: BLE001 — лічильник лише для підказки
        pass


def _https(url) -> str:
    url = str(url or "").strip()
    return "https:" + url if url.startswith("//") else url


def _leaf(category) -> str:
    c, name = category or {}, ""
    for _ in range(8):
        name = str(c.get("Name") or name).strip()
        kids = c.get("ChildCategories") or []
        if not kids:
            break
        c = kids[0] or {}
    return name


def part(product: dict, var: dict, currency: str = "") -> dict:
    """Товар ProductSearch × варіант пакування → словник деталі (як mouser.part)."""
    pricing = var.get("MyPricing") or var.get("StandardPricing") or []
    breaks = []
    for b in pricing:
        q, price = to_int(b.get("BreakQuantity")), to_decimal(b.get("UnitPrice"))
        if q and price is not None:
            breaks.append([q, str(price)])
    breaks.sort(key=lambda x: x[0])
    pkg = str((var.get("PackageType") or {}).get("Name") or "").strip()
    low = pkg.lower()
    tape_reel = "tape & reel" in low or "(tr)" in low
    std = to_int(var.get("StandardPackage"))
    status = str((product.get("ProductStatus") or {}).get("Status") or "").strip()
    obsolete = bool(product.get("Discontinued") or product.get("EndOfLife")) or any(
        w in status.lower() for w in OBSOLETE)
    desc = product.get("Description") or {}
    if isinstance(desc, dict):
        text = str(desc.get("DetailedDescription") or desc.get("ProductDescription") or "").strip()
    else:
        text = str(desc).strip()
    weeks = re.search(r"\d+", str(product.get("ManufacturerLeadWeeks") or ""))
    cls = product.get("Classifications") or {}
    hts = {k: str(cls.get(f) or "") for k, f in (("HTSUS", "HtsusCode"), ("ECCN", "ExportControlClassNumber"))
           if cls.get(f)}
    stock = to_int(var.get("QuantityAvailableforPackageType"))
    params = {}
    for p in product.get("Parameters") or []:
        name, value = str(p.get("ParameterText") or "").strip(), str(p.get("ValueText") or "").strip()
        if name and value and value != "-" and len(params) < 30:
            params[name] = value[:120]
    pn = str(var.get("DigiKeyProductNumber") or "").strip()
    return {
        "platform": "digikey", "mouser_pn": pn, "pn": pn,
        "mpn": str(product.get("ManufacturerProductNumber") or "").strip(),
        "manufacturer": str((product.get("Manufacturer") or {}).get("Name") or "").strip(),
        "description": text[:300],
        "category": _leaf(product.get("Category")),
        "stock": stock, "availability": f"{stock} In Stock",
        "on_order": [],
        "min": max(to_int(var.get("MinimumOrderQuantity")), 1),
        "mult": std if (tape_reel and std > 1) else 1,
        "max": to_int(var.get("MaxQuantityForDistribution")),
        "lead_time": f"{weeks.group(0)} Weeks" if weeks else "",
        "lead_days": int(weeks.group(0)) * 7 if weeks else None,
        "lifecycle": status, "obsolete": obsolete, "replacement": "",
        "url": _https(product.get("ProductUrl")), "datasheet": _https(product.get("DatasheetUrl")),
        "image": _https(product.get("PhotoUrl")),
        "rohs": str(cls.get("RohsStatus") or "").strip(),
        "reel": tape_reel or "reel" in low, "package": pkg,
        "marketplace": bool(var.get("MarketPlace")),
        "seller": str((var.get("Supplier") or {}).get("Name") or "").strip() if var.get("MarketPlace") else "",
        "restriction": "", "breaks": breaks, "currency": currency, "hts": hts, "params": params,
    }


def parts_of(product: dict, currency: str) -> list:
    return [part(product, v, currency) for v in (product.get("ProductVariations") or [])
            if v.get("DigiKeyProductNumber")]


class Client:
    platform = "digikey"

    def __init__(self, config=None, *, site="", currency=""):
        """site / currency — регіон і валюта цін оцінки (platforms.client_for); порожньо — з «Налаштувань DigiKey»."""
        if config is None:
            from bots.models import DigiKeyConfig
            config = DigiKeyConfig.get()
        self.cfg = config
        self.currency = (str(currency or "") or str(getattr(config, "locale_currency", "") or "")).upper()
        self.site = (str(site or "") or str(getattr(config, "locale_site", "") or "")).upper()

    def _post(self, body) -> dict:
        from bots.services.digikey import DigiKeyAPIError, _base_url, _headers, get_token
        if not (self.cfg.client_id and self.cfg.client_secret):
            raise MouserError("Немає доступу до DigiKey ProductSearch — Client ID і Secret впишіть у «Налаштування "
                              "DigiKey».", code="no_key")
        if calls_today() >= DAY_LIMIT:
            raise MouserError(f"На сьогодні вичерпано ліміт пошуку DigiKey ({DAY_LIMIT} запитів). Спробуйте завтра.",
                              code="day_limit", retryable=True)
        with _lock:
            wait = MIN_INTERVAL - (time.monotonic() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            _last_call[0] = time.monotonic()
        try:
            token = get_token(self.cfg)
        except DigiKeyAPIError as e:
            raise MouserError(f"DigiKey не прийняв Client ID / Secret: {e}", code="bad_key") from e
        except requests.RequestException as e:
            raise MouserError(f"DigiKey не відповідає: {type(e).__name__}", code="network", retryable=True) from e
        _count_call()
        try:
            headers = _headers(self.cfg, token)
            if self.currency:
                headers["X-DIGIKEY-Locale-Currency"] = self.currency
            if self.site:
                headers["X-DIGIKEY-Locale-Site"] = self.site
            r = requests.post(_base_url(self.cfg) + PATH, headers=headers, json=body, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise MouserError(f"DigiKey не відповідає: {type(e).__name__}", code="network", retryable=True) from e
        if r.status_code == 429:
            raise MouserError("DigiKey просить зачекати (забагато запитів) — спробуйте за хвилину.",
                              code="rate_limited", status=429, retryable=True)
        try:
            data = r.json()
        except ValueError:
            data = None
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("detail") or data.get("title") or data.get("ErrorMessage") or "")[:200]
        detail = f": {detail}" if detail else ""
        if r.status_code in (401, 403):
            raise MouserError(f"DigiKey не прийняв доступ{detail} — перевірте Client ID / Secret у «Налаштуваннях "
                              f"DigiKey».", code="bad_key", status=r.status_code)
        if r.status_code >= 400:
            raise MouserError(f"DigiKey відповів {r.status_code}{detail}",
                              code="http", status=r.status_code, retryable=r.status_code >= 500)
        if not isinstance(data, dict):
            raise MouserError("DigiKey відповів не JSON.", code="bad_reply", retryable=True)
        return data

    def _currency(self, data) -> str:
        used = data.get("SearchLocaleUsed") or {}
        return str(used.get("Currency") or self.currency or "").upper()

    def _ckey(self, number, exact):
        return f"dk-part:{self.site}:{self.currency}:{'x' if exact else 'b'}:{norm(number)}"

    def search_numbers(self, numbers, exact=True) -> list:
        """Деталі за номерами (MPN або номер DigiKey): один пошук на номер; кеш — CACHE_TTL на номер."""
        from core.shared_cache import cache
        out, seen = [], set()
        for n in numbers:
            n = str(n or "").strip()
            if not (3 <= len(n) <= 60) or norm(n) in seen:
                continue
            seen.add(norm(n))
            hit = cache.get(self._ckey(n, exact))
            if hit is None:
                hit = self._number(n, exact)
                cache.set(self._ckey(n, exact), hit, CACHE_TTL)
            out += hit
        uniq, keys = [], set()
        for p in out:
            if p["mouser_pn"] and p["mouser_pn"] not in keys:
                keys.add(p["mouser_pn"])
                uniq.append(p)
        return uniq

    def _number(self, number, exact) -> list:
        data = self._post({"Keywords": number, "Limit": RECORDS, "Offset": 0})
        cur = self._currency(data)
        k = norm(number)
        products = list(data.get("ExactMatches") or [])
        names = {norm(p.get("ManufacturerProductNumber")) for p in products}
        for p in data.get("Products") or []:
            if norm(p.get("ManufacturerProductNumber")) not in names:
                products.append(p)
        mine = []
        for p in products:
            parts = parts_of(p, cur)
            mpn = norm(p.get("ManufacturerProductNumber"))
            if any(norm(x["mouser_pn"]) == k for x in parts) or mpn == k or (not exact and mpn.startswith(k)):
                mine += parts
        return mine

    def search_keyword(self, text, limit=20) -> list:
        text = " ".join(str(text or "").split())[:200]
        if not text:
            return []
        data = self._post({"Keywords": text, "Limit": max(1, min(int(limit or 20), KEYWORD_MAX)), "Offset": 0})
        cur = self._currency(data)
        out = []
        for p in list(data.get("ExactMatches") or []) + list(data.get("Products") or []):
            out += parts_of(p, cur)
        uniq, keys = [], set()
        for p in out:
            if p["mouser_pn"] not in keys:
                keys.add(p["mouser_pn"])
                uniq.append(p)
        return uniq[:max(1, int(limit or 20)) * 3]
