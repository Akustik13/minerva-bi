"""
suppliers/services/bom.py — 🧮 оцінка BOM: файл / вставка / BOM товару → позиції → деталі Mouser або DigiKey
(BomEstimate.platform, suppliers/services/platforms.py) → ціни для тиражів. Один BOM на кількох платформах — кілька
оцінок з однаковим `batch` (create_many); порівняння — suppliers/services/bom_compare.py.

  read_table(data, name)          — Excel (.xlsx), CSV / TXT або вставлений текст → (заголовки, рядки);
  guess(headers)                  — яка колонка що: mpn, manufacturer, qty, refs, description, value, mouser, sku, dnp;
  rows_to_lines(headers, rows, m) — рядки BOM → позиції (однаковий MPN — одна позиція: кількість і позначення разом);
  from_product(product)           — «Ключові компоненти» / «Збирається заздалегідь» товару Minerva → позиції;
  create(user, name, lines, …)    — нова оцінка BOM з позиціями (товар Minerva — за артикулом / MPN), platform;
  create_many(user, name, lines, platforms, …) — та сама BOM на кожній платформі, спільний batch;
  siblings(estimate)              — оцінки того самого BOM на інших платформах;
  match(estimate, client, report) — пошук деталей Mouser (пачками по 10, точно; не знайшли — за початком номера),
                                    вибір деталі (вибір людини MouserChoice → точний MPN і виробник → у наявності,
                                    не котушка, дешевше), знімок деталі в позиції; потім plan();
  start(estimate, user)           — match() у фоні (suppliers/services/jobs.py) → id завдання;
  choose(line, mouser_pn, user)   — людина вибрала деталь (запам'ятовується для цього MPN);
  plan(estimate)                  — без мережі, зі знімків: для кожного тиражу скільки купити (запас %, наш склад,
                                    мінімум і кратність Mouser, вигідніший ступінь ціни), ціна, сума, наявність,
                                    строк, ⏱ коли буде (bom_eta: комірка cell["eta"], тираж v["eta"]) →
                                    {rows, variants, counts}; зберігає estimate.summary;
  bought_before(lines)            — що з цього вже купували (позиції закупівель: деталь Mouser, MPN або товар).

Ціни — Decimal; у JSON (знімок, підсумок) — рядками. Валюта — як відповів Mouser (налаштування «Валюта»).
"""
from __future__ import annotations

import csv
import io
import logging
import math
import re
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from suppliers.services.mouser import MouserError, norm, to_decimal

logger = logging.getLogger(__name__)

MAX_LINES = 500
MAX_BOARDS = 6                      # тиражів в одній оцінці
FALLBACK_MAX = 40                   # пошуків «за початком номера» за один перерахунок (ліміт Mouser 30 / хв)
CANDIDATES_MAX = 6
FIELDS = ("mpn", "manufacturer", "qty", "refs", "description", "value", "mouser", "digikey", "jlcpcb", "sku", "dnp")
FIELD_LABELS = {"mpn": "MPN (артикул виробника)", "manufacturer": "Виробник", "qty": "Кількість на плату",
                "refs": "Позначення", "description": "Опис", "value": "Номінал", "mouser": "Mouser №",
                "digikey": "DigiKey №", "jlcpcb": "JLCPCB / LCSC №", "sku": "Артикул Minerva",
                "dnp": "DNP / не ставити"}
ZERO = Decimal("0")
CENT = Decimal("0.01")


class BomError(Exception):
    pass


# ── Читання таблиці ───────────────────────────────────────────────────────────

def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return " ".join(str(v).split())


