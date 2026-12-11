"""Операції: розшифрувати файли й занести без повторів, читати записи, категорії й правила.

Без повторів — як decode.bat на ПК: відбиток (сума, валюта, дати, вид, референси, IBAN, призначення); файли
перекриваються (кожен — вікно за ~30 днів), однакові операції в одному файлі лишаються (seq 0…n−1 — найбільша
кількість серед файлів). Новіший файл оновлює рядок операції; категорія, вибрана людиною, лишається.
Усе, що про операцію, — у зашифрованому `ConfirmationEntry.data`; правила — у зашифрованому `PaymentVault.rules`.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from . import crypto
from . import vault as vault_mod

KINDS = {"C": "надходження", "D": "витрата", "RC": "сторно надходження", "RD": "сторно витрати"}
SIGN = {"C": 1, "RD": 1, "D": -1, "RC": -1}
FP_KEYS = ("entry_date", "date", "status", "bank_reference", "end_to_end_reference", "customer_reference",
           "applicant_iban", "purpose")
TEXT_KEYS = ("applicant_name", "purpose", "posting_text", "customer_reference", "end_to_end_reference",
             "transaction_details", "extra_details")
FIELDS = {"text": "увесь текст", "name": "платник / отримувач", "purpose": "призначення", "iban": "IBAN"}
DIRECTIONS = {"any": "будь-які", "in": "надходження", "out": "витрати"}
MANUAL, RULE = "manual", "rule"

DEFAULT_CATEGORIES = [
    ("💶", "Оплати клієнтів", "income", "#2e7d32"),
    ("💰", "Інші надходження", "income", "#66bb6a"),
    ("🛒", "Закупівля товарів", "expense", "#ef6c00"),
    ("👥", "Зарплата", "expense", "#8e24aa"),
    ("🧾", "Податок на зарплату", "expense", "#6a1b9a"),
    ("🏥", "Соцвнески", "expense", "#ad1457"),
    ("🏛", "Податки", "expense", "#c62828"),
    ("🚚", "Доставка", "expense", "#1565c0"),
    ("🏢", "Оренда й офіс", "expense", "#5d4037"),
    ("💳", "Комісії й платежі", "expense", "#546e7a"),
    ("🔁", "Перекази між своїми рахунками", "transfer", "#90a4ae"),
]
DEFAULT_RULES = [
    ("Податок на зарплату", "text", "lohnst", "out"),
    ("Податок на зарплату", "text", "lohnsteuer", "out"),
    ("Податки", "text", "gewerbesteuer", "out"),
    ("Податки", "name", "finanzamt", "out"),
    ("Податки", "name", "finanzkasse", "out"),
    ("Соцвнески", "name", "krankenkasse", "out"),
    ("Соцвнески", "name", "aok", "out"),
    ("Соцвнески", "name", "barmer", "out"),
    ("Соцвнески", "name", "knappschaft", "out"),
    ("Зарплата", "text", "gehalt", "out"),
    ("Зарплата", "text", "lohn", "out"),
    ("Доставка", "name", "dhl", "out"),
    ("Доставка", "name", "ups ", "out"),
    ("Доставка", "name", "united parcel", "out"),
    ("Доставка", "name", "fedex", "out"),
    ("Доставка", "name", "jumingo", "out"),
    ("Комісії й платежі", "text", "entgelt", "out"),
    ("Комісії й платежі", "text", "kontofuehrung", "out"),
    ("Комісії й платежі", "text", "gebuehr", "out"),
    ("Оренда й офіс", "text", "miete", "out"),
    ("Закупівля товарів", "text", "wareneinkauf", "out"),
    ("Перекази між своїми рахунками", "text", "umbuchung", "any"),
    ("Оплати клієнтів", "text", "po-", "in"),
    ("Оплати клієнтів", "text", "ws-", "in"),
    ("Оплати клієнтів", "text", "inv-", "in"),
    ("Оплати клієнтів", "text", "rechnung", "in"),
    ("Оплати клієнтів", "text", "invoice", "in"),
]


def norm(text) -> str:
    t = str(text or "").lower().replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    return re.sub(r"\s+", " ", t).strip()


def amount_text(row: dict) -> tuple[str, str]:
    """(сума як у файлі, валюта) — так само, як decode.bat."""
    value = row.get("amount")
    currency = str(row.get("currency") or "")
    if isinstance(value, dict):
        return str(value.get("amount", "")), str(value.get("currency") or currency)
    text = str(value or "").strip()
    parts = text.split()
    if len(parts) == 2 and re.fullmatch(r"[A-Z]{3}", parts[1]):
        return parts[0], parts[1]
    return text, currency


def canonical(row: dict) -> str:
    amount, currency = amount_text(row)
    return json.dumps([amount, currency] + [str(row.get(k) or "") for k in FP_KEYS], ensure_ascii=False)


def _date(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


@dataclass
class Entry:
    pk: int
    fp: str
    seq: int
    payload: dict
    date: dt.date | None = None
    value_date: dt.date | None = None
    amount: Decimal | None = None
    currency: str = ""
    status: str = ""
    name: str = ""
    iban: str = ""
    bic: str = ""
    purpose: str = ""
    posting: str = ""
    refs: list = field(default_factory=list)

    @property
    def row(self) -> dict:
        return self.payload.get("row") or {}

    @property
    def cat(self):
        return self.payload.get("cat")

    @property
    def cat_by(self) -> str:
        return self.payload.get("by") or ""

    @property
    def note(self) -> str:
        return self.payload.get("note") or ""

    @property
    def kind_label(self) -> str:
        return KINDS.get(self.status, self.status)

    @property
    def direction(self) -> str:
        if self.amount is None or self.amount == 0:
            return ""
        return "in" if self.amount > 0 else "out"

    @property
    def who_name(self) -> str:
        return who(self)

    @property
    def text(self) -> str:
        return " ".join(str(self.row.get(k) or "") for k in TEXT_KEYS)


_IBAN_HEAD = re.compile(r"^\s*([A-Z]{2}\d{2}\d{10,30})\s*(?=\D)")


def _iban_ok(value: str) -> bool:
    s = value[4:] + value[:4]
    digits = "".join(str(int(ch, 36)) for ch in s)
    return len(value) >= 15 and int(digits) % 97 == 1


def split_name(name: str, iban: str = "") -> tuple[str, str]:
    """Деякі записи мають IBAN, приклеєний до імені («DE33…827Max Muster»): → (ім'я, IBAN).
    Лише IBAN з правильною контрольною сумою і лише з цифр після коду країни (DE, AT, PL…)."""
    m = _IBAN_HEAD.match(name or "")
    if not m:
        return name, iban
    head = m.group(1)
    for size in range(len(head), 14, -1):           # довжину IBAN підбираємо за контрольною сумою
        cand = head[:size]
        if _iban_ok(cand):
            rest = (head[size:] + name[m.end():]).strip()
            if rest and not rest[0].isdigit():
                return rest, iban or cand
    return name, iban


def who(e) -> str:
    """Хто: ім'я з операції, без імені — текст операції (напр. «Entgelt»)."""
    return (e.name or e.posting or "—").strip()[:80]


def who_key(text: str) -> str:
    return norm(text)


def make_entry(pk, fp, seq, payload) -> Entry:
    row = payload.get("row") or {}
    raw, currency = amount_text(row)
    try:
        amount = Decimal(raw.replace(",", ".")) if raw else None
    except InvalidOperation:
        amount = None
    status = str(row.get("status") or "").upper()
    if amount is not None and status in SIGN:
        amount = abs(amount) * SIGN[status]          # знак — за видом операції, хоч би як сайт записав суму
    from .refs import find
    e = Entry(pk=pk, fp=fp, seq=seq, payload=payload, date=_date(row.get("entry_date")) or _date(row.get("date")),
              value_date=_date(row.get("date")), amount=amount, currency=(currency or "EUR").upper()[:3],
              status=status, name=str(row.get("applicant_name") or ""), iban=str(row.get("applicant_iban") or ""),
              bic=str(row.get("applicant_bin") or ""), purpose=str(row.get("purpose") or ""),
              posting=str(row.get("posting_text") or ""))
    e.name, e.iban = split_name(e.name, e.iban)
    e.refs = find(e.text)
    return e


def _ident(fp: str, seq: int) -> str:
    return f"{fp}:{seq}"


def _decrypt(dek: bytes, obj) -> dict:
    data = crypto.decrypt_obj(dek, "entry", _ident(obj.fp, obj.seq), obj.data)
    return data if isinstance(data, dict) else {}


def _save(dek: bytes, obj, payload: dict):
    obj.data = crypto.encrypt_obj(dek, "entry", _ident(obj.fp, obj.seq), payload)
    obj.save()


def load(dek: bytes) -> list[Entry]:
    """Усі операції, розшифровані (найновіші першими). Запис, що не відкривається, пропускається."""
    from accounting.models import ConfirmationEntry
    out = []
    for obj in ConfirmationEntry.objects.only("pk", "fp", "seq", "data").iterator(chunk_size=500):
        try:
            out.append(make_entry(obj.pk, obj.fp, obj.seq, _decrypt(dek, obj)))
        except crypto.CryptoError:
            continue
    out.sort(key=lambda e: (e.date or dt.date.min, e.pk), reverse=True)
    return out


# ── категорії й правила ────────────────────────────────────────────────────────

def categories() -> dict:
    from accounting.models import ConfirmationCategory
    return {c.pk: c for c in ConfirmationCategory.objects.all()}


def load_rules(dek: bytes) -> list[dict]:
    v = vault_mod.vault()
    if not v.rules:
        return []
    try:
        rules = crypto.decrypt_obj(dek, "rules", "1", v.rules)
    except crypto.CryptoError:
        return []
    return [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []


def save_rules(dek: bytes, rules: list[dict]):
    from accounting.models import PaymentVault
    clean = []
    for r in rules:
        has = str(r.get("has") or "").strip()[:120]
        if not has or r.get("field") not in FIELDS or r.get("dir") not in DIRECTIONS:
            continue
        try:
            cat = int(r.get("cat"))
        except (TypeError, ValueError):
            continue
        clean.append({"cat": cat, "field": r["field"], "has": has, "dir": r["dir"]})
    PaymentVault.get()
    PaymentVault.objects.filter(pk=1).update(rules=crypto.encrypt_obj(dek, "rules", "1", clean))
    return clean


def ensure_defaults(dek: bytes):
    """Перший раз: стандартні категорії й правила (людина потім змінює як завгодно)."""
    from accounting.models import ConfirmationCategory
    if not ConfirmationCategory.objects.exists():
        for i, (icon, name, kind, color) in enumerate(DEFAULT_CATEGORIES):
            ConfirmationCategory.objects.get_or_create(name=name, defaults={
                "icon": icon, "kind": kind, "color": color, "order": (i + 1) * 10})
    if vault_mod.vault().rules is None:
        by_name = {c.name: c.pk for c in ConfirmationCategory.objects.all()}
        save_rules(dek, [{"cat": by_name[c], "field": f, "has": t, "dir": d}
                         for c, f, t, d in DEFAULT_RULES if c in by_name])


def rule_value(e: Entry, fld: str) -> str:
    if fld == "name":   # ім'я як у файлі (з IBAN, якщо його приклеєно) — старі правила теж діють
        return norm(e.row.get("applicant_name") or e.name)
    if fld == "purpose":
        return norm(e.purpose)
    if fld == "iban":
        return norm(e.iban).replace(" ", "")
    return norm(e.text)


def match(e: Entry, rules: list[dict], cats: dict):
    """(категорія, номер правила) — перше правило, що підходить, або (None, None)."""
    for i, r in enumerate(rules):
        if r.get("cat") not in cats:
            continue
        if r["dir"] != "any" and r["dir"] != e.direction:
            continue
        needle = norm(r["has"])
        if r["field"] == "iban":
            needle = needle.replace(" ", "")
        if needle and needle in rule_value(e, r["field"]):
            return r["cat"], i
    return None, None


def _categorize(payload: dict, e: Entry, rules, cats) -> bool:
    """Категорія за правилами, якщо людина не вибрала свою. True — змінилось."""
    if payload.get("by") == MANUAL and payload.get("cat") in cats:
        return False
    cat, _ = match(e, rules, cats)
    by = RULE if cat else ""
    if payload.get("cat") == cat and (payload.get("by") or "") == by:
        return False
    payload["cat"], payload["by"] = cat, by
    return True


def recategorize(dek: bytes) -> int:
    """Після зміни правил / категорій — усі операції заново (вибране людиною лишається)."""
    from accounting.models import ConfirmationEntry
    rules, cats, changed = load_rules(dek), categories(), 0
    with transaction.atomic():
        for obj in ConfirmationEntry.objects.select_for_update().only("pk", "fp", "seq", "data"):
            try:
                payload = _decrypt(dek, obj)
            except crypto.CryptoError:
                continue
            if payload.get("by") == MANUAL and payload.get("cat") not in cats:
                payload["by"] = ""
            if _categorize(payload, make_entry(obj.pk, obj.fp, obj.seq, payload), rules, cats):
                _save(dek, obj, payload)
                changed += 1
    return changed


def set_category(dek: bytes, pk: int, value) -> Entry:
    """value: id категорії, None — «без категорії» (вибір людини), "auto" — знову за правилами."""
    from accounting.models import ConfirmationEntry
    cats = categories()
    with transaction.atomic():
        obj = ConfirmationEntry.objects.select_for_update().get(pk=pk)
        payload = _decrypt(dek, obj)
        if value == "auto":
            payload["by"] = ""
            _categorize(payload, make_entry(obj.pk, obj.fp, obj.seq, payload), load_rules(dek), cats)
        else:
            if value is not None and value not in cats:
                raise ValueError("category")
            payload["cat"], payload["by"] = value, MANUAL
        _save(dek, obj, payload)
    return make_entry(obj.pk, obj.fp, obj.seq, payload)


def set_note(dek: bytes, pk: int, note: str) -> Entry:
    from accounting.models import ConfirmationEntry
    with transaction.atomic():
        obj = ConfirmationEntry.objects.select_for_update().get(pk=pk)
        payload = _decrypt(dek, obj)
        payload["note"] = str(note or "").strip()[:500]
        _save(dek, obj, payload)
    return make_entry(obj.pk, obj.fp, obj.seq, payload)


def rule_from_entry(dek: bytes, pk: int, by: str) -> dict | None:
    """«📌 Завжди так»: правило за платником (або IBAN) з категорією цієї операції — першим у списку."""
    from accounting.models import ConfirmationEntry
    obj = ConfirmationEntry.objects.get(pk=pk)
    e = make_entry(obj.pk, obj.fp, obj.seq, _decrypt(dek, obj))
    if not e.cat:
        return None
    fld, has = ("iban", e.iban) if by == "iban" else ("name", e.name)
    if not has.strip():
        return None
    rule = {"cat": e.cat, "field": fld, "has": has.strip()[:120], "dir": e.direction or "any"}
    rules = [r for r in load_rules(dek) if not (r.get("field") == fld and norm(r.get("has")) == norm(has))]
    save_rules(dek, [rule] + rules)
    recategorize(dek)
    return rule


def delete_category(dek: bytes, cat_pk: int):
    from accounting.models import ConfirmationCategory
    save_rules(dek, [r for r in load_rules(dek) if r.get("cat") != cat_pk])
    ConfirmationCategory.objects.filter(pk=cat_pk).delete()
    recategorize(dek)


# ── занесення файлів ───────────────────────────────────────────────────────────

def pending_count() -> int:
    from accounting.models import ConfirmationFile
    return ConfirmationFile.objects.filter(imported_at__isnull=True).count()


def import_pending(dek: bytes) -> dict:
    """Нові файли з сайту → операції. Ключі — зі зв'язки (розділ відкритий паролем ключа)."""
    from accounting.models import ConfirmationEntry, ConfirmationFile, PaymentVault
    result = {"files": 0, "new": 0, "updated": 0, "errors": []}
    if not ConfirmationFile.objects.filter(imported_at__isnull=True).exists():
        return result
    with transaction.atomic():
        v = PaymentVault.objects.select_for_update().get(pk=PaymentVault.get().pk)
        keys = vault_mod.secrets(v, dek)
        rules, cats = load_rules(dek), categories()
        existing = {(o.fp, o.seq): o for o in ConfirmationEntry.objects.select_for_update()
                    .only("pk", "fp", "seq", "data")}
        for f in ConfirmationFile.objects.filter(imported_at__isnull=True).order_by("name"):
            secret = keys.get(f.key_id)
            if secret is None:
                f.error = "Зашифровано іншим ключем — завантажте цей ключ у «⚙️ Налаштуваннях»."
                f.save(update_fields=["error"])
                result["errors"].append(f"{f.name}: {f.error}")
                continue
            try:
                doc = crypto.read_statement(bytes(f.data), secret)
            except crypto.CryptoError as e:
                f.error, f.imported_at = str(e)[:200], timezone.now()
                f.save(update_fields=["error", "imported_at"])
                result["errors"].append(f"{f.name}: {e}")
                continue
            at = str(doc.get("fetched_at") or f.name)
            rows = collections.defaultdict(list)
            for row in doc.get("bookings") or []:
                if isinstance(row, dict):
                    rows[crypto.fingerprint(dek, canonical(row))].append(row)
            for fp, same in rows.items():
                for seq, row in enumerate(same):
                    obj = existing.get((fp, seq))
                    if obj is None:
                        payload = {"row": row, "first": f.name, "src": f.name, "at": at, "cat": None, "by": "",
                                   "note": ""}
                        obj = ConfirmationEntry(fp=fp, seq=seq)
                        _categorize(payload, make_entry(None, fp, seq, payload), rules, cats)
                        _save(dek, obj, payload)
                        existing[(fp, seq)] = obj
                        result["new"] += 1
                        continue
                    try:
                        payload = _decrypt(dek, obj)
                    except crypto.CryptoError:
                        continue
                    if at >= str(payload.get("at") or "") and row != payload.get("row"):
                        payload.update(row=row, src=f.name, at=at)
                        _categorize(payload, make_entry(obj.pk, fp, seq, payload), rules, cats)
                        _save(dek, obj, payload)
                        result["updated"] += 1
            f.error, f.imported_at = "", timezone.now()
            f.save(update_fields=["error", "imported_at"])
            result["files"] += 1
    return result
