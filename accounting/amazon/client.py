"""Amazon Business API — лише те, що потрібно для рахунків (роль «Business Purchase Reconciliation»).

- Вхід: Login with Amazon, refresh token → access token на годину (кеш у core.shared_cache), заголовок
  x-amz-access-token (+ x-amz-user-email, якщо вписано).
- Покупки: GET /reconciliation/2021-01-08/transactions?feedStartDate=&feedEndDate=&nextPageToken=
- PDF: POST /reports/2021-09-30/reports {reportType GET_AB_INVOICE_PDF, marketplaceIds, reportOptions {orderId,
  shipmentId?, documentType}} → GET …/reports/{id} (IN_QUEUE / IN_PROGRESS / DONE / CANCELLED / FATAL) →
  GET …/documents/{reportDocumentId} → url (5 хв) + compressionAlgorithm → файл: gzip → zip → PDF (або JSON помилки).
Ліміти Amazon: транзакції 2/с, createReport і getReportDocument — 0,1/с (запас 15), тож за прохід — небагато.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal, InvalidOperation

import requests

TOKEN_URL = "https://api.amazon.com/auth/o2/token"
TIMEOUT = 40
MAX_PAGES = 50
MAX_PDF_BYTES = 20_000_000
DONE, FATAL, CANCELLED = "DONE", "FATAL", "CANCELLED"
FINAL = {DONE, FATAL, CANCELLED}


class AmazonError(Exception):
    def __init__(self, text: str, *, status: int = 0, throttled: bool = False):
        super().__init__(text)
        self.status = status
        self.throttled = throttled


def _iso(dt: datetime) -> str:
    return dt.astimezone(dt_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Client:
    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str, base: str = "",
                 user_email: str = "", marketplace_id: str = "A1PA6795UKMFR9", session=None):
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.refresh_token = (refresh_token or "").strip()
        self.base = (base or "https://eu.business-api.amazon.com").strip().rstrip("/")
        self.user_email = (user_email or "").strip()
        self.marketplace_id = (marketplace_id or "A1PA6795UKMFR9").strip()
        self.http = session or requests

    @classmethod
    def from_settings(cls, s, session=None) -> "Client":
        return cls(client_id=s.amazon_client_id, client_secret=s.amazon_client_secret,
                   refresh_token=s.amazon_refresh_token, base=s.amazon_api_base, user_email=s.amazon_user_email,
                   marketplace_id=s.amazon_marketplace_id, session=session)

    # ── вхід ─────────────────────────────────────────────────────────────────
    def _cache_key(self) -> str:
        h = hashlib.sha256(f"{self.client_id}|{self.refresh_token}".encode()).hexdigest()[:24]
        return f"amazon-business-token:{h}"

    def token(self) -> str:
        if not (self.client_id and self.client_secret and self.refresh_token):
            raise AmazonError("Не вписано Client ID, Client Secret або refresh token.")
        from core.shared_cache import cache
        key = self._cache_key()
        got = cache.get(key)
        if got:
            return got
        try:
            r = self.http.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": self.refresh_token,
                                                "client_id": self.client_id, "client_secret": self.client_secret},
                               timeout=TIMEOUT)
        except requests.RequestException as e:
            raise AmazonError(f"Login with Amazon не відповів ({type(e).__name__}).")
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or not data.get("access_token"):
            why = str(data.get("error_description") or data.get("error") or f"HTTP {r.status_code}")[:160]
            raise AmazonError(f"Amazon не прийняв ключі застосунку або refresh token: {why}", status=r.status_code)
        ttl = max(60, int(data.get("expires_in") or 3600) - 120)
        cache.set(key, data["access_token"], ttl)
        return data["access_token"]

    def _headers(self) -> dict:
        h = {"x-amz-access-token": self.token(), "accept": "application/json", "User-Agent": "Minerva"}
        if self.user_email:
            h["x-amz-user-email"] = self.user_email
        return h

    def _call(self, method: str, path: str, *, params=None, body=None) -> dict:
        url = self.base + path
        try:
            r = self.http.request(method, url, params=params, json=body, headers=self._headers(), timeout=TIMEOUT)
        except requests.RequestException as e:
            raise AmazonError(f"Amazon не відповів ({type(e).__name__}).")
        if r.status_code == 429:
            raise AmazonError("Amazon: забагато запитів — продовжимо наступного разу.", status=429, throttled=True)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if r.status_code >= 400:
            raise AmazonError(self._why(r.status_code, data), status=r.status_code)
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _why(status: int, data) -> str:
        errs = data.get("errors") if isinstance(data, dict) else None
        text = ""
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            text = str(errs[0].get("message") or errs[0].get("code") or "")
        if status == 403:
            return ("Amazon відмовив (403): у застосунку немає ролі «Business Purchase Reconciliation» або "
                    "авторизацію відкликано." + (f" {text[:120]}" if text else ""))
        if status == 401:
            return "Amazon не прийняв токен (401)." + (f" {text[:120]}" if text else "")
        return f"Amazon: HTTP {status}" + (f" — {text[:160]}" if text else "")

    # ── покупки ──────────────────────────────────────────────────────────────
    def transactions(self, start: datetime, end: datetime) -> list[dict]:
        """Усі транзакції за період (сторінками). Сирі словники Amazon."""
        out, token = [], None
        for _ in range(MAX_PAGES):
            params = {"feedStartDate": _iso(start), "feedEndDate": _iso(end)}
            if token:
                params["nextPageToken"] = token
            data = self._call("GET", "/reconciliation/2021-01-08/transactions", params=params)
            out.extend(t for t in data.get("transactions") or [] if isinstance(t, dict))
            token = data.get("nextPageToken")
            if not token:
                break
        return out

    # ── PDF рахунків ─────────────────────────────────────────────────────────
    def create_report(self, order_id: str, shipment_id: str = "", document_type: str = "Invoice") -> str:
        options = {"orderId": order_id, "documentType": document_type}
        if shipment_id:
            options["shipmentId"] = shipment_id
        data = self._call("POST", "/reports/2021-09-30/reports",
                          body={"reportType": "GET_AB_INVOICE_PDF", "marketplaceIds": [self.marketplace_id],
                                "reportOptions": options})
        rid = str(data.get("reportId") or "")
        if not rid:
            raise AmazonError("Amazon не повернув номер звіту (reportId).")
        return rid

    def report(self, report_id: str) -> dict:
        return self._call("GET", f"/reports/2021-09-30/reports/{report_id}")

    def document(self, document_id: str) -> list[tuple[str, bytes]]:
        """Файли документа: [(назва, PDF)]. Помилка Amazon усередині архіву → AmazonError."""
        meta = self._call("GET", f"/reports/2021-09-30/documents/{document_id}")
        url = str(meta.get("url") or "")
        if not url.startswith("https://"):
            raise AmazonError("Amazon не дав посилання на файл.")
        try:
            r = self.http.get(url, timeout=TIMEOUT)          # підписане посилання — без наших заголовків
        except requests.RequestException as e:
            raise AmazonError(f"Файл Amazon не завантажився ({type(e).__name__}).")
        if r.status_code != 200:
            raise AmazonError(f"Файл Amazon не завантажився (HTTP {r.status_code}).")
        return unpack(r.content, meta.get("compressionAlgorithm"))


def authorize_url(site: str, app_id: str, redirect_uri: str, state: str) -> str:
    """Сторінка Amazon Business, де адміністратор натискає «Allow» (код діє 5 хв)."""
    from urllib.parse import urlencode
    host = (site or "www.amazon.de").strip().removeprefix("https://").removeprefix("http://").strip("/")
    return f"https://{host}/b2b/abws/oauth?" + urlencode(
        {"state": state, "redirect_uri": redirect_uri, "applicationId": app_id})


def exchange_code(*, client_id: str, client_secret: str, code: str, redirect_uri: str, session=None) -> str:
    """Код авторизації → refresh token (LWA, grant_type=authorization_code)."""
    http = session or requests
    try:
        r = http.post(TOKEN_URL, data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                       "client_secret": client_secret, "redirect_uri": redirect_uri}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise AmazonError(f"Login with Amazon не відповів ({type(e).__name__}).")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or not data.get("refresh_token"):
        why = str(data.get("error_description") or data.get("error") or f"HTTP {r.status_code}")[:160]
        raise AmazonError(f"Amazon не видав refresh token: {why}", status=r.status_code)
    return str(data["refresh_token"])


def unpack(blob: bytes, compression=None) -> list[tuple[str, bytes]]:
    """gzip (якщо так сказав Amazon або видно з байтів) → zip → PDF. JSON усередині — помилка Amazon."""
    data = blob or b""
    if str(compression or "").upper() == "GZIP" or data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError):
            raise AmazonError("Файл Amazon пошкоджений (gzip).")
    if data[:4] == b"%PDF":
        return [("invoice.pdf", data)]
    if data[:2] == b"PK":
        out, errors = [], []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for info in z.infolist():
                    if info.is_dir() or info.file_size > MAX_PDF_BYTES:
                        continue
                    body = z.read(info)
                    name = info.filename.replace("\\", "/").rsplit("/", 1)[-1] or "invoice.pdf"
                    if body[:4] == b"%PDF":
                        out.append((name if name.lower().endswith(".pdf") else name + ".pdf", body))
                    elif body.lstrip()[:1] in (b"{", b"["):
                        errors.append(_error_text(body))
        except zipfile.BadZipFile:
            raise AmazonError("Файл Amazon пошкоджений (zip).")
        if out:
            return out
        raise AmazonError(errors[0] if errors else "В архіві Amazon немає PDF.")
    if data.lstrip()[:1] in (b"{", b"["):
        raise AmazonError(_error_text(data))
    raise AmazonError("Amazon віддав файл невідомого виду (не PDF).")


def _error_text(body: bytes) -> str:
    try:
        d = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return "Amazon повернув помилку замість рахунку."
    if isinstance(d, list):
        d = d[0] if d and isinstance(d[0], dict) else {}
    msg = str(d.get("errorMessage") or d.get("message") or d.get("errorCode") or "").strip()
    return ("Amazon: " + msg[:200]) if msg else "Amazon повернув помилку замість рахунку."


# ── розбір транзакції ────────────────────────────────────────────────────────

def _money(m) -> tuple[Decimal, str]:
    if not isinstance(m, dict):
        return Decimal("0"), ""
    try:
        value = Decimal(str(m.get("amount") or "0"))
    except (InvalidOperation, ValueError):
        value = Decimal("0")
    return value.quantize(Decimal("0.01")), str(m.get("currencyCode") or "")[:3].upper()


def _when(text) -> datetime | None:
    if not text:
        return None
    s = str(text).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d"):
        try:
            dt = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
        return dt if dt.tzinfo else dt.replace(tzinfo=dt_tz.utc)
    return None


def parse(t: dict) -> dict | None:
    """Транзакція Amazon → поля AmazonPurchase (+ 'pairs' — (замовлення, відправка) для рахунків). None — не наша."""
    tid = str(t.get("transactionId") or "").strip()
    if not tid:
        return None
    lines = [li for li in t.get("transactionLineItems") or [] if isinstance(li, dict)]
    when = _when(t.get("transactionDate")) or _when(t.get("feedDate"))
    if when is None:
        ships = [_when(li.get("shipmentDate")) for li in lines]
        when = next((s for s in ships if s), None)
    if when is None:
        return None
    amount, currency = _money(t.get("amount"))
    kind = str(t.get("transactionType") or "CHARGE").upper()
    pairs, orders, titles, sellers = [], [], [], []
    for li in lines:
        o, s = str(li.get("orderId") or "").strip(), str(li.get("shipmentId") or "").strip()
        if o and (o, s) not in pairs:
            pairs.append((o, s))
        if o and o not in orders:
            orders.append(o)
        title = str(li.get("productTitle") or "").strip()
        qty = li.get("itemQuantity")
        if title:
            titles.append(f"{qty} × {title}" if qty and str(qty) not in ("1", "0") else title)
        seller = str(li.get("merchantLegalName") or "").strip()
        if seller and seller not in sellers:
            sellers.append(seller)
    buyer = t.get("buyer") if isinstance(t.get("buyer"), dict) else {}
    last4 = "".join(ch for ch in str(t.get("paymentInstrumentLast4Digits") or "") if ch.isdigit())[-4:]
    return {
        "transaction_id": tid[:120],
        "kind": kind if kind in ("CHARGE", "REFUND", "OVERREFUND") else "CHARGE",
        "date": when,
        "amount": amount,
        "currency": currency or "EUR",
        "payment": str(t.get("paymentInstrumentType") or "")[:60],
        "card_last4": last4 if len(last4) == 4 else "",
        "buyer": str(buyer.get("name") or buyer.get("email") or "")[:200],
        "seller": ", ".join(sellers)[:300],
        "title": "; ".join(titles)[:500],
        "order_ids": ", ".join(orders)[:300],
        "invoice_number": str(t.get("invoiceNumber") or "")[:120],
        "pairs": pairs,
    }


def windows(start: datetime, end: datetime, days: int = 30):
    """Період частинами по `days` днів (Amazon не пише, який найбільший період приймає)."""
    cur = start
    while cur < end:
        nxt = min(end, cur + timedelta(days=days))
        yield cur, nxt
        cur = nxt