def read_table(data, name: str = "") -> tuple:
    """bytes файлу або str вставки → (headers, rows). Рядок заголовків — перший, у якому впізнано ≥ 2 колонки."""
    name = (name or "").lower()
    if isinstance(data, bytes) and (name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK"):
        rows = _read_xlsx(data)
    elif isinstance(data, bytes) and name.endswith(".xls"):
        raise BomError("Старий формат .xls не читається — збережіть BOM як .xlsx або .csv.")
    else:
        text = data if isinstance(data, str) else _decode(data)
        rows = _read_text(text)
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        raise BomError("У файлі немає рядків.")
    head_at = 0
    for i, r in enumerate(rows[:20]):
        if len([f for f in guess(r).values() if f]) >= 2:
            head_at = i
            break
    headers = rows[head_at]
    width = max(len(r) for r in rows)
    headers = headers + [""] * (width - len(headers))
    body = [r + [""] * (width - len(r)) for r in rows[head_at + 1:]]
    return headers, body[:MAX_LINES * 4]


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _read_text(text: str) -> list:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    sample = "\n".join(text.split("\n")[:20])
    counts = {d: sample.count(d) for d in ("\t", ";", ",", "|")}
    delim = max(counts, key=counts.get) if max(counts.values()) else "\t"
    return [[_cell(c) for c in row] for row in csv.reader(io.StringIO(text), delimiter=delim)]


def _read_xlsx(data: bytes) -> list:
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001
        raise BomError(f"Не вдалося відкрити Excel: {type(e).__name__}") from e
    ws = wb.worksheets[0]
    out = []
    for row in ws.iter_rows(values_only=True):
        out.append([_cell(c) for c in row])
        if len(out) > MAX_LINES * 4 + 30:
            break
    wb.close()
    return out


# ── Колонки ───────────────────────────────────────────────────────────────────

def _h(text) -> str:
    return " " + re.sub(r"[^0-9a-zа-яіїєґäöüß#]+", " ", str(text or "").lower()).strip() + " "


def _field_of(header) -> str:
    h = _h(header)
    if not h.strip():
        return ""
    if "mouser" in h:
        return "mouser"
    if "digi key" in h or "digikey" in h or h.startswith((" dk part", " dk pn", " dk # ", " dk nr")):
        return "digikey"
    if " lcsc" in h or " jlc" in h or h.startswith((" c number", " c nr", " c # ")):
        return "jlcpcb"                              # «LCSC Part #», «JLCPCB Part #», «JLC Part»
    if h.startswith((" alt ", " alternative", " second source", " 2nd source", " ersatz", " альтернатив")):
        return ""                                    # другий постачальник / Alt. P/N — не основна деталь
    has_part = any(w in h for w in (" part", " pn ", " p n ", " number", " nr ", " no ", " # ", "teil", "артикул",
                                    " mpn", "nummer"))
    if any(w in h for w in (" manufacturer", " mfr", " mfg", " hersteller", " виробник", " vendor")):
        return "mpn" if has_part else "manufacturer"
    if any(w in h for w in (" mpn ", " part number ", " partnumber ", " part no ", " p n ", " pn ", " part # ",
                            " part ", " bestellnummer ", " teilenummer ")):
        return "mpn"
    if any(w in h for w in (" qty", " quantity", " menge", " anzahl", " кількість", " count ", " stk", " pcs ")):
        return "qty"
    if any(w in h for w in (" designator", " reference", " ref ", " refs ", " refdes", " ref des", " позначення",
                            " bauteil ")):
        return "refs"
    if any(w in h for w in (" dnp", " do not place", " dni ", " not fitted", " populate", " fitted", " fit ",
                            " bestückt", " bestueckt")):
        return "dnp"
    if any(w in h for w in (" sku ", " артикул", " internal", " our part", " minerva")):
        return "sku"
    if any(w in h for w in (" description", " beschreibung", " опис", " comment", " kommentar", " name ")):
        return "description"
    if any(w in h for w in (" value ", " wert ", " номінал")):
        return "value"
    return ""


def guess(headers) -> dict:
    """{номер колонки: поле} — кожне поле лише першій колонці, яка його має."""
    out, used = {}, set()
    for i, h in enumerate(headers):
        f = _field_of(h)
        if f and f not in used:
            out[i] = f
            used.add(f)
        else:
            out[i] = ""
    return out


def _qty_value(text) -> Decimal | None:
    s = str(text or "").strip().replace(",", ".")
    m = re.match(r"^\d+(\.\d+)?", s)
    return Decimal(m.group(0)) if m else None


_TOTAL_RE = re.compile(r"^\s*(total|totals|sum|summe|gesamt|insgesamt|разом|всього|усього|итого)\b", re.I)
_DNP_YES = {"dnp", "yes", "y", "x", "1", "true", "ja", "так", "dni", "nf", "not fitted"}
_FITTED_NO = {"no", "n", "0", "false", "nein", "ні", "dnp", "not fitted"}


def _refs_count(refs: str) -> int:
    n = 0
    for part in re.split(r"[,;\s]+", refs or ""):
        m = re.match(r"^([A-Za-z]+)(\d+)-(?:[A-Za-z]+)?(\d+)$", part)
        if m and int(m.group(3)) >= int(m.group(2)):
            n += int(m.group(3)) - int(m.group(2)) + 1
        elif part:
            n += 1
    return n


def rows_to_lines(headers, rows, mapping: dict, states: list | None = None) -> list:
    """→ [{mpn, manufacturer, qty_per, refs, description, mouser_hint, sku, skip, note}] (однакові MPN — разом).
    `states` (список) — для перегляду: на кожен рядок таблиці (вид, номер позиції): `line` — нова позиція, `merged` —
    додано до позиції з тим самим MPN, `skip` — позиція «не купувати» (DNP / 0 шт), `ignored` — не позиція
    (порожній, «Total», примітка)."""
    col = {f: int(i) for i, f in mapping.items() if f}
    mark = states.append if states is not None else (lambda _x: None)
    dnp_inverted = "dnp" in col and any(w in _h(headers[col["dnp"]]) for w in (" populate", " fitted", " fit ",
                                                                                " bestück", " bestueck"))

    def get(row, f):
        i = col.get(f)
        return row[i].strip() if i is not None and i < len(row) else ""

    merged, order = {}, []
    for row in rows:
        mpn, mouser, sku, dk = get(row, "mpn"), get(row, "mouser"), get(row, "sku"), get(row, "digikey")
        jlc = get(row, "jlcpcb").upper()
        jlc = jlc if _JLC_CODE_RE.match(jlc) else ""
        dk = dk or ""
        desc = get(row, "description")
        value = get(row, "value")
        if value and value.lower() not in desc.lower():
            desc = f"{desc} {value}".strip()
        refs = get(row, "refs")
        mouser = mouser or ""
        if not (mpn or mouser or dk or jlc or sku or desc or refs):
            mark(("ignored", None))
            continue
        if mpn.lower() in ("mpn", "manufacturer part number") or (not mpn and not mouser and not dk and not jlc
                                                                   and not sku and not refs):
            if not desc or desc.lower() in ("description", "comment"):
                mark(("ignored", None))
                continue
        if not (mpn or mouser or dk or jlc or sku or desc) or (not mpn and not mouser and not dk and not jlc
                                                                and _TOTAL_RE.match(refs or desc)):
            mark(("ignored", None))
            continue                                 # рядок «Total» / лише позначення — нічого купувати
        qty = _qty_value(get(row, "qty")) if "qty" in col else None
        if qty is None:
            qty = Decimal(_refs_count(refs) or 1)
        dnp_text = get(row, "dnp").lower()
        skip = (dnp_text in _FITTED_NO) if dnp_inverted else (dnp_text in _DNP_YES)
        if re.search(r"\b(dnp|dni|not fitted|nicht bestückt)\b", f"{desc} {value}".lower()):
            skip = True
        key = norm(mpn) or norm(mouser) or norm(dk) or norm(jlc) or ("sku:" + sku.lower() if sku else "") \
            or ("d:" + desc.lower())
        if key in merged:
            m = merged[key]
            m["qty_per"] += qty
            if refs:
                m["refs"] = f"{m['refs']}, {refs}".strip(", ")
            mark(("merged", order.index(key) + 1))
            continue
        merged[key] = {"mpn": mpn[:120], "manufacturer": get(row, "manufacturer")[:120], "qty_per": qty,
                       "refs": refs, "description": desc[:300], "mouser_hint": mouser[:80], "dk_hint": dk[:80],
                       "jlc_hint": jlc[:20], "sku": sku[:255],
                       "skip": skip or qty == 0, "note": "DNP — не ставиться" if skip else ""}
        order.append(key)
        mark(("skip" if skip or qty == 0 else "line", len(order)))
    lines = [merged[k] for k in order]
    if len(lines) > MAX_LINES:
        raise BomError(f"У BOM {len(lines)} позицій — більше за {MAX_LINES}. Поділіть файл.")
    return lines


_MPN_KEYS = ("manufacturer part number", "mfr part number", "mpn", "part number", "manufacturer part",
             "hersteller-teilenummer", "артикул виробника")


def product_mpn(product) -> str:
    attrs = product.tech_attributes if isinstance(getattr(product, "tech_attributes", None), dict) else {}
    for k, v in attrs.items():
        if str(k).strip().lower() in _MPN_KEYS and str(v or "").strip():
            return str(v).strip()[:120]
    return product.sku


def from_product(product) -> list:
    """Компоненти товару (ProductComponent) → позиції; із груп заміни — лише перший за черговістю."""
    lines, seen_groups = [], set()
    comps = list(product.components.select_related("component").order_by("alt_group", "alt_order", "pk"))
    for c in comps:
        if c.alt_group:
            if c.alt_group in seen_groups:
                continue
            seen_groups.add(c.alt_group)
        p = c.component
        note = []
        if c.optional:
            note.append("необов'язковий")
        if c.alt_group:
            note.append(f"🔁 група заміни «{c.alt_group}» — узято перший")
        lines.append({"mpn": product_mpn(p), "manufacturer": (p.manufacturer or "")[:120], "qty_per": c.qty_per,
                      "refs": c.note[:200] if c.note else "", "description": (p.name or "")[:300], "mouser_hint": "",
                      "sku": p.sku, "product": p, "skip": False, "note": " · ".join(note)})
    return lines


# ── Створення ─────────────────────────────────────────────────────────────────

def parse_boards(text) -> list:
    out = []
    for part in re.split(r"[,;\s]+", str(text or "")):
        try:
            n = int(Decimal(part.replace(",", ".")))
        except Exception:  # noqa: BLE001
            continue
        if 1 <= n <= 10_000_000 and n not in out:
            out.append(n)
    return sorted(out)[:MAX_BOARDS] or [1]


def create(user, name, lines, *, source="file", source_name="", product=None, project=None, boards=None,
           cfg=None, platform="mouser", batch="", region="", price_currency=""):
    """region / price_currency — 🌍 регіон і валюта цін (лише там, де платформа їх приймає: platforms.regional)."""
    from inventory.services.stock import resolve_sku
    from suppliers.models import BomEstimate, BomLine, MouserSettings
    from suppliers.services import platforms
    if not lines:
        raise BomError("У BOM немає жодної позиції (не впізнано колонок MPN / кількості?).")
    cfg = cfg or MouserSettings.get()
    platform = platforms.clean(platform)
    region, want = ((platforms.clean_region(region), platforms.clean_currency(price_currency))
                    if platforms.regional(platform) else ("", ""))
    with transaction.atomic():
        est = BomEstimate.objects.create(
            name=(name or source_name or "BOM")[:200], owner=user if getattr(user, "pk", None) else None,
            source=source, source_name=(source_name or "")[:255], product=product, project=project,
            boards=", ".join(str(b) for b in parse_boards(boards or "1, 10, 100")),
            spare_pct=cfg.spare_pct, use_stock=cfg.use_stock, optimize_breaks=cfg.optimize_breaks,
            currency=platforms.currency(platform, want) or cfg.currency_code, platform=platform, batch=batch or "",
            price_region=region, price_currency=want)
        objs = []
        for i, ln in enumerate(lines[:MAX_LINES], start=1):
            prod = ln.get("product") or (resolve_sku(ln["sku"]) if ln.get("sku") else None) or \
                (resolve_sku(ln["mpn"]) if ln.get("mpn") else None)
            objs.append(BomLine(estimate=est, position=i, refs=str(ln.get("refs") or "")[:4000],
                                mpn=str(ln.get("mpn") or "")[:120], manufacturer=str(ln.get("manufacturer") or "")[:120],
                                description=str(ln.get("description") or "")[:300],
                                qty_per=Decimal(str(ln.get("qty_per") or 1)),
                                mouser_hint=str(ln.get("mouser_hint") or "")[:80],
                                dk_hint=str(ln.get("dk_hint") or "")[:80],
                                jlc_hint=str(ln.get("jlc_hint") or "")[:20], product=prod,
                                skip=bool(ln.get("skip")), note=str(ln.get("note") or "")[:300]))
        BomLine.objects.bulk_create(objs)
    return est


def create_many(user, name, lines, platforms_list, **kw) -> list:
    """Та сама BOM на кожній платформі (порядок — як у platforms.KEYS), спільний batch → [оцінки]."""
    import secrets as _secrets
    from suppliers.services import platforms
    wanted = [p for p in platforms.KEYS if p in set(platforms_list or [])] or [platforms.MOUSER]
    batch = _secrets.token_hex(6) if len(wanted) > 1 else ""
    return [create(user, name, [dict(ln) for ln in lines], platform=p, batch=batch, **kw) for p in wanted]


def siblings(estimate) -> list:
    """Оцінки того самого BOM на інших платформах (той самий batch), за платформою."""
    if not estimate.batch:
        return []
    from suppliers.services import platforms
    order = {p: i for i, p in enumerate(platforms.KEYS)}
    rows = list(type(estimate).objects.filter(batch=estimate.batch).exclude(pk=estimate.pk))
    return sorted(rows, key=lambda e: (order.get(e.platform, 9), e.pk))


_JLC_CODE_RE = re.compile(r"^C\d{1,9}$")
_SEARCH_NOTES = ("🔁", "немає MPN —")
COPY_MAX = 10


def _own_note(note) -> str:
    """Примітка позиції без того, що дописав пошук на платформі (заміна, помилка, «немає MPN»)."""
    keep = [x for x in str(note or "").split(" · ")
            if x and not x.startswith(_SEARCH_NOTES) and "Mouser" not in x and "DigiKey" not in x
            and "JLCPCB" not in x]
    return " · ".join(keep)[:300]


def lines_of(estimate) -> list:
    """Позиції оцінки як рядки для create() — те, що було в BOM, без знайдених деталей."""
    return [{"position": ln.position, "refs": ln.refs, "mpn": ln.mpn, "manufacturer": ln.manufacturer,
             "description": ln.description, "qty_per": ln.qty_per, "mouser_hint": ln.mouser_hint,
             "dk_hint": ln.dk_hint, "jlc_hint": ln.jlc_hint, "product": ln.product, "skip": ln.skip,
             "note": _own_note(ln.note)}
            for ln in estimate.lines.select_related("product").order_by("position", "pk")]


def copy_to(estimate, platform, user=None, region="", price_currency="") -> tuple:
    """Той самий BOM ще на іншій платформі (дія списку, «＋ Ще на …» на сторінці оцінки, агент) → (оцінка, створено).

    Нова оцінка: ті самі позиції (№, позначення, MPN, виробник, опис, кількість, номери з BOM, товар Minerva,
    «не купувати»), назва, тиражі, запас, склад, проєкт; деталі й ціни шукаються заново (bom.start). Спільний
    batch — у оцінки без нього з'являється новий. На цій платформі вже є оцінка того самого BOM — вона, (…, False).
    region / price_currency — 🌍 для нової оцінки (порожньо — як у цієї оцінки, інакше налаштування платформи)."""
    import secrets as _secrets
    from suppliers.models import BomEstimate, BomLine, MouserSettings
    from suppliers.services import platforms
    if platform not in platforms.KEYS:
        raise BomError(f"Невідома платформа: {platform}.")
    if platforms.clean(estimate.platform) == platform:
        raise BomError(f"Ця оцінка вже на {platforms.name(platform)}.")
    with transaction.atomic():
        src = BomEstimate.objects.select_for_update().get(pk=estimate.pk)
        if not src.batch:
            src.batch = _secrets.token_hex(6)
            BomEstimate.objects.filter(pk=src.pk).update(batch=src.batch)
        estimate.batch = src.batch
        have = BomEstimate.objects.filter(batch=src.batch, platform=platform).order_by("pk").first()
        if have is not None:
            return have, False
        reg = platforms.clean_region(region or src.price_region) if platforms.regional(platform) else ""
        want = platforms.clean_currency(price_currency or src.price_currency) if platforms.regional(platform) else ""
        new = BomEstimate.objects.create(
            name=src.name, owner=user if getattr(user, "pk", None) else src.owner, source=src.source,
            source_name=src.source_name, product=src.product, project=src.project, boards=src.boards,
            spare_pct=src.spare_pct, use_stock=src.use_stock, optimize_breaks=src.optimize_breaks,
            currency=platforms.currency(platform, want) or MouserSettings.get().currency_code, platform=platform,
            batch=src.batch, price_region=reg, price_currency=want)
        BomLine.objects.bulk_create([
            BomLine(estimate=new, position=ln["position"], refs=ln["refs"], mpn=ln["mpn"],
                    manufacturer=ln["manufacturer"], description=ln["description"], qty_per=ln["qty_per"],
                    mouser_hint=ln["mouser_hint"], dk_hint=ln["dk_hint"], jlc_hint=ln["jlc_hint"],
                    product=ln["product"], skip=ln["skip"], note=ln["note"])
            for ln in lines_of(src)])
    return new, True


# ── Підбір деталей ────────────────────────────────────────────────────────────

_UNSAFE_NAME_RE = re.compile(r"[^\w.()+&,-]+", re.U)
_DATE_IN_NAME_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}\.\d{1,2}\.\d{2,4}|(?<!\d)20\d{6}(?!\d)")
NAME_STEM_MAX = 80


