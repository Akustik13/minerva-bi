"""Pleo external API — пошук витрат по картці й прикріплення чека (Enrichment API).

- Вхід: ключ API Pleo (Standalone API key) — HTTP Basic, ключ як ім'я, пароль порожній.
- ID компанії: GET /v1/installations/me → resource «urn:pleo:company:<uuid>».
- Витрати: POST /v1/accounting-entries:search?company_id=&limit=100&after= {includeDeleted, families
  [CARD_PURCHASE], performedAtStart, performedAtEnd} → data[] {id, transactionValue {currency, minors}, performedAt,
  merchant {name}, receiptIds} + pagination (endCursor, hasNextPage). Право accounting-entries:read.
- Чек: POST /v2/accounting-entries:enrich?amount=&currency=&card_last_four_digits=&merchant_name=&performed_at=
  {receipts: [base64]} — Pleo сам шукає витрату за цими даними. 201 UPLOADED, 202 ACCEPTED (Pleo зіставить
  пізніше; повтор дасть дубль), 200 ADDED_TO_RECEIPT_INBOX, 404 UNRESOLVED. Право accounting-entries:write.
Ліміт Pleo — 600 запитів за хвилину на ключ.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone as dt_tz

import requests

TIMEOUT = 40
MAX_PAGES = 30
COMPANY_URN = "urn:pleo:company:"

UPLOADED, ACCEPTED, INBOX, UNRESOLVED = "UPLOADED", "ACCEPTED", "ADDED_TO_RECEIPT_INBOX", "UNRESOLVED"


class PleoError(Exception):
    def __init__(self, text: str, *, status: int = 0, unknown: bool = False):
        super().__init__(text)
        self.status = status
        self.unknown = unknown          # відповіді немає — невідомо, чи Pleo прийняв (не повторювати наосліп)


def _iso(dt: datetime) -> str:
    return dt.astimezone(dt_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Client:
    def __init__(self, *, api_key: str, base: str = "", company_id: str = "", session=None):
        self.api_key = (api_key or "").strip()
        self.base = (base or "https://external.pleo.io").strip().rstrip("/")
        self.company_id = (company_id or "").strip()
        self.http = session or requests

    @classmethod
    def from_settings(cls, s, session=None) -> "Client":
        return cls(api_key=s.pleo_api_key, base=s.pleo_api_base, company_id=s.pleo_company_id, session=session)

    def _request(self, method: str, path: str, *, params=None, body=None) -> tuple[int, dict]:
        if not self.api_key:
            raise PleoError("Не вписано ключ API Pleo.")
        try:
            r = self.http.request(method, self.base + path, params=params, json=body, auth=(self.api_key, ""),
                                  headers={"Accept": "application/json;charset=UTF-8", "User-Agent": "Minerva"},
                                  timeout=TIMEOUT)
        except requests.Timeout:
            raise PleoError("Pleo не відповів вчасно.", unknown=True)
        except requests.RequestException as e:
            raise PleoError(f"Pleo не відповів ({type(e).__name__}).")
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        return r.status_code, data if isinstance(data, dict) else {}

    @staticmethod
    def _why(status: int, data: dict) -> str:
        msg = ""
        for k in ("message", "error_description", "error", "title"):
            if data.get(k):
                msg = str(data[k])
                break
        if status == 401:
            return "Pleo не прийняв ключ (401): ключ неправильний або прострочений."
        if status == 403:
            return ("Pleo відмовив (403): у ключа немає потрібного права (accounting-entries:read / :write)"
                    " або API для компанії не ввімкнено." + (f" {msg[:120]}" if msg else ""))
        if status == 429:
            return "Pleo: забагато запитів — продовжимо наступного разу."
        return f"Pleo: HTTP {status}" + (f" — {msg[:160]}" if msg else "")

    # ── компанія ─────────────────────────────────────────────────────────────
    def find_company_id(self) -> str:
        status, data = self._request("GET", "/v1/installations/me")
        if status != 200:
            raise PleoError(self._why(status, data), status=status)
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        res = str(data.get("resource") or inner.get("resource") or "")
        if res.startswith(COMPANY_URN):
            return res[len(COMPANY_URN):]
        raise PleoError("Pleo не назвав компанію ключа (ключ рівня організації?) — впишіть ID компанії вручну.")

    def ensure_company(self) -> str:
        if not self.company_id:
            self.company_id = self.find_company_id()
        return self.company_id

    # ── витрати ──────────────────────────────────────────────────────────────
    def card_purchases(self, start: datetime, end: datetime) -> list[dict]:
        """Витрати по картці за період (як віддав Pleo)."""
        company = self.ensure_company()
        out, after = [], None
        body = {"includeDeleted": False, "families": ["CARD_PURCHASE"],
                "performedAtStart": _iso(start), "performedAtEnd": _iso(end)}
        for _ in range(MAX_PAGES):
            params = {"company_id": company, "limit": 100}
            if after:
                params["after"] = after
            status, data = self._request("POST", "/v1/accounting-entries:search", params=params, body=body)
            if status != 200:
                raise PleoError(self._why(status, data), status=status)
            out.extend(e for e in data.get("data") or [] if isinstance(e, dict))
            page = data.get("pagination") or {}
            if isinstance(page.get("pageInfo"), dict):
                page = page["pageInfo"]
            after = page.get("endCursor")
            if not page.get("hasNextPage") or not after:
                break
        return out

    # ── чек ──────────────────────────────────────────────────────────────────
    def enrich(self, *, minors: int, currency: str, last4: str, merchant: str, performed_at: str,
               files: list[bytes]) -> dict:
        """Прикріпити PDF. {'status': UPLOADED|ACCEPTED|ADDED_TO_RECEIPT_INBOX|UNRESOLVED, 'entry', 'message'}."""
        params = {"amount": int(minors), "currency": currency, "card_last_four_digits": last4,
                  "merchant_name": merchant[:50], "performed_at": performed_at}
        body = {"receipts": [base64.b64encode(b).decode("ascii") for b in files]}
        status, data = self._request("POST", "/v2/accounting-entries:enrich", params=params, body=body)
        d = data.get("data") if isinstance(data.get("data"), dict) else data
        state = str(d.get("receiptStatus") or "")
        if status in (200, 201, 202, 404) and state:
            return {"status": state, "entry": str(d.get("accountingEntryId") or ""),
                    "message": str(d.get("message") or "")[:200]}
        if status >= 500:
            raise PleoError(self._why(status, data), status=status, unknown=True)
        raise PleoError(self._why(status, data), status=status)


# ── зіставлення (без мережі) ─────────────────────────────────────────────────

def _parse_dt(text) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=dt_tz.utc)


def is_amazon(name: str) -> bool:
    n = (name or "").lower()
    return "amazon" in n or "amzn" in n


def entry_view(e: dict) -> dict | None:
    """Витрата Pleo → {id, minors, currency, at, at_text, merchant, has_receipt}."""
    val = e.get("transactionValue") or {}
    try:
        minors = int(val.get("minors"))
    except (TypeError, ValueError):
        return None
    at = _parse_dt(e.get("performedAt"))
    if not e.get("id") or at is None:
        return None
    merchant = (e.get("merchant") or {}).get("name") if isinstance(e.get("merchant"), dict) else ""
    return {"id": str(e["id"]), "minors": minors, "currency": str(val.get("currency") or "").upper(),
            "at": at, "at_text": str(e.get("performedAt")), "merchant": str(merchant or ""),
            "has_receipt": bool(e.get("receiptIds")), "status": str(e.get("status") or "")}


def match(purchase, entries: list[dict], *, days: int, used: set) -> tuple[dict | None, str]:
    """Пара для покупки серед витрат Pleo (entry_view): та сама сума й валюта, продавець Amazon, без чека,
    дата ± days. (витрата, '') або (None, причина). Дві однаково близькі — не вгадуємо."""
    minors = int((purchase.amount * 100).to_integral_value())
    cur = (purchase.currency or "").upper()
    found = []
    for e in entries:
        if e["id"] in used or e["minors"] != minors or e["currency"] != cur or not is_amazon(e["merchant"]):
            continue
        gap = abs((e["at"] - purchase.date).total_seconds())
        if gap > days * 86400 + 43200:
            continue
        found.append((gap, e))
    if not found:
        return None, ""
    free = [(g, e) for g, e in found if not e["has_receipt"]]
    if not free:
        return None, "витрата в Pleo вже має чек"
    free.sort(key=lambda x: x[0])
    if len(free) > 1 and abs(free[0][0] - free[1][0]) < 60:
        return None, "у Pleo дві однакові витрати Amazon того самого часу — прикріпіть вручну"
    return free[0][1], ""
