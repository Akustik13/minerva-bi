"""
jlcpcb/services/wizard.py — 🧭 нове замовлення JLCPCB по кроках (JLCDraft): Gerber → плата → монтаж → компоненти →
закупівля компонентів → ціна → замовлення. Оплата — лише на сайті JLCPCB: Minerva створює замовлення й дає посилання.

Крок за кроком (кожна функція лише змінює чернетку й не надсилає замовлення, крім place_order):

  new(user, …)                — нова чернетка;
  set_gerber(d, upload)       — файл Gerber → MEDIA (jlcpcb/drafts/<pk>/) → uploadGerber (fileKey) → audit (JLCPCB
                                читає шари й розмір) → параметри плати з файлу; крок «Плата»;
  file_key(d, client)         — дійсний fileKey: JLCPCB забуває завантаження (помилка 2500) — завантажуємо той самий
                                файл знову (з диска), людині нічого не треба робити;
  set_pcb(d, values)          — вибір людини → pcb_options.clean → pcbParam;
  set_assembly(d, …)          — монтаж так / ні, сторона, к-сть; BOM (+ колонки) і координати → позиції
                                (JLCDraftLine) і звірка BOM ↔ координати (assembly_files.check);
  quote(d, client)            — ціна плати (calculate) + монтажу й деталей (assembly_quote, якщо JLCPCB дозволив
                                API монтажу) → d.quote; список доставок і строків;
  place_order(d, user, …)     — створити замовлення в JLCPCB (PCB або PCB + монтаж), JLCOrder, закупівля — як
                                для синхронізованих замовлень; оплата — на сайті (pay_url).

Кроки «Компоненти» і «Закупівля компонентів» — jlcpcb/services/parts.py.
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from jlcpcb.models import JLCDraft, JLCDraftLine
from jlcpcb.services import assembly_files, pcb_options
from jlcpcb.services.api import JLCAPIClient, JLCAPIError

logger = logging.getLogger(__name__)

GERBER_MAX_MB = 50
FILE_MAX_MB = 10
GERBER_EXT = (".zip", ".rar")
BOM_EXT = (".xlsx", ".xlsm", ".csv", ".txt", ".tsv")
CPL_EXT = (".csv", ".txt", ".xlsx", ".xlsm", ".pos", ".tsv")
FILE_KEY_TTL = timedelta(hours=12)      # JLCPCB не каже, скільки живе fileKey; старіший — завантажуємо знову
FILE_KEY_LOST = ("2500", "filekey", "file key")
AUDIT_WAITS = (2, 4, 6, 8)              # JLCPCB перевіряє Gerber від кількох секунд до хвилини: 2501 — ще не готово
PAY_URL = "https://jlcpcb.com/user-center/orders/"     # «My Orders» — там кнопка оплати


class WizardError(Exception):
    pass


def client_or_none():
    from jlcpcb.models import JLCConfig
    cfg = JLCConfig.get()
    if not (cfg.app_id and cfg.access_key and cfg.secret_key):
        return None
    return JLCAPIClient.from_config()


def need_client(client=None):
    client = client or client_or_none()
    if client is None:
        raise WizardError("Немає ключів JLCPCB API — впишіть їх у «⚙️ Налаштування JLCPCB».")
    return client


# ── Нова чернетка ─────────────────────────────────────────────────────────────

def new(user, name="", product=None, project=None) -> JLCDraft:
    d = JLCDraft.objects.create(owner=user if getattr(user, "pk", None) else None, name=(name or "")[:200],
                                product=product, project=project, pcb_param=pcb_options.defaults())
    return d


def _save_file(d, field, upload, exts, max_mb, what):
    name = os.path.basename(getattr(upload, "name", "") or "")
    if not name.lower().endswith(exts):
        raise WizardError(f"{what}: потрібен файл {' / '.join(exts)}.")
    size = getattr(upload, "size", 0) or 0
    if size > max_mb * 1024 * 1024:
        raise WizardError(f"{what}: файл більший за {max_mb} МБ.")
    if size == 0:
        raise WizardError(f"{what}: файл порожній.")
    old = getattr(d, field)
    if old:
        try:
            old.delete(save=False)
        except Exception:  # noqa: BLE001
            pass
    data = upload.read()
    getattr(d, field).save(name, ContentFile(data), save=False)
    return name, data


# ── 1. Gerber ─────────────────────────────────────────────────────────────────

def set_gerber(d: JLCDraft, upload, client=None) -> dict:
    """→ {params з файлу, audit}. Помилка JLCPCB — WizardError (файл лишається збереженим)."""
    name, data = _save_file(d, "gerber_file", upload, GERBER_EXT, GERBER_MAX_MB, "Gerber")
    if data[:2] not in (b"PK", b"Ra"):
        raise WizardError("Gerber: це не архів .zip / .rar.")
    d.gerber_name = name[:255]
    d.file_key, d.file_key_at, d.audit, d.quote, d.quoted_at = "", None, {}, {}, None
    if not d.name:
        d.name = os.path.splitext(name)[0][:200]
    d.save()
    client = need_client(client)
    _upload_gerber(d, client)
    d.audit = audit(client, d.file_key)
    found = {} if d.audit.get("error") else pcb_options.from_audit(d.audit)
    if not d.audit.get("error"):
        _save_previews(d, d.audit.get("gerberTop"), d.audit.get("gerberBottom"), d.audit.get("url"))
    p, _ = pcb_options.parse({**(d.pcb_param or {}), **found})
    d.pcb_param = p
    if d.step == "gerber":
        d.step = "pcb"
    d.error = ""
    d.save()
    return {"found": found, "audit": d.audit}


def audit(client, key: str, waits=None) -> dict:
    """Перевірка Gerber JLCPCB (audit/get): шари, розмір, зауваги, картинки, переглядач. Поки JLCPCB ще читає файл
    (2501) — чекаємо `waits` (інакше AUDIT_WAITS) секунд і питаємо ще; не вийшло — {"error", "code"} (параметри
    людина впише сама)."""
    import time
    from jlcpcb.services import jlc_errors
    for wait in (*(AUDIT_WAITS if waits is None else waits), None):
        try:
            res = client.get_pcb_audit(key)
            return res if isinstance(res, dict) else {}
        except JLCAPIError as e:
            if wait is None or jlc_errors.code_of(e) != 2501:
                return {"error": jlc_errors.text(e)[:300], "code": jlc_errors.code_of(e)}
            time.sleep(wait)
    return {}


def _save_previews(d: JLCDraft, top, bottom, viewer=None, color=None) -> None:
    """Копія картинок плати в MEDIA (посилання JLCPCB живуть недовго) → d.audit["previews"]."""
    if not (top or bottom):
        return
    try:
        from jlcpcb.services import previews
        info = previews.save("draft", d.pk, top or "", bottom or "",
                             viewer or ((d.audit or {}).get("previews") or {}).get("viewer") or "")
    except Exception:  # noqa: BLE001 — картинки лише для зручності
        logger.warning("JLC draft %s: previews failed", d.pk, exc_info=True)
        return
    if info["top"] or info["bottom"]:
        info["color"] = color
        d.audit = {**(d.audit or {}), "previews": info}


def _upload_gerber(d: JLCDraft, client) -> str:
    if not d.gerber_file:
        raise WizardError("Спершу завантажте Gerber.")
    try:
        key = client.upload_gerber(d.gerber_file.path, file_name=d.gerber_name or None)
    except JLCAPIError as e:
        d.error = f"Gerber: {e}"[:500]
        d.save(update_fields=["error", "updated_at"])
        raise WizardError(f"JLCPCB не прийняв Gerber: {e}") from e
    d.file_key, d.file_key_at = key, timezone.now()
    d.save(update_fields=["file_key", "file_key_at", "updated_at"])
    return key


def file_key(d: JLCDraft, client, fresh=False) -> str:
    if fresh or not d.file_key or not d.file_key_at or timezone.now() - d.file_key_at > FILE_KEY_TTL:
        return _upload_gerber(d, client)
    return d.file_key


def lost_key(err) -> bool:
    s = str(err).lower()
    return any(w in s for w in FILE_KEY_LOST)


def with_file_key(d: JLCDraft, client, fn):
    """fn(fileKey) — а JLCPCB забув файл (2500) — завантажити ще раз і повторити один раз."""
    key = file_key(d, client)
    try:
        return fn(key)
    except JLCAPIError as e:
        if not lost_key(e):
            raise
        return fn(file_key(d, client, fresh=True))


# ── 2. Плата ──────────────────────────────────────────────────────────────────

def set_pcb(d: JLCDraft, values: dict) -> list:
    _p, errors = pcb_options.clean(values)
    if errors:
        return errors
    d.pcb_param, _ = _full(values)
    if d.assembly and not d.assembly_qty:
        d.assembly_qty = d.pcb_param.get("qty")
    d.quote, d.quoted_at = {}, None
    if d.step in ("gerber", "pcb"):
        d.step = "assembly"
    d.save()
    return []


def _full(values) -> tuple:
    """Усі параметри (і за замовчуванням) — для показу й повторного редагування; у запит іде pcb_options.clean."""
    return pcb_options.parse(values)


def api_pcb_param(d: JLCDraft, for_order=False) -> dict:
    p, errors = pcb_options.clean(d.pcb_param or {}, for_order=for_order)
    if errors:
        raise WizardError(" ".join(errors))
    return p


# ── 3. Монтаж ─────────────────────────────────────────────────────────────────

def set_assembly_options(d: JLCDraft, on: bool, qty=None, side=None, param=None):
    d.assembly = bool(on)
    if qty not in (None, ""):
        try:
            q = int(qty)
        except (TypeError, ValueError):
            raise WizardError("Кількість для монтажу — ціле число.")
        pcb_qty = int((d.pcb_param or {}).get("qty") or 0)
        if q < 2 and on:
            raise WizardError("JLCPCB монтує щонайменше 2 плати.")
        if pcb_qty and q > pcb_qty:
            raise WizardError(f"Змонтувати можна не більше, ніж плат у замовленні ({pcb_qty}).")
        d.assembly_qty = q
    elif on and not d.assembly_qty:
        d.assembly_qty = int((d.pcb_param or {}).get("qty") or 2)
    if side in ("top", "bottom", "both"):
        d.assembly_side = side
    if isinstance(param, dict):
        d.assembly_param = param
    d.quote, d.quoted_at = {}, None
    d.save()


def read_bom(d: JLCDraft, upload=None, mapping=None) -> dict:
    """Файл BOM (новий або збережений) → позиції. mapping {номер колонки: поле} — як вибрала людина.
    → {headers, mapping, preview, lines}."""
    if upload is not None:
        name, data = _save_file(d, "bom_file", upload, BOM_EXT, FILE_MAX_MB, "BOM")
        d.bom_name, d.bom_key = name[:255], ""
    else:
        if not d.bom_file:
            raise WizardError("BOM ще не завантажено.")
        with d.bom_file.open("rb") as f:
            data = f.read()
        name = d.bom_name
    try:
        headers, rows, guessed = assembly_files.read_bom(data, name)
    except assembly_files.AssemblyFileError as e:
        raise WizardError(str(e)) from e
    m = {int(k): v for k, v in (mapping or {}).items() if v in assembly_files.FIELDS or v == ""} if mapping \
        else guessed
    try:
        lines = assembly_files.bom_lines(headers, rows, m)
    except assembly_files.AssemblyFileError as e:
        d.bom_columns = {str(k): v for k, v in m.items()}
        d.save()
        raise WizardError(str(e)) from e
    with transaction.atomic():
        d.bom_columns = {str(k): v for k, v in m.items()}
        d.lines.all().delete()
        JLCDraftLine.objects.bulk_create([JLCDraftLine(
            draft=d, position=i + 1, refs=ln["refs"], value=ln["value"], footprint=ln["footprint"],
            lcsc_hint=ln["lcsc"], mpn=ln["mpn"], manufacturer=ln["manufacturer"], description=ln["description"],
            qty_per=ln["qty_per"], skip=ln["skip"], note=ln["note"],
            source=JLCDraftLine.SRC_NONE if ln["skip"] else JLCDraftLine.SRC_JLC,
        ) for i, ln in enumerate(lines)])
        _recheck(d, lines)
        d.quote, d.quoted_at = {}, None
        d.save()
    return {"headers": headers, "mapping": m, "preview": rows[:8], "lines": len(lines)}


def read_cpl(d: JLCDraft, upload=None) -> dict:
    if upload is not None:
        name, data = _save_file(d, "cpl_file", upload, CPL_EXT, FILE_MAX_MB, "Координати")
        d.cpl_name, d.cpl_key = name[:255], ""
    else:
        if not d.cpl_file:
            raise WizardError("Файл координат ще не завантажено.")
        with d.cpl_file.open("rb") as f:
            data = f.read()
        name = d.cpl_name
    try:
        placements = assembly_files.read_cpl(data, name)
    except assembly_files.AssemblyFileError as e:
        raise WizardError(str(e)) from e
    d.placements = [{"ref": p["ref"], "x": str(p["x"]), "y": str(p["y"]), "side": p["side"],
                     "rot": str(p["rot"]) if p["rot"] is not None else ""} for p in placements]
    _recheck(d)
    d.quote, d.quoted_at = {}, None
    d.save()
    return {"placements": len(placements)}


def line_dicts(d: JLCDraft) -> list:
    return [{"refs": ln.refs, "value": ln.value, "footprint": ln.footprint, "lcsc": ln.part_code or ln.lcsc_hint,
             "mpn": ln.mpn, "qty_per": ln.qty_per, "skip": ln.skip or ln.source == JLCDraftLine.SRC_NONE,
             "description": ln.description} for ln in d.lines.all()]


def placements(d: JLCDraft) -> list:
    from decimal import Decimal
    out = []
    for p in d.placements or []:
        out.append({"ref": p["ref"], "x": Decimal(p["x"]), "y": Decimal(p["y"]), "side": p.get("side") or "top",
                    "rot": Decimal(p["rot"]) if p.get("rot") not in (None, "") else None})
    return out


def _recheck(d: JLCDraft, lines=None):
    if not d.placements:
        d.cpl_check = {}
        return
    lines = lines if lines is not None else line_dicts(d)
    if not lines:
        d.cpl_check = {}
        return
    res = assembly_files.check(lines, placements(d))
    d.cpl_check = res
    if res["sides"] in ("top", "bottom", "both"):
        d.assembly_side = res["sides"]


def jlc_files(d: JLCDraft) -> tuple:
    """BOM і координати у форматі JLCPCB — з вибраними деталями (C-номер заміни) і без «не ставити»."""
    lines = list(d.lines.all())
    parts = {i: ln.part_code for i, ln in enumerate(lines) if ln.part_code}
    bom = assembly_files.bom_file(line_dicts(d), parts)
    cpl = assembly_files.cpl_file(placements(d))
    return bom, cpl


# ── 6. Ціна й доставка ────────────────────────────────────────────────────────

def _money(v):
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(str(v)).quantize(Decimal("0.01")) if v not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def quote(d: JLCDraft, client=None, country=None, post_code=None, achieve_date=None, _again=False) -> dict:
    """Ціна плати від JLCPCB (calculate) + доставки й строки. Монтаж — орієнтовно (parts.summary): ціни монтажу
    JLCPCB через API не дає."""
    if country:
        c = str(country).strip().upper()
        if not c.isalpha() or len(c) != 2:
            raise WizardError("Країна — двома латинськими літерами (DE, AT…).")
        d.country = c
    if post_code is not None:
        d.post_code = str(post_code).strip()[:20]
    if achieve_date not in (None, ""):
        try:
            d.achieve_date = int(achieve_date)
        except (TypeError, ValueError):
            raise WizardError("Строк виготовлення — у годинах (24, 48, 96…).")
    client = need_client(client)
    pcb = api_pcb_param(d)
    try:
        raw = with_file_key(d, client, lambda key: client.calculate_quote(
            file_key=key, pcb_param=pcb, achieve_date=d.achieve_date or 120, country=d.country or "DE",
            post_code=d.post_code, customer_type="company" if company_vat() else ""))
    except JLCAPIError as e:
        from jlcpcb.services import jlc_errors
        raise WizardError(f"JLCPCB не порахував ціну: {jlc_errors.text(e)}") from e
    from jlcpcb.services import calc
    c = calc.parse(raw)
    d.quote = {
        "pcb": c["price"], "weight": c["weight"], "charge_weight": c["charge_weight"],
        "cost": {r["label"]: r["amount"] for r in c["costs"]}, "costs": c["costs"], "ships": c["ships"],
        "builds": c["builds"], "services": c["services"], "service_fees": c["service_fees"],
        "top": c["top"], "bottom": c["bottom"],
        "country": d.country, "achieve_date": d.achieve_date or 120, "pcb_param": pcb,
    }
    color = pcb.get("pcbColor")
    if (c["top"] or c["bottom"]) and ((d.audit or {}).get("previews") or {}).get("color") != color:
        _save_previews(d, c["top"], c["bottom"], color=color)   # картинки в кольорі маски
    d.quoted_at = timezone.now()
    ships = c["ships"]
    if ships and d.shipping_method not in [s["method"] for s in ships]:
        d.shipping_method = ships[0]["method"]
    builds = c["builds"]
    if builds and (d.achieve_date or 120) not in [b["hours"] for b in builds]:
        # такого строку JLCPCB для цієї плати не має: той, з яким JLCPCB рахував (achieveChecked), інакше —
        # стандартний (без доплати); не той, з яким рахував, — ще один розрахунок, щоб ціна була саме для нього
        pick = next((b for b in builds if b["checked"]), None) or min(
            builds, key=lambda b: (_money(b["price"]) or 0, -b["hours"]))
        d.achieve_date = pick["hours"]
        if not pick["checked"] and not _again:
            return quote(d, client=client, _again=True)
    d.quote["achieve_date"] = d.achieve_date or 120     # строк, з яким JLCPCB справді рахував (achieveChecked)
    if d.step in ("gerber", "pcb", "assembly", "parts", "cart"):
        d.step = "price"
    d.error = ""
    d.save()
    return {"message": f"✓ Плата: ${d.quote['pcb'] or '—'} без доставки."}


def quote_view(d: JLCDraft) -> dict:
    """Ціна для сторінки: плата (JLCPCB), доставка (вибрана), монтаж і деталі (орієнтовно)."""
    from decimal import Decimal
    from jlcpcb.services import parts, previews
    q = d.quote or {}
    local = previews.for_draft(d)                  # копія в MEDIA; посилання JLCPCB живуть недовго
    out = {"has": bool(q), "pcb": _money(q.get("pcb")), "ships": q.get("ships") or [], "builds": q.get("builds") or [],
           "top": local["top"] or q.get("top") or "", "bottom": local["bottom"] or q.get("bottom") or "",
           "weight": q.get("weight"),
           "cost": q.get("cost") or {}, "at": d.quoted_at, "stale": False}
    ship = next((s for s in out["ships"] if s["method"] == d.shipping_method), None)
    out["ship"] = ship
    out["ship_price"] = _money(ship["price"]) if ship else None
    if d.quoted_at and q.get("pcb_param") and pcb_options.clean(d.pcb_param or {})[0] != q["pcb_param"]:
        out["stale"] = True
    if d.assembly:
        s = parts.summary(d)
        out["assembly"] = s["assembly"]
        out["parts"] = s["jlc_parts"]
        out["fees"] = s["fees"]
        out["no_price"] = s["no_price"]
        out["joints_unknown"] = s["joints_unknown"]
    total = Decimal("0")
    for k in ("pcb", "ship_price", "assembly", "parts"):
        if out.get(k) is not None:
            total += out[k]
    out["total"] = total.quantize(Decimal("0.01")) if out["pcb"] is not None else None
    return out


# ── 7. Замовлення ─────────────────────────────────────────────────────────────

ADDRESS_FIELDS = ("firstName", "lastName", "companyName", "streetAddress", "addressLine2", "city", "province",
                  "postalCode", "country", "cellOrMobileNumber")
ADDRESS_LABELS = {"firstName": "Ім'я", "lastName": "Прізвище", "companyName": "Компанія",
                  "streetAddress": "Вулиця, будинок", "addressLine2": "Адреса, рядок 2", "city": "Місто",
                  "province": "Земля / область", "postalCode": "Індекс", "country": "Країна (ISO 2)",
                  "cellOrMobileNumber": "Телефон"}
ADDRESS_REQUIRED = ("firstName", "lastName", "streetAddress", "city", "province", "postalCode", "country",
                    "cellOrMobileNumber")
# Ліміти JLCPCB (документація: OrderAddressData) — довше JLCPCB не приймає (помилки 2401–2410)
ADDRESS_LIMITS = {"firstName": 20, "lastName": 20, "companyName": 100, "streetAddress": 35, "addressLine2": 35,
                  "city": 32, "province": 25, "postalCode": 20, "cellOrMobileNumber": 18}


def clean_address(address: dict) -> tuple:
    """Адреса для JLCPCB → (адреса, помилки): обов'язкові поля, довжина за лімітами JLCPCB, країна ISO-2,
    телефон — лише цифри, «+» і «-»."""
    import re
    addr = {k: " ".join(str((address or {}).get(k) or "").split()) for k in ADDRESS_FIELDS}
    addr["country"] = addr["country"].upper()[:2]
    addr["cellOrMobileNumber"] = re.sub(r"[^0-9+\-]", "", addr["cellOrMobileNumber"])
    errors = []
    missing = [ADDRESS_LABELS[k] for k in ADDRESS_REQUIRED if not addr.get(k)]
    if missing:
        errors.append("Адреса: заповніть " + ", ".join(missing) + ".")
    long = [f"{ADDRESS_LABELS[k]} — до {n} символів" for k, n in ADDRESS_LIMITS.items() if len(addr[k]) > n]
    if long:
        errors.append("Адреса довша, ніж приймає JLCPCB: " + "; ".join(long) + ".")
    return addr, errors


def company_vat() -> str:
    """USt-IdNr. фірми («Бухгалтерія → Реквізити»): JLCPCB вимагає податковий номер від фірм з ЄС."""
    try:
        from accounting.models import CompanySettings
        c = CompanySettings.objects.filter(pk=1).first()
        return (c.vat_id or "").replace(" ", "")[:32] if c else ""
    except Exception:  # noqa: BLE001
        return ""


def default_address() -> dict:
    """Адреса фірми — дані відправника перевізника за замовчуванням (як у відправленнях)."""
    try:
        from shipping.models import Carrier
        c = (Carrier.objects.filter(is_active=True, is_default=True).first()
             or Carrier.objects.filter(is_active=True).exclude(sender_street="").first())
    except Exception:  # noqa: BLE001
        c = None
    if c is None:
        return {"country": "DE"}
    first, _, last = (c.sender_name or "").partition(" ")
    return {"firstName": first, "lastName": last, "companyName": c.sender_company, "streetAddress": c.sender_street,
            "city": c.sender_city, "postalCode": c.sender_zip, "country": c.sender_country or "DE",
            "province": c.sender_state, "cellOrMobileNumber": c.sender_phone}


def balance(client=None) -> dict | None:
    """Баланс JPay (JLCPCB може списати замовлення з нього) → {balance, frozen, active} або None."""
    client = client or client_or_none()
    if client is None:
        return None
    try:
        raw = client._request("GET", client.EP_JPAY_BALANCE, timeout=12) or {}
    except JLCAPIError:
        return None
    return {"balance": _money(raw.get("accountBalance")), "frozen": _money(raw.get("freezeAmount")),
            "active": raw.get("jpayAccountStatus") == 1}


def place_order(d: JLCDraft, user, address: dict, shipping_method: str, confirm: bool, client=None,
                vat=None) -> dict:
    """«🚀 Замовити плату через API» — лише без монтажу (Open API монтажу не має). JLCPCB створює справжнє
    замовлення; оплата — з балансу JPay або на сайті (My Orders). Один раз: чернетка під select_for_update."""
    from jlcpcb.models import JLCOrder
    if d.assembly:
        raise WizardError("Плату з монтажем JLCPCB через API не приймає — оформіть на сайті («📦 Файли для "
                          "jlcpcb.com»), потім «🔗 Прив'язати замовлення».")
    if not confirm:
        raise WizardError("Підтвердьте галочкою, що створюєте справжнє замовлення в JLCPCB.")
    if not shipping_method:
        raise WizardError("Виберіть доставку (спершу «💲 Порахувати ціну»).")
    addr, errors = clean_address(address)
    if errors:
        raise WizardError(" ".join(errors))
    vat_number = "".join(str(vat).split())[:32] if vat is not None else company_vat()
    client = need_client(client)
    with transaction.atomic():
        locked = JLCDraft.objects.select_for_update().get(pk=d.pk)
        if locked.status != JLCDraft.DRAFT or locked.order_id:
            raise WizardError("Замовлення з цієї чернетки вже створено.")
        pcb = api_pcb_param(locked, for_order=True)
        locked.address, locked.shipping_method = addr, shipping_method[:100]
        locked.status = JLCDraft.ORDERED                # бронь: другий клік уже не створить друге замовлення
        locked.save(update_fields=["address", "shipping_method", "status", "updated_at"])
    try:
        result = with_file_key(d, client, lambda key: client.create_pcb_order(
            file_key=key, pcb_param=pcb, shipping_address={k: v for k, v in addr.items() if v},
            shipping_method=shipping_method, achieve_date=d.achieve_date or None, tax_vat_number=vat_number))
    except JLCAPIError as e:
        from jlcpcb.services import jlc_errors
        JLCDraft.objects.filter(pk=d.pk).update(status=JLCDraft.DRAFT, error=f"Замовлення: {e}"[:500])
        hint = " На балансі JPay недостатньо коштів — оплатіть на сайті JLCPCB або замовте там із файлами Minerva." \
            if "balance" in str(e).lower() else ""
        raise WizardError(f"JLCPCB не створив замовлення: {jlc_errors.text(e)}{hint}") from e
    except Exception as e:  # noqa: BLE001 — невідомо, чи створено: не повторювати наосліп
        JLCDraft.objects.filter(pk=d.pk).update(error=f"Невідомо, чи створено: {e}"[:500])
        raise WizardError("Немає відповіді JLCPCB — невідомо, чи замовлення створено. Перевірте My Orders на "
                          "jlcpcb.com і за потреби «🔗 Прив'яжіть замовлення».") from e
    result = result if isinstance(result, dict) else {}
    batch = str(result.get("batchNum") or "")
    order_id = str(result.get("orderId") or batch)
    raw = {**result, "pcb_param": pcb, "pcb_values": d.pcb_param or {}, "order_uuid": order_id, "draft": d.pk,
           "created_in_minerva": True}
    q = d.quote or {}
    if q.get("top"):
        raw["gerber_top"] = q["top"]
    if q.get("bottom"):
        raw["gerber_bottom"] = q["bottom"]
    order, _ = JLCOrder.objects.get_or_create(jlc_order_id=order_id or f"draft-{d.pk}", defaults={
        "jlc_order_number": batch, "order_type": JLCOrder.OrderType.PCB, "quantity": pcb.get("qty", 1),
        "local_status": JLCOrder.LocalStatus.ORDERED, "order_date": timezone.localdate(), "raw_data": raw,
        "description": d.gerber_name[:255] if d.gerber_name else "", "file_names": d.gerber_name or "",
        "product": d.product})
    JLCDraft.objects.filter(pk=d.pk).update(order=order, ordered_at=timezone.now(), result=result, error="",
                                            step="order")
    try:
        from jlcpcb.services import previews
        previews.attach_to_order(order, (d.audit or {}).get("previews") or {})   # 🖼 копія картинок плати
    except Exception:  # noqa: BLE001 — картинки лише для зручності
        logger.warning("JLC draft %s: previews to order failed", d.pk, exc_info=True)
    _after_order(order)
    return {"message": f"🚀 Замовлення {batch or order_id} створено в JLCPCB. Оплата — на сайті (My Orders) або з "
                       f"JPay.", "order": order}


def _after_order(order):
    try:
        from jlcpcb.services import purchase
        purchase.sync(order)                          # 🛒 закупівля Minerva — як для синхронізованих замовлень
    except Exception:  # noqa: BLE001
        logger.warning("JLC draft order %s: purchase sync failed", order.pk, exc_info=True)


def link_order(d: JLCDraft, batch: str, client=None) -> dict:
    """Замовлення, оформлене на сайті (монтаж або оплата там) → чернетка: наявне JLCOrder або нове з API."""
    from jlcpcb.models import JLCOrder
    batch = (batch or "").strip().upper()
    if not batch or not batch.startswith("W") or not batch[1:].isdigit():
        raise WizardError("Номер замовлення JLCPCB — як на сайті: W2026120812345678.")
    order = JLCOrder.objects.filter(jlc_order_number=batch).first() or \
        JLCOrder.objects.filter(jlc_order_id=batch).first()
    if order is None:
        client = client or client_or_none()
        raw = {}
        if client is not None:
            try:
                raw = client.get_pcb_order(batch) or {}
            except JLCAPIError as e:
                raise WizardError(f"JLCPCB не знайшов {batch}: {e}") from e
        order = JLCOrder.objects.create(
            jlc_order_id=batch, jlc_order_number=batch, order_type=JLCOrder.OrderType.PCB,
            quantity=int((d.pcb_param or {}).get("qty") or 1), local_status=JLCOrder.LocalStatus.ORDERED,
            order_date=timezone.localdate(), raw_data=raw, description=d.gerber_name[:255],
            file_names=d.gerber_name or "", product=d.product)
        _after_order(order)
    JLCDraft.objects.filter(pk=d.pk).update(order=order, status=JLCDraft.ORDERED, ordered_at=timezone.now(),
                                            step="order", error="")
    return {"message": f"🔗 Чернетку прив'язано до {order.jlc_order_number or order.jlc_order_id}.", "order": order}


def auto_link() -> int:
    """Після синхронізації: чернетка без замовлення, а в JLCPCB з'явилось замовлення з тим самим файлом Gerber
    (назва файлу позиції) — прив'язати. → скільки прив'язано."""
    from jlcpcb.models import JLCOrderLine
    n = 0
    for d in JLCDraft.objects.filter(status=JLCDraft.DRAFT, order__isnull=True).exclude(gerber_name=""):
        stem = os.path.splitext(d.gerber_name)[0]
        if len(stem) < 6:
            continue
        line = (JLCOrderLine.objects.filter(file_name__istartswith=stem, order__created_at__gte=d.created_at)
                .select_related("order").order_by("-order__created_at").first())
        if line:
            JLCDraft.objects.filter(pk=d.pk, order__isnull=True).update(
                order=line.order, status=JLCDraft.ORDERED, ordered_at=timezone.now(), step="order")
            n += 1
    return n


# ── Файли для сайту ───────────────────────────────────────────────────────────

SITE_QUOTE_URL = "https://cart.jlcpcb.com/quote"


def site_package(d: JLCDraft) -> tuple:
    """ZIP для jlcpcb.com: Gerber, BOM і координати у форматі JLCPCB (вибрані деталі), список для Global
    Sourcing, README з параметрами. → (ім'я файлу, bytes)."""
    import csv
    import io
    import zipfile
    from jlcpcb.services import parts
    buf = io.BytesIO()
    base = (os.path.splitext(d.gerber_name)[0] if d.gerber_name else f"jlc-draft-{d.pk}")[:60] or "board"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        if d.gerber_file:
            with d.gerber_file.open("rb") as f:
                z.writestr(d.gerber_name or "gerber.zip", f.read())
        readme = [f"Minerva → JLCPCB: {d}", "", "PCB:", "  " + pcb_options.describe(d.pcb_param or {})]
        p, _ = pcb_options.parse(d.pcb_param or {})
        for o in pcb_options.OPTIONS:
            if not pcb_options.shown(o, p) or o.get("form_only"):
                continue
            v = p.get(o["key"])
            name = dict(o.get("choices") or ()).get(v, v)
            readme.append(f"  {o['label']}: {name}")
        if d.assembly and d.lines.exists():
            bom, cpl = jlc_files(d)
            z.writestr(f"{base}_BOM_JLCPCB.csv", bom)
            if d.placements:
                z.writestr(f"{base}_CPL_JLCPCB.csv", cpl)
            buy = parts.purchase(d)
            if buy["global"]:
                g = io.StringIO()
                w = csv.writer(g, lineterminator="\r\n")
                w.writerow(("Quantity", "Manufacturer Part Number", "Manufacturer", "Description", "Designator",
                            "JLCPCB Part #"))
                for r in buy["global"]:
                    w.writerow((r["need"], r["mpn"], r["manufacturer"], r["description"][:120], r["refs"], r["code"]))
                z.writestr(f"{base}_GLOBAL_SOURCING.csv", g.getvalue().encode("utf-8"))
            readme += ["", "PCBA:", f"  Boards to assemble: {d.assembly_qty or p.get('qty')}",
                       f"  Side: {dict(JLCDraft.SIDES).get(d.assembly_side, d.assembly_side)}",
                       f"  BOM: {base}_BOM_JLCPCB.csv (C-numbers chosen in Minerva)",
                       f"  CPL: {base}_CPL_JLCPCB.csv"]
            if buy["own"]:
                readme.append("  Own / consigned parts (send to JLCPCB): " +
                              ", ".join(r["mpn"] or r["value"] for r in buy["own"])[:600])
            if buy["global"]:
                readme.append(f"  Global Sourcing / pre-order: {base}_GLOBAL_SOURCING.csv")
        readme += ["", f"Order: {SITE_QUOTE_URL}", f"Minerva draft #{d.pk}"]
        z.writestr("README.txt", "\r\n".join(str(x) for x in readme).encode("utf-8"))
    return f"{base}_JLCPCB.zip", buf.getvalue()