def file_name(estimate, tail: str, ext: str) -> str:
    """Назва файлу, що вивантажується з кошторису: «<назва кошторису>_<tail>[_<дата>].<ext>».

    «AoA Anchor Produkt BOM 2026-12-08» + «Mouser_10pcs» → «AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_10pcs.xlsx».
    Дата вивантаження — лише якщо в назві дати ще немає. Символи, яких не любить Windows, і пробіли — «_»;
    літери будь-якої мови лишаються (заголовок — django.utils.http.content_disposition_header)."""
    stem = _UNSAFE_NAME_RE.sub("_", estimate.name or "").strip("._-")[:NAME_STEM_MAX].strip("._-")
    stem = re.sub(r"_{2,}", "_", stem) or f"BOM-{estimate.pk}"
    parts = [stem, tail] if tail else [stem]
    if not _DATE_IN_NAME_RE.search(stem):
        parts.append(f"{timezone.localdate():%Y-%m-%d}")
    return "_".join(parts) + "." + ext


def _mfr_word(text) -> str:
    words = [w for w in re.split(r"[^a-z0-9]+", str(text or "").lower()) if len(w) >= 3
             and w not in ("inc", "ltd", "llc", "corp", "gmbh", "the", "electronics", "semiconductor", "semiconductors",
                           "technology", "technologies", "co")]
    return words[0] if words else ""


