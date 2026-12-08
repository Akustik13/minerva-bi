"""
suppliers/services/mouser.py — клієнт Mouser API (https://api.mouser.com, Swagger: /api/docs/V1, /api/docs/V2).

Ключ — параметр адреси `apiKey`. Search API (пошук, ціни, склад) і Cart / Order API (кошик, історія замовлень) —
різні ключі (MouserSettings.search_key / order_key). Ліміт Search API — 30 запитів на хвилину й 1000 на день,
до 50 деталей у відповіді, до 10 номерів через «|» в одному пошуку за номером.

  Client(cfg)                       — з налаштувань (або явні ключі / країна / валюта для тестів);
  search_numbers(numbers, exact)    — пошук за номерами (Mouser № або MPN) пачками по 10 → [part];
  search_keyword(text, limit)       — пошук за словами → [part];
  cart_insert(items, cart_key)      — додати позиції (без cart_key — новий кошик) → cart;
  cart_update(cart_key, items)      — увесь кошик (чого немає в items — видаляється) → cart;
  cart_get(cart_key) / cart_remove(cart_key, mouser_pn);
  order_history(start, end)         — замовлення за період → [{web, sales, date, po_number, buyer, status}];
  order_detail(web=…, sales=…)      — одне замовлення: позиції, трек-номери, валюта, сума.

part(…) — деталь у вигляді Minerva: {mouser_pn, mpn, manufacturer, description, stock, on_order, min, mult,
lead_time, lead_days, lifecycle, obsolete, replacement, url, datasheet, image, breaks [[qty, "ціна"]], currency,
rohs, reel, hts, restriction}. Ціни — рядками з Decimal (JSON). Помилки — MouserError (message людською мовою).
"""
from __future__ import annotations

import datetime
import logging
import re
import threading
import time
from decimal import Decimal, InvalidOperation

import requests

logger = logging.getLogger(__name__)

BASE = "https://api.mouser.com"
TIMEOUT = 30
BATCH = 10                 # номерів в одному пошуку (Mouser: до 10 через «|»)
MIN_INTERVAL = 2.1         # секунд між запитами Search API (30 на хвилину); тести — 0
DAY_LIMIT = 1000           # запитів Search API на день
CACHE_TTL = 6 * 3600       # знайдені деталі — 6 год (ліміт на день малий)
_lock = threading.Lock()
_last_call = [0.0]


class MouserError(Exception):
    def __init__(self, message, code="error", status=None, retryable=False):
        super().__init__(message)
        self.code, self.status, self.retryable = code, status, retryable


# ── Помічники ─────────────────────────────────────────────────────────────────

def norm(value) -> str:
    """Номер для порівняння: лише літери й цифри, великими («RC0603FR-07 10KL» → «RC0603FR0710KL»)."""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def to_decimal(value):
    """Ціна Mouser → Decimal: число (RawPrice) або рядок «1,23 €», «$1,234.56», «1.234,56 €», «0,123»."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    s = re.sub(r"[^0-9,.\-]", "", str(value))
    if not s or not re.search(r"\d", s):
        return None
    if "," in s and "." in s:                       # останній знак — десятковий
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif s.count(",") == 1:                         # «0,123 €» — десяткова кома (ціна без тисяч)
        s = s.replace(",", ".")
    elif s.count(",") > 1:                          # «1,234,567» — тисячі
        s = s.replace(",", "")
    elif s.count(".") > 1:                          # «1.234.567» — тисячі
        s = s.replace(".", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def to_int(value) -> int:
    """«1.234 In Stock» / «1,234» / 1234 → 1234; нічого — 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"\d[\d.,]*", str(value or ""))
    return int(re.sub(r"\D", "", m.group(0))) if m else 0


def lead_days(text) -> int | None:
    """«12 Weeks» / «84 Days» / «12 Wochen» / «84 Tage» → днів; не розібрали — None."""
    m = re.search(r"(\d+)\s*([A-Za-zА-Яа-яäöü]+)", str(text or ""))
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    if unit.startswith(("week", "woche", "тиж", "нед")):
        return n * 7
    if unit.startswith(("day", "tag", "дн", "ден")):
        return n
    return None