def _price_at(breaks, qty) -> Decimal | None:
    price = None
    for b_qty, b_price in breaks or []:
        if qty >= int(b_qty) or price is None:
            price = to_decimal(b_price)
        if qty < int(b_qty):
            break
    return price


def _score(p, need=1):
    """Менше — краще: є ціна, у наявності вистачає, (JLCPCB: Basic / Preferred перед Extended), не застаріла,
    не котушка, дешевше."""
    price = _price_at(p.get("breaks"), max(need, p.get("min") or 1))
    return (0 if p.get("breaks") else 1, 0 if (p.get("stock") or 0) >= need else (1 if p.get("stock") else 2),
            int(p.get("prefer") or 0), 1 if p.get("obsolete") else 0, 1 if p.get("reel") else 0,
            price if price is not None else Decimal("1e9"))


def image_url(p) -> str:
    """Фото деталі зі знімка — https:// (http → https) або копія в Minerva /media/thumbs/ (фото JLCPCB —
    jlcpcb.services.part_images), інакше ''."""
    from django.conf import settings
    u = str((p or {}).get("image") or "").strip()
    own = f"{settings.MEDIA_URL}thumbs/"
    if u.startswith(own) and ".." not in u and len(u) <= 300 and not any(c in u for c in ' "<>\\'):
        return u
    if u.startswith("//"):
        u = "https:" + u
    if u[:7].lower() == "http://":
        u = "https://" + u[7:]
    return u if u[:8].lower() == "https://" and len(u) <= 500 and not any(c in u for c in ' "<>') else ""


def _compact(p) -> dict:
    first = p["breaks"][0] if p.get("breaks") else None
    return {"mouser_pn": p["mouser_pn"], "mpn": p["mpn"], "manufacturer": p["manufacturer"],
            "description": (p.get("description") or "")[:90], "stock": p.get("stock") or 0,
            "price": first[1] if first else "", "price_qty": first[0] if first else 0,
            "currency": p.get("currency") or "", "reel": bool(p.get("reel")), "lifecycle": p.get("lifecycle") or "",
            "obsolete": bool(p.get("obsolete")), "url": p.get("url") or "", "image": image_url(p)}


def select(candidates, line, need=1) -> tuple:
    """(деталь або None, стан EXACT / SEVERAL / NONE, інші варіанти)."""
    from suppliers.models import BomLine
    if not candidates:
        return None, BomLine.NONE, []
    pool = list(candidates)
    key = norm(line.mpn)
    if key:
        same = [p for p in pool if norm(p["mpn"]) == key]
        pool = same or pool
    word = _mfr_word(line.manufacturer)
    if word:
        mine = [p for p in pool if word in p["manufacturer"].lower() or _mfr_word(p["manufacturer"]) in
                line.manufacturer.lower()]
        pool = mine or pool
    pool.sort(key=lambda p: _score(p, need))
    best = pool[0]
    groups = {(norm(p["mpn"]), _mfr_word(p["manufacturer"])) for p in pool}
    exact_mpn = bool(key) and norm(best["mpn"]) == key
    hint = _hint(line, best.get("platform"))
    state = BomLine.EXACT if (len(groups) == 1 and (exact_mpn or norm(hint) == norm(best["mouser_pn"])
                                                     or not key)) else BomLine.SEVERAL
    others = [_compact(p) for p in sorted(candidates, key=lambda p: _score(p, need)) if p is not best]
    return best, state, others[:CANDIDATES_MAX]


def _need_hint(line, boards) -> int:
    try:
        return max(1, math.ceil(float(line.qty_per) * max(boards)))
    except (TypeError, ValueError):
        return 1


def _hint(ln, platform) -> str:
    if platform == "digikey":
        return ln.dk_hint
    if platform == "jlcpcb":
        return getattr(ln, "jlc_hint", "") or ""
    return ln.mouser_hint


def _jlc_choices(lines) -> dict:
    """✋ Вибір деталей майстра нового замовлення JLCPCB (JLCPartChoice, ключ «m:<MPN>») — {MPN: C-номер}."""
    try:
        from jlcpcb.models import JLCPartChoice
    except ImportError:                                  # pragma: no cover — застосунок jlcpcb завжди є
        return {}
    keys = ["m:" + norm(ln.mpn) for ln in lines if ln.mpn]
    return {c.key[2:]: c.part_code for c in JLCPartChoice.objects.filter(key__in=keys)}