OBSOLETE_WORDS = ("obsolete", "end of life", "eol", "discontinued", "not recommended", "nrnd",
                  "last time buy", "abgekündigt")


def part(p: dict) -> dict:
    """Деталь з відповіді Mouser → словник Minerva (див. опис модуля)."""
    breaks = []
    currency = ""
    for b in p.get("PriceBreaks") or []:
        qty = to_int(b.get("Quantity"))
        price = to_decimal(b.get("RawPrice")) if b.get("RawPrice") not in (None, "", 0) else None
        if price is None:
            price = to_decimal(b.get("Price"))
        if qty and price is not None:
            breaks.append([qty, str(price)])
            currency = currency or str(b.get("Currency") or "")
    breaks.sort(key=lambda x: x[0])
    stock = to_int(p.get("AvailabilityInStock")) if p.get("AvailabilityInStock") not in (None, "") \
        else to_int(p.get("Availability"))
    on_order = []
    for o in p.get("AvailabilityOnOrder") or []:
        q = to_int(o.get("Quantity"))
        if q:
            on_order.append({"qty": q, "date": str(o.get("Date") or "")[:10]})
    lifecycle = str(p.get("LifecycleStatus") or "").strip()
    obsolete = str(p.get("IsDiscontinued") or "").lower() == "true" or any(
        w in lifecycle.lower() for w in OBSOLETE_WORDS)
    hts = {}
    for c in (p.get("ProductCompliance") or []):
        name, value = str(c.get("ComplianceName") or ""), str(c.get("ComplianceValue") or "")
        if name and value:
            hts[name] = value
    return {
        "mouser_pn": str(p.get("MouserPartNumber") or "").strip(),
        "mpn": str(p.get("ManufacturerPartNumber") or "").strip(),
        "manufacturer": str(p.get("Manufacturer") or p.get("ActualMfrName") or "").strip(),
        "description": str(p.get("Description") or "").strip()[:300],
        "category": str(p.get("Category") or "").strip(),
        "stock": stock,
        "availability": str(p.get("Availability") or "").strip()[:120],
        "on_order": on_order[:5],
        "min": max(to_int(p.get("Min")), 1),
        "mult": max(to_int(p.get("Mult")), 1),
        "max": to_int(p.get("SalesMaximumOrderQty")),
        "lead_time": str(p.get("LeadTime") or "").strip(),
        "lead_days": lead_days(p.get("LeadTime")),
        "lifecycle": lifecycle,
        "obsolete": obsolete,
        "replacement": str(p.get("SuggestedReplacement") or "").strip(),
        "url": str(p.get("ProductDetailUrl") or "").strip(),
        "datasheet": str(p.get("DataSheetUrl") or "").strip(),
        "image": str(p.get("ImagePath") or "").strip(),
        "rohs": str(p.get("ROHSStatus") or "").strip(),
        "reel": bool(p.get("Reeling")),
        "restriction": str(p.get("RestrictionMessage") or "").strip()[:300],
        "breaks": breaks,
        "currency": currency,
        "hts": hts,
    }


def _errors_text(errors) -> str:
    out = []
    for e in errors or []:
        msg = str(e.get("Message") or e.get("Code") or "").strip()
        prop = str(e.get("PropertyName") or "").strip()
        if msg:
            out.append(f"{prop}: {msg}" if prop and prop not in msg else msg)
    return "; ".join(out)


def _mmddyyyy(d) -> str:
    return d.strftime("%m/%d/%Y")


def _parse_dt(value):
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
        try:
            return datetime.datetime.strptime(s[:26].rstrip("Z"), fmt)
        except ValueError:
            continue
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return datetime.datetime.strptime(m.group(1), "%Y-%m-%d") if m else None


def _day_key():
    return "mouser-calls:" + datetime.date.today().isoformat()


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