def match(estimate, client=None, report=None, fallback_max=FALLBACK_MAX) -> dict:
    """Знайти деталі на платформі оцінки (див. опис модуля). → {found, several, none, errors}."""
    from suppliers.models import BomEstimate, BomLine, MouserChoice
    from suppliers.services import platforms
    platform = platforms.clean(estimate.platform)
    client = client or platforms.client_for(estimate)
    report = report or (lambda text: None)
    lines = list(estimate.lines.select_related("product").filter(skip=False))
    boards = parse_boards(estimate.boards)
    choices = {c.mpn_key: c.mouser_pn for c in MouserChoice.objects.filter(
        platform=platform, mpn_key__in=[norm(ln.mpn) for ln in lines if ln.mpn])}
    if platform == platforms.JLCPCB:
        choices = {**_jlc_choices(lines), **choices}

    def key_of(ln):
        if ln.match == BomLine.CHOSEN and ln.mouser_pn:
            return ln.mouser_pn
        return _hint(ln, platform) or choices.get(norm(ln.mpn)) or ln.mpn

    numbers = [key_of(ln) for ln in lines if key_of(ln)]
    report(f"🔎 Шукаю на {platforms.name(platform)} {len(numbers)} номерів…")
    if hasattr(client, "progress"):
        client.progress = report
    BomEstimate.objects.filter(pk=estimate.pk).update(status=BomEstimate.PRICING, error="")
    try:
        found = client.search_numbers(numbers, exact=True)
    except MouserError as e:
        BomEstimate.objects.filter(pk=estimate.pk).update(status=BomEstimate.ERROR, error=str(e)[:500])
        raise
    index = {}
    for p in found:
        for k in {norm(p["mouser_pn"]), norm(p["mpn"])}:
            if k:
                index.setdefault(k, []).append(p)
    out = {"found": 0, "several": 0, "none": 0, "errors": 0}
    fallbacks = 0
    for i, ln in enumerate(lines, start=1):
        if i % 10 == 0:
            report(f"🧮 Підбираю деталі: {i} / {len(lines)}")
        k = key_of(ln)
        if not k:
            ln.match, ln.part, ln.candidates = BomLine.NONE, {}, []
            ln.note = _note(ln.note, "немає MPN — знайдіть деталь пошуком")
            ln.save(update_fields=["match", "part", "candidates", "note"])
            out["none"] += 1
            continue
        cands = index.get(norm(k), [])
        if ln.match == BomLine.CHOSEN and ln.mouser_pn:
            hit = next((p for p in cands if norm(p["mouser_pn"]) == norm(ln.mouser_pn)), None)
            if hit:
                ln.part = hit
                ln.save(update_fields=["part"])
                out["found"] += 1
                continue
        if not cands and k != ln.mpn and ln.mpn:              # підказка / вибір застаріли — шукаємо за MPN
            cands = index.get(norm(ln.mpn), [])
        if not cands and ln.mpn and fallbacks < fallback_max:
            fallbacks += 1
            try:
                more = client.search_numbers([ln.mpn], exact=False)
            except MouserError as e:
                ln.match, ln.note = BomLine.ERROR, _note(ln.note, str(e)[:120])
                ln.save(update_fields=["match", "note"])
                out["errors"] += 1
                if e.code in ("day_limit", "rate_limited", "bad_key", "no_key"):
                    break
                continue
            pre = norm(ln.mpn)
            cands = [p for p in more if norm(p["mpn"]).startswith(pre) or norm(p["mouser_pn"]).endswith(pre)]
        best, state, others = select(cands, ln, _need_hint(ln, boards))
        if best and choices.get(norm(ln.mpn)) and norm(best["mouser_pn"]) == norm(choices[norm(ln.mpn)]):
            state = BomLine.CHOSEN
        if best and best["mpn"] and norm(best["mpn"]) != norm(ln.mpn) and state == BomLine.EXACT and ln.mpn:
            state = BomLine.SEVERAL
        ln.match = state
        ln.mouser_pn = best["mouser_pn"] if best else ""
        ln.part = best or {}
        ln.candidates = others
        if best and not ln.manufacturer:
            ln.manufacturer = best["manufacturer"][:120]
        if best and not ln.description:
            ln.description = best["description"][:300]
        if not ln.product_id:
            from inventory.services.stock import resolve_sku
            prod = resolve_sku(ln.mpn) if ln.mpn else None
            ln.product = prod
        ln.save(update_fields=["match", "mouser_pn", "part", "candidates", "manufacturer", "description", "product"])
        out["found" if state in (BomLine.EXACT, BomLine.CHOSEN) else ("several" if best else "none")] += 1
    estimate.refresh_from_db()
    estimate.status = BomEstimate.PRICED
    estimate.priced_at = timezone.now()
    cur = next((ln.part.get("currency") for ln in estimate.lines.all() if ln.part.get("currency")), "")
    if cur:
        estimate.currency = cur[:3]
    estimate.save(update_fields=["status", "priced_at", "currency", "updated_at"])
    plan(estimate)
    return out


def _note(old, add) -> str:
    old = old or ""
    return old if add in old else f"{old} · {add}".strip(" ·")[:300]