# ── Клієнт ────────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, cfg=None, *, search_key=None, order_key=None, country=None, currency=None):
        if cfg is None and search_key is None and order_key is None:
            from suppliers.models import MouserSettings
            cfg = MouserSettings.get()
        self.search_key = (search_key if search_key is not None else getattr(cfg, "search_key", "")).strip()
        self.order_key = (order_key if order_key is not None else getattr(cfg, "order_key", "")).strip()
        self.country = (country or getattr(cfg, "country_code", "") or "").strip().upper()
        self.currency = (currency or getattr(cfg, "currency_code", "") or "").strip().upper()

    # ── HTTP ──
    def _request(self, method, path, key, params=None, body=None, search=False):
        if not key:
            raise MouserError("Немає ключа Mouser " + ("Search API" if search else "Cart / Order API") +
                              " — впишіть його в «🔌 Підключення Mouser».", code="no_key")
        if search:
            if calls_today() >= DAY_LIMIT:
                raise MouserError(f"На сьогодні вичерпано ліміт Search API Mouser ({DAY_LIMIT} запитів). "
                                  f"Спробуйте завтра.", code="day_limit", retryable=True)
            with _lock:
                wait = MIN_INTERVAL - (time.monotonic() - _last_call[0])
                if wait > 0:
                    time.sleep(wait)
                _last_call[0] = time.monotonic()
            _count_call()
        q = {"apiKey": key}
        q.update({k: v for k, v in (params or {}).items() if v not in (None, "")})
        try:
            r = requests.request(method, BASE + path, params=q, json=body, timeout=TIMEOUT,
                                 headers={"Accept": "application/json", "Content-Type": "application/json"})
        except requests.RequestException as e:
            raise MouserError(f"Mouser не відповідає: {type(e).__name__}", code="network", retryable=True) from e
        if r.status_code == 429:
            raise MouserError("Mouser просить зачекати (забагато запитів) — спробуйте за хвилину.",
                              code="rate_limited", status=429, retryable=True)
        try:
            data = r.json()
        except ValueError:
            data = None
        errors = _errors_text((data or {}).get("Errors") if isinstance(data, dict) else None)
        if r.status_code in (401, 403) or "invalid" in errors.lower() and "key" in errors.lower():
            raise MouserError("Mouser не прийняв ключ" + (f": {errors}" if errors else "") +
                              " — перевірте його в «🔌 Підключення Mouser».", code="bad_key", status=r.status_code)
        if r.status_code >= 400:
            raise MouserError(f"Mouser відповів {r.status_code}" + (f": {errors}" if errors else ""),
                              code="http", status=r.status_code, retryable=r.status_code >= 500)
        if not isinstance(data, (dict, list)):
            raise MouserError("Mouser відповів не JSON.", code="bad_reply", retryable=True)
        if errors and isinstance(data, dict) and not (data.get("SearchResults") or data.get("CartKey")
                                                      or data.get("OrderHistoryItems") or data.get("OrderLines")):
            raise MouserError(f"Mouser: {errors}", code="api_error")
        return data

    def _region(self):
        return {"countryCode": self.country, "currencyCode": self.currency}

    # ── Пошук ──
    def search_numbers(self, numbers, exact=True) -> list:
        """Деталі за номерами (Mouser № або MPN), пачками по BATCH. Кеш — CACHE_TTL на номер."""
        from core.shared_cache import cache
        wanted, out, seen = [], [], set()
        for n in numbers:
            n = str(n or "").strip()
            if 3 <= len(n) <= 40 and norm(n) not in seen:
                seen.add(norm(n))
                wanted.append(n)
        todo = []
        for n in wanted:
            hit = cache.get(self._ckey(n, exact))
            if hit is None:
                todo.append(n)
            else:
                out += hit
        for i in range(0, len(todo), BATCH):
            chunk = todo[i:i + BATCH]
            data = self._request("POST", "/api/v1/search/partnumber", self.search_key, body={
                "SearchByPartRequest": {"mouserPartNumber": "|".join(chunk),
                                        "partSearchOptions": "Exact" if exact else "None"}}, search=True)
            parts = [part(p) for p in ((data.get("SearchResults") or {}).get("Parts") or [])]
            out += parts
            for n in chunk:                      # кеш на кожен номер — лише його деталі
                k = norm(n)
                mine = [p for p in parts if norm(p["mouser_pn"]) == k or norm(p["mpn"]) == k
                        or (not exact and (norm(p["mpn"]).startswith(k) or norm(p["mouser_pn"]).startswith(k)))]
                cache.set(self._ckey(n, exact), mine, CACHE_TTL)
        uniq, keys = [], set()
        for p in out:
            if p["mouser_pn"] and p["mouser_pn"] not in keys:
                keys.add(p["mouser_pn"])
                uniq.append(p)
        return uniq

    def _ckey(self, number, exact):
        return f"mouser-part:{self.country}:{self.currency}:{'x' if exact else 'b'}:{norm(number)}"

    def search_keyword(self, text, limit=20) -> list:
        text = " ".join(str(text or "").split())[:200]
        if not text:
            return []
        data = self._request("POST", "/api/v1/search/keyword", self.search_key, body={
            "SearchByKeywordRequest": {"keyword": text, "records": max(1, min(int(limit or 20), 50)),
                                       "startingRecord": 0, "searchOptions": "None",
                                       "searchWithYourSignUpLanguage": "false"}}, search=True)
        return [part(p) for p in ((data.get("SearchResults") or {}).get("Parts") or [])]

    # ── Кошик ──
    @staticmethod
    def _items(items) -> list:
        out = []
        for it in items:
            row = {"MouserPartNumber": str(it["mouser_pn"])[:80], "Quantity": int(it["qty"])}
            cpn = re.sub(r"\*", "", str(it.get("customer_pn") or ""))[:21]
            if cpn:
                row["CustomerPartNumber"] = cpn
            out.append(row)
        return out

    def cart_insert(self, items, cart_key="") -> dict:
        body = {"CartItems": self._items(items)}
        if cart_key:
            body["CartKey"] = cart_key
        return cart(self._request("POST", "/api/v1/cart/items/insert", self.order_key, params=self._region(),
                                  body=body))

    def cart_update(self, cart_key, items) -> dict:
        return cart(self._request("POST", "/api/v1/cart", self.order_key, params=self._region(),
                                  body={"CartKey": cart_key, "CartItems": self._items(items)}))

    def cart_get(self, cart_key) -> dict:
        return cart(self._request("GET", "/api/v1/cart", self.order_key,
                                  params={"cartKey": cart_key, **self._region()}))

    def cart_remove(self, cart_key, mouser_pn) -> dict:
        return cart(self._request("POST", "/api/v1/cart/item/remove", self.order_key,
                                  params={"cartKey": cart_key, "mouserPartNumber": mouser_pn, **self._region()}))

    # ── Замовлення ──
    def order_history(self, start, end) -> list:
        data = self._request("GET", "/api/v1/orderhistory/ByDateRange", self.order_key,
                             params={"startDate": _mmddyyyy(start), "endDate": _mmddyyyy(end)})
        out = []
        for o in (data.get("OrderHistoryItems") or []):
            dt = _parse_dt(o.get("DateCreated"))
            out.append({"web": str(o.get("WebOrderNumber") or "").strip(),
                        "sales": str(o.get("SalesOrderNumber") or "").strip(),
                        "date": dt.date().isoformat() if dt else "",
                        "po_number": str(o.get("PoNumber") or "").strip(),
                        "buyer": str(o.get("BuyerName") or "").strip(),
                        "status": str(o.get("OrderStatusDisplay") or "").strip()})
        out.sort(key=lambda o: o["date"], reverse=True)
        return out

    def order_detail(self, web="", sales="") -> dict:
        if sales:
            data = self._request("GET", "/api/v1/orderhistory/salesOrderNumber", self.order_key,
                                 params={"salesOrderNumber": sales})
        elif web:
            data = self._request("GET", "/api/v1/orderhistory/webOrderNumber", self.order_key,
                                 params={"webOrderNumber": web})
        else:
            raise MouserError("Потрібен номер замовлення Mouser.", code="no_order")
        return order(data)