def start(estimate, user, alt_ai=False) -> str:
    """Пошук деталей у фоні; платформа з auto_alt (JLCPCB) — ще й 🔁 аналоги одразу, alt_ai — з 🧠 AI (параметри з
    MPN і відомі аналоги під склад цієї платформи, mouser_alt.ai_system)."""
    from suppliers.services import jobs, platforms

    def run(report):
        out = match(estimate, report=report)
        text = (f"✓ {platforms.name(estimate.platform)}: знайдено {out['found']}, кілька варіантів "
                f"{out['several']}, не знайдено {out['none']}" + (f", помилок {out['errors']}" if out["errors"] else ""))
        if platforms.info(estimate.platform)["auto_alt"]:
            from suppliers.services import mouser_alt
            if mouser_alt.targets(estimate):              # 🔁 аналоги одразу: без деталі, без MPN, не продається
                alt = mouser_alt.find_many(estimate, user=user, ai=bool(alt_ai) and mouser_alt.ai_ready(),
                                           propose=True, replace_obsolete=True, report=report)
                text += " · " + mouser_alt.summary_text(alt)
        if platforms.clean(estimate.platform) == platforms.JLCPCB:
            from suppliers.services import jlc_parts
            try:
                jlc_parts.backfill_estimate(estimate, report)    # 🖼 фото деталям, знайденим за C-номером
            except Exception:  # noqa: BLE001 — фото лише прикраса
                logger.warning("jlc images", exc_info=True)
        return {"message": text}
    return jobs.start(user, f"BOM {estimate.pk}", run, progress=True)


def choose(line, mouser_pn, user=None, part_data=None) -> None:
    """Людина вибрала деталь: знімок (з варіантів або пошуку), стан «✋ Вибрано», запам'ятати для MPN."""
    from suppliers.models import BomLine, MouserChoice
    from suppliers.services import platforms
    platform = platforms.clean(line.estimate.platform)
    mouser_pn = str(mouser_pn or "").strip()
    if not mouser_pn:
        raise BomError(f"Не вказано деталь {platforms.name(platform)}.")
    data = part_data
    if data is None:
        if line.part.get("mouser_pn") and norm(line.part["mouser_pn"]) == norm(mouser_pn):
            data = line.part
        else:
            hits = platforms.client_for(line.estimate).search_numbers([mouser_pn], exact=True)
            data = next((p for p in hits if norm(p["mouser_pn"]) == norm(mouser_pn)), None)
            if data is None:
                raise BomError(f"{platforms.name(platform)} не знайшов деталь «{mouser_pn}».")
    old = line.part if line.part.get("mouser_pn") else None
    others = [c for c in (line.candidates or []) if norm(c.get("mouser_pn")) != norm(data["mouser_pn"])]
    if old and norm(old["mouser_pn"]) != norm(data["mouser_pn"]):
        others = [_compact(old)] + others
    line.mouser_pn, line.part, line.match = data["mouser_pn"], data, BomLine.CHOSEN
    line.candidates = others[:CANDIDATES_MAX]
    line.save(update_fields=["mouser_pn", "part", "match", "candidates"])
    if line.mpn:
        MouserChoice.objects.update_or_create(platform=platform, mpn_key=norm(line.mpn)[:120], defaults={
            "mpn": line.mpn[:120], "mouser_pn": data["mouser_pn"][:80],
            "user": user if getattr(user, "pk", None) else None})
        if platform == platforms.JLCPCB:                  # той самий вибір і в майстрі нового замовлення JLCPCB
            from jlcpcb.models import JLCPartChoice
            JLCPartChoice.objects.update_or_create(key=("m:" + norm(line.mpn))[:200], defaults={
                "part_code": data["mouser_pn"][:20], "label": line.mpn[:200],
                "user": user if getattr(user, "pk", None) else None})
    plan(line.estimate)


# ── Розрахунок ────────────────────────────────────────────────────────────────