def cart(data: dict) -> dict:
    """Відповідь кошика → {cart_key, currency, items [{mouser_pn, mpn, manufacturer, description, customer_pn, qty,
    unit, total, stock, min, mult, errors}], count, merchandise, fees, errors}."""
    items = []
    for it in data.get("CartItems") or []:
        items.append({"mouser_pn": str(it.get("MouserPartNumber") or ""),
                      "mpn": str(it.get("MfrPartNumber") or ""),
                      "manufacturer": str(it.get("Manufacturer") or ""),
                      "description": str(it.get("Description") or "")[:200],
                      "customer_pn": str(it.get("CartItemCustPartNumber") or ""),
                      "qty": to_int(it.get("Quantity")),
                      "unit": str(to_decimal(it.get("UnitPrice")) or ""),
                      "total": str(to_decimal(it.get("ExtendedPrice")) or ""),
                      "stock": to_int(it.get("MouserATS")),
                      "min": to_int(it.get("SalesMinimumOrderQty")),
                      "mult": to_int(it.get("SalesMultipleQty")),
                      "lifecycle": str(it.get("LifeCycle") or ""),
                      "errors": _errors_text(it.get("Errors")),
                      "info": "; ".join(str(x) for x in (it.get("InfoMessages") or []) if x)[:300]})
    return {"cart_key": str(data.get("CartKey") or ""),
            "currency": str(data.get("CurrencyCode") or ""),
            "items": items,
            "count": to_int(data.get("TotalItemCount")),
            "merchandise": str(to_decimal(data.get("MerchandiseTotal")) or ""),
            "fees": str(to_decimal(data.get("additionalFeesTotal")) or ""),
            "errors": _errors_text(data.get("Errors"))}


def order(data: dict) -> dict:
    """OrderDetail → {web, sales, date, status, currency, total, merchandise, po_number, shipping, tracking
    [{number, link}], lines [{mouser_pn, customer_pn, mpn, manufacturer, description, qty, unit, total, invoiced}]}."""
    lines = []
    for ln in data.get("OrderLines") or []:
        info = ln.get("ProductInfo") or {}
        acts = ln.get("Activities") or []
        lines.append({"mouser_pn": str(info.get("MouserPartNumber") or "").strip(),
                      "customer_pn": str(info.get("CustomerPartNumber") or "").strip(),
                      "mpn": str(info.get("ManufacturerPartNumber") or "").strip(),
                      "manufacturer": str(info.get("ManufacturerName") or "").strip(),
                      "description": str(info.get("PartDescription") or "").strip()[:200],
                      "qty": to_int(ln.get("Quantity")),
                      "unit": str(to_decimal(ln.get("UnitPrice")) or ""),
                      "total": str(to_decimal(ln.get("ExtPrice")) or ""),
                      "invoiced": [str(a.get("Date") or "")[:10] for a in acts if a.get("Date")][:3]})
    delivery = data.get("DeliveryDetail") or {}
    tracking = []
    for t in delivery.get("TrackingDetails") or []:
        number = str(t.get("Number") or "").strip()
        if number and number not in [x["number"] for x in tracking]:
            tracking.append({"number": number, "link": str(t.get("Link") or "").strip()})
    summary = data.get("SummaryDetail") or {}
    dt = _parse_dt(data.get("OrderDate"))
    return {"web": str(data.get("WebOrderId") or "").strip(),
            "sales": str(data.get("SalesOrderId") or "").strip(),
            "date": dt.date().isoformat() if dt else "",
            "status": str(data.get("OrderStatusName") or "").strip(),
            "currency": str(data.get("CurrencyCode") or "").strip(),
            "total": str(to_decimal(summary.get("OrderTotal")) or ""),
            "merchandise": str(to_decimal(summary.get("MerchandiseTotal")) or ""),
            "po_number": str((data.get("PaymentDetail") or {}).get("PoNumber") or "").strip(),
            "shipping": str(delivery.get("ShippingMethodName") or "").strip(),
            "tracking": tracking,
            "pending": bool(data.get("IsPendingOrder")),
            "lines": lines}


def site_url(path="") -> str:
    from suppliers.models import MouserSettings
    site = (MouserSettings.get().site or "www.mouser.de").strip().strip("/")
    site = re.sub(r"^https?://", "", site)
    return f"https://{site}/{path.lstrip('/')}"