def order_qty(need: int, part: dict) -> int:
    """Скільки замовити: не менше за мінімум, кратно «Mult» Mouser."""
    if need <= 0:
        return 0
    q = max(int(need), int(part.get("min") or 1))
    mult = int(part.get("mult") or 1)
    if mult > 1 and q % mult:
        q = (q // mult + 1) * mult
    return q


def buy(need: int, part: dict, optimize=True) -> dict:
    """{qty, unit, total, note} для потреби need за ступенями ціни деталі (unit / total — Decimal або None)."""
    q = order_qty(need, part)
    if q == 0:
        return {"qty": 0, "unit": ZERO, "total": ZERO, "note": ""}
    breaks = part.get("breaks") or []
    unit = _price_at(breaks, q)
    if unit is None:
        return {"qty": q, "unit": None, "total": None, "note": "без ціни"}
    total = (unit * q).quantize(CENT, ROUND_HALF_UP)
    note = ""
    if optimize:
        for b_qty, _price in breaks:
            if int(b_qty) <= q:
                continue
            q2 = order_qty(int(b_qty), part)
            u2 = _price_at(breaks, q2)
            if u2 is None:
                continue
            t2 = (u2 * q2).quantize(CENT, ROUND_HALF_UP)
            if t2 <= total:
                note = f"💡 {q2} шт за ступенем дешевше або так само, як {q} шт ({t2} замість {total})"
                q, unit, total = q2, u2, t2
    return {"qty": q, "unit": unit, "total": total, "note": note}


def _available(products) -> dict:
    if not products:
        return {}
    from inventory.models import Product
    from inventory.services.stock import annotate_stock
    return {p.pk: max(Decimal(p._available or 0), ZERO)
            for p in annotate_stock(Product.objects.filter(pk__in=products))}


def plan(estimate, save=True) -> dict:
    """Зі знімків деталей (без мережі): рядки й підсумок для кожного тиражу. Див. опис модуля."""
    from suppliers.models import BomLine
    from suppliers.services import bom_eta
    today = timezone.localdate()
    lines = list(estimate.lines.select_related("product"))
    boards = parse_boards(estimate.boards)
    spare = Decimal(estimate.spare_pct or 0) / 100
    have = _available({ln.product_id for ln in lines if ln.product_id}) if estimate.use_stock else {}
    variants = [{"boards": b, "total": ZERO, "priced": 0, "missing": 0, "short": 0, "from_stock": 0, "lead_days": 0,
                 "obsolete": 0} for b in boards]
    rows = []
    counts = {"lines": len(lines), "found": 0, "several": 0, "none": 0, "skipped": 0, "obsolete": 0, "no_price": 0}
    currency = estimate.currency or ""
    for ln in lines:
        p = ln.part or {}
        currency = currency or p.get("currency") or ""
        row = {"line": ln, "part": p, "cells": [], "have": have.get(ln.product_id) if ln.product_id else None}
        if ln.skip:
            counts["skipped"] += 1
        elif ln.match in (BomLine.EXACT, BomLine.CHOSEN):
            counts["found"] += 1
        elif ln.match == BomLine.SEVERAL:
            counts["several"] += 1
        else:
            counts["none"] += 1
        if p.get("obsolete") and not ln.skip:
            counts["obsolete"] += 1
        for v, b in zip(variants, boards):
            cell = {"boards": b}
            if ln.skip:
                cell.update(state="skip")
                row["cells"].append(cell)
                continue
            need = math.ceil(Decimal(ln.qty_per) * b * (1 + spare) - Decimal("1e-9"))
            stock_have = row["have"] or ZERO
            from_stock = min(Decimal(need), stock_have) if row["have"] is not None else ZERO
            to_buy = max(0, int(need - from_stock))
            cell.update(need=need, from_stock=int(from_stock), to_buy=to_buy)
            if to_buy == 0:
                cell.update(state="stock", qty=0, total=ZERO, eta=bom_eta.cell(0, p, today, own=True))
                v["from_stock"] += 1
                row["cells"].append(cell)
                continue
            if not p.get("mouser_pn"):
                cell.update(state="none")
                v["missing"] += 1
                row["cells"].append(cell)
                continue
            b_ = buy(to_buy, p, estimate.optimize_breaks)
            cell.update(qty=b_["qty"], unit=b_["unit"], total=b_["total"], note=b_["note"],
                        eta=bom_eta.cell(b_["qty"], p, today))
            if b_["total"] is None:
                cell["state"] = "no_price"
                v["missing"] += 1
            else:
                v["total"] += b_["total"]
                v["priced"] += 1
                stock = int(p.get("stock") or 0)
                if stock >= b_["qty"]:
                    cell["state"] = "ok"
                else:
                    cell["state"] = "short"
                    v["short"] += 1
                    if p.get("lead_days"):
                        v["lead_days"] = max(v["lead_days"], int(p["lead_days"]))
            if p.get("obsolete"):
                v["obsolete"] += 1
            row["cells"].append(cell)
        rows.append(row)
    for i, v in enumerate(variants):
        v["per_board"] = (v["total"] / v["boards"]).quantize(Decimal("0.0001"), ROUND_HALF_UP) if v["boards"] else ZERO
        v["eta"] = bom_eta.variant([r["cells"][i].get("eta") for r in rows])
    summary = {"currency": currency, "counts": counts,
               "variants": [{**v, "total": str(v["total"]), "per_board": str(v["per_board"])} for v in variants],
               "at": timezone.now().isoformat()}
    if save:
        type(estimate).objects.filter(pk=estimate.pk).update(summary=summary, currency=currency[:3])
        estimate.summary = summary
    return {"rows": rows, "variants": variants, "counts": counts, "currency": currency, "boards": boards}


def bought_before(lines, limit=3) -> dict:
    """{pk позиції: [{po, po_id, date, qty, unit, currency, supplier}]} — найновіші закупівлі цієї деталі / товару
    (без чернеток — їх ще не замовляли — і скасованих)."""
    from inventory.models import PurchaseOrderLine
    keys, products = set(), set()
    for ln in lines:
        for v in (ln.mouser_pn, ln.mpn, (ln.part or {}).get("mpn")):
            if v:
                keys.add(v)
        if ln.product_id:
            products.add(ln.product_id)
    if not keys and not products:
        return {}
    from django.db.models import Q
    q = Q(product_id__in=products) if products else Q()
    for k in keys:
        q |= Q(external_sku__iexact=k)
    pol = (PurchaseOrderLine.objects.filter(q).exclude(purchase_order__status__in=("cancelled", "draft"))
           .select_related("purchase_order__supplier").order_by("-purchase_order__order_date", "-pk")[:400])
    out = {}
    for ln in lines:
        mine = []
        lk = {norm(x) for x in (ln.mouser_pn, ln.mpn, (ln.part or {}).get("mpn")) if x}
        for pl in pol:
            if (ln.product_id and pl.product_id == ln.product_id) or (pl.external_sku and norm(pl.external_sku) in lk):
                po = pl.purchase_order
                mine.append({"po": str(po), "po_id": po.pk, "date": po.order_date, "qty": pl.qty_ordered,
                             "unit": pl.unit_price, "currency": pl.currency or po.currency,
                             "supplier": po.supplier.name if po.supplier_id else "", "status": po.status})
                if len(mine) >= limit:
                    break
        if mine:
            out[ln.pk] = mine
    return out
