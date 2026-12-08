"""
jlcpcb/services/assembly_files.py — файли монтажу (PCBA) для JLCPCB: BOM і координати (CPL / pick-and-place),
без мережі.

  read_bom(data, name)        — BOM (xlsx / csv / txt / вставка) → (заголовки, рядки, колонки {i: поле});
                                поля: lcsc (C-номер JLC / LCSC), mpn, manufacturer, value (Comment / номінал),
                                footprint (корпус), refs (позначення), qty, description, dnp; формати JLC / EasyEDA,
                                Altium, KiCad, «BOM для Mouser» (колонки — як у suppliers.services.bom, плюс JLC);
  bom_lines(headers, rows, m) — рядки → позиції монтажу [{refs, value, footprint, lcsc, mpn, manufacturer, qty_per,
                                description, skip, note}] (однаковий C-номер / MPN / номінал + корпус — одна позиція);
  read_cpl(data, name)        — координати → [{ref, x, y, side top|bottom, rot}] (мм): CSV / xlsx з заголовком
                                (JLC «Designator, Mid X, Mid Y, Layer, Rotation», Altium з преамбулою й «Center-X(mm)»,
                                EasyEDA), KiCad .pos (пробілами, «# Ref Val Package PosX PosY Rot Side»), значення
                                «12.5mm» / «500mil» → мм;
  check(lines, placements)    — звірка BOM ↔ CPL: позначення без координат, координати без позиції BOM, повтори,
                                DNP з координатами, які сторони треба монтувати → {sides, top, bottom, problems,
                                warnings, refs_bom, refs_cpl};
  bom_file / cpl_file         — файли у форматі, який приймає JLCPCB (CSV «Comment, Designator, Footprint,
                                JLCPCB Part #» і «Designator, Mid X, Mid Y, Layer, Rotation»), щоб завантажити їх
                                у JLCPCB однаковими, хоч звідки прийшли.
"""
from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, InvalidOperation

from suppliers.services import bom as bom_reader
from suppliers.services.mouser import norm

MAX_LINES = bom_reader.MAX_LINES
MAX_PLACEMENTS = 5000
LCSC_RE = re.compile(r"^C\d{1,9}$", re.I)
FIELDS = ("lcsc", "mpn", "manufacturer", "value", "footprint", "refs", "qty", "description", "dnp")
FIELD_LABELS = {"lcsc": "C-номер JLC / LCSC", "mpn": "MPN (артикул виробника)", "manufacturer": "Виробник",
                "value": "Comment / номінал", "footprint": "Корпус (Footprint)", "refs": "Позначення",
                "qty": "Кількість на плату", "description": "Опис", "dnp": "DNP / не ставити"}


class AssemblyFileError(Exception):
    pass


# ── BOM ───────────────────────────────────────────────────────────────────────

def _h(text) -> str:
    return " " + re.sub(r"[^0-9a-zа-яіїєґäöüß#]+", " ", str(text or "").lower()).strip() + " "


def _field_of(header) -> str:
    h = _h(header)
    if not h.strip():
        return ""
    if any(w in h for w in (" lcsc", " jlc", " jlcpcb", " c number", " supplier part ")):
        return "lcsc"                               # «LCSC Part #», «JLCPCB Part #», «JLC Part»
    if any(w in h for w in (" footprint", " package", " gehäuse", " gehause", " корпус", " case ")):
        return "footprint"
    if h.strip() in ("comment", "kommentar", "val", "value", "wert", "номінал"):
        return "value"                              # JLC / EasyEDA: «Comment» — номінал або назва деталі
    f = bom_reader._field_of(header)
    return "" if f in ("mouser", "sku") else f


def guess(headers) -> dict:
    out, used = {}, set()
    for i, h in enumerate(headers):
        f = _field_of(h)
        if f and f not in used:
            out[i] = f
            used.add(f)
        else:
            out[i] = ""
    return out


def read_bom(data, name: str = "") -> tuple:
    """→ (headers, rows, mapping). Рядок заголовків — перший, у якому впізнано ≥ 2 колонки."""
    try:
        headers, body = bom_reader.read_table(data, name)
    except bom_reader.BomError as e:
        raise AssemblyFileError(str(e)) from e
    # read_table шукає заголовок за колонками Mouser — шукаємо ще раз за нашими (Comment / Footprint / LCSC)
    rows = [headers] + body
    head_at = 0
    for i, r in enumerate(rows[:20]):
        if len([f for f in guess(r).values() if f]) >= 2:
            head_at = i
            break
    headers, body = rows[head_at], rows[head_at + 1:]
    return headers, body, guess(headers)


def _lcsc(text) -> str:
    s = re.sub(r"\s+", "", str(text or "")).upper()
    return s if LCSC_RE.match(s) else ""


def bom_lines(headers, rows, mapping: dict) -> list:
    col = {f: int(i) for i, f in mapping.items() if f}

    def get(row, f):
        i = col.get(f)
        return str(row[i]).strip() if i is not None and i < len(row) and row[i] is not None else ""

    merged, order = {}, []
    for row in rows:
        lcsc, mpn, value = _lcsc(get(row, "lcsc")), get(row, "mpn"), get(row, "value")
        footprint, refs, desc = get(row, "footprint"), get(row, "refs"), get(row, "description")
        if not (lcsc or mpn or value or refs or desc):
            continue
        if value.lower() in ("comment", "value") and refs.lower() in ("designator", "reference"):
            continue                                   # другий рядок заголовків
        if not refs and bom_reader._TOTAL_RE.match(value or desc or mpn):
            continue
        qty = bom_reader._qty_value(get(row, "qty")) if "qty" in col else None
        n_refs = bom_reader._refs_count(refs)
        if qty is None:
            qty = Decimal(n_refs or 1)
        dnp_text = get(row, "dnp").lower()
        skip = dnp_text in bom_reader._DNP_YES or bool(re.search(r"\b(dnp|dni|nc|not fitted|nicht bestückt)\b",
                                                                   f"{value} {desc}".lower()))
        if lcsc:
            key = lcsc
        elif norm(mpn):
            key = "m:" + norm(mpn)
        elif value or footprint:
            key = "v:" + norm(value) + "|" + norm(footprint)
        else:
            key = "r:" + refs.lower()
        if key in merged:
            m = merged[key]
            m["qty_per"] += qty
            if refs:
                m["refs"] = f"{m['refs']}, {refs}".strip(", ")
            continue
        merged[key] = {"refs": refs, "value": value[:200], "footprint": footprint[:120], "lcsc": lcsc,
                       "mpn": mpn[:120], "manufacturer": get(row, "manufacturer")[:120], "qty_per": qty,
                       "description": desc[:300], "skip": skip or qty == 0,
                       "note": "DNP — не ставиться" if skip else ""}
        order.append(key)
    lines = [merged[k] for k in order]
    if len(lines) > MAX_LINES:
        raise AssemblyFileError(f"У BOM {len(lines)} позицій — більше за {MAX_LINES}. Поділіть файл.")
    if not lines:
        raise AssemblyFileError("У BOM не знайдено жодної позиції — перевірте, яка колонка що означає.")
    return lines


def split_refs(refs: str) -> list:
    """«R1, R2-R4 C5» → ['R1', 'R2', 'R3', 'R4', 'C5']."""
    out = []
    for part in re.split(r"[,;\s]+", refs or ""):
        if not part:
            continue
        m = re.match(r"^([A-Za-z_]+)(\d+)-(?:[A-Za-z_]+)?(\d+)$", part)
        if m and 0 <= int(m.group(3)) - int(m.group(2)) <= 500:
            out.extend(f"{m.group(1)}{i}" for i in range(int(m.group(2)), int(m.group(3)) + 1))
        else:
            out.append(part)
    return out


# ── CPL / pick-and-place ──────────────────────────────────────────────────────

_CPL_FIELDS = (
    ("ref", (" designator ", " ref ", " reference ", " refdes ", " part ", " bauteil ")),
    ("x", (" mid x ", " center x ", " centre x ", " posx ", " pos x ", " x ", " x mm ", " center x mm ",
           " ref x ")),
    ("y", (" mid y ", " center y ", " centre y ", " posy ", " pos y ", " y ", " y mm ", " center y mm ",
           " ref y ")),
    ("side", (" layer ", " side ", " tb ", " seite ", " сторона ")),
    ("rot", (" rotation ", " rot ", " angle ", " drehung ", " поворот ")),
)


def _cpl_field(header) -> str:
    h = _h(header).replace(" mm ", " ").replace(" mil ", " ")
    h = " " + " ".join(h.split()) + " "
    for f, words in _CPL_FIELDS:
        if any(h == w or h.startswith(w) for w in words):
            return f
    return ""


def _cpl_map(headers) -> dict:
    out = {}
    for i, h in enumerate(headers):
        f = _cpl_field(h)
        if f and f not in out:
            out[f] = i
    return out


def _mm(text, unit_hint="mm"):
    s = str(text or "").strip().lower().replace(",", ".")
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(mm|mil|in|inch)?$", s)
    if not m:
        return None
    try:
        v = Decimal(m.group(1))
    except InvalidOperation:
        return None
    unit = m.group(2) or unit_hint
    if unit == "mil":
        v = v * Decimal("0.0254")
    elif unit in ("in", "inch"):
        v = v * Decimal("25.4")
    return v.quantize(Decimal("0.001"))


def _side(text):
    s = str(text or "").strip().lower()
    if s in ("t", "top", "toplayer", "top layer", "f.cu", "front", "f", "oben", "верх"):
        return "top"
    if s in ("b", "bottom", "bottomlayer", "bottom layer", "b.cu", "back", "unten", "низ"):
        return "bottom"
    if "top" in s:
        return "top"
    if "bot" in s or "back" in s:
        return "bottom"
    return ""


def _rot(text):
    s = str(text or "").strip().replace(",", ".")
    try:
        v = Decimal(re.match(r"^-?\d+(?:\.\d+)?", s).group(0))
    except (AttributeError, InvalidOperation):
        return None
    v = v % 360
    if v < 0:
        v += 360                                        # Decimal: −90 % 360 = −90
    return v.quantize(Decimal("0.01")).normalize()


def _kicad_rows(text: str):
    """KiCad .pos (ASCII): «# Ref Val Package PosX PosY Rot Side», дані пробілами."""
    lines = text.replace("\r\n", "\n").split("\n")
    head = None
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#"):
            cols = s.lstrip("#").split()
            if len(cols) >= 5 and any(c.lower() in ("posx", "pos_x") for c in cols):
                head = cols
            continue
        if head:
            parts = s.split()
            if len(parts) == len(head):
                out.append(parts)
            elif len(parts) > len(head) >= 5:
                # Val / Package з пробілами: позначення — перше, PosX PosY Rot Side — останні чотири
                out.append([parts[0]] + [""] * (len(head) - 5) + parts[-4:])
    return head, out


def read_cpl(data, name: str = "") -> list:
    name = (name or "").lower()
    if isinstance(data, bytes) and not (name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK"):
        text = bom_reader._decode(data)
    elif isinstance(data, str):
        text = data
    else:
        text = None
    rows = None
    if text is not None:
        if name.endswith(".pos") or re.search(r"^#\s*Ref\s+Val\s+Package", text, re.M):
            head, body = _kicad_rows(text)
            if head:
                rows = [head] + body
        if rows is None:
            rows = bom_reader._read_text(text)
    else:
        rows = bom_reader._read_xlsx(data)
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    head_at, cmap = None, {}
    for i, r in enumerate(rows[:40]):                   # Altium: перед заголовком — рядки опису
        m = _cpl_map(r)
        if {"ref", "x", "y"} <= set(m):
            head_at, cmap = i, m
            break
    if head_at is None:
        raise AssemblyFileError("Не знайдено колонок координат: потрібні Designator, Mid X, Mid Y (Layer, Rotation).")
    header_text = " ".join(str(c).lower() for c in rows[head_at])
    unit_hint = "mil" if "(mil)" in header_text or " mil" in header_text else "mm"
    out, seen = [], set()
    for r in rows[head_at + 1:]:
        def get(f):
            i = cmap.get(f)
            return r[i] if i is not None and i < len(r) else ""
        ref = str(get("ref")).strip().strip('"')
        x, y = _mm(get("x"), unit_hint), _mm(get("y"), unit_hint)
        if not ref or x is None or y is None:
            continue
        out.append({"ref": ref, "x": x, "y": y, "side": _side(get("side")) or "top", "rot": _rot(get("rot")),
                    "dup": ref.upper() in seen})
        seen.add(ref.upper())
        if len(out) > MAX_PLACEMENTS:
            raise AssemblyFileError(f"Понад {MAX_PLACEMENTS} координат — це точно файл однієї плати?")
    if not out:
        raise AssemblyFileError("У файлі координат немає жодного рядка з позначенням і X / Y.")
    return out


# ── Звірка ────────────────────────────────────────────────────────────────────

def _short(items, n=12) -> str:
    items = list(items)
    return ", ".join(items[:n]) + (f" … ще {len(items) - n}" if len(items) > n else "")


def check(lines, placements) -> dict:
    bom_refs, dnp_refs = {}, set()
    problems, warnings = [], []
    for i, ln in enumerate(lines):
        for r in split_refs(ln.get("refs", "")):
            key = r.upper()
            if ln.get("skip"):
                dnp_refs.add(key)
                continue
            if key in bom_refs and bom_refs[key] != i:
                warnings.append(f"Позначення {r} — у двох позиціях BOM.")
            bom_refs[key] = i
        n = len(split_refs(ln.get("refs", "")))
        if n and not ln.get("skip") and Decimal(n) != Decimal(ln.get("qty_per") or 0):
            warnings.append(f"«{ln.get('value') or ln.get('mpn')}»: позначень {n}, а кількість "
                            f"{Decimal(ln.get('qty_per') or 0).normalize():f}.")
    cpl = {}
    for p in placements:
        key = p["ref"].upper()
        if key in cpl:
            warnings.append(f"Позначення {p['ref']} у координатах двічі.")
        cpl[key] = p
    no_place = [r for r in bom_refs if r not in cpl]
    no_bom = [r for r in cpl if r not in bom_refs and r not in dnp_refs]
    dnp_placed = [r for r in dnp_refs if r in cpl]
    if no_place:
        problems.append(f"Без координат ({len(no_place)}): {_short(sorted(no_place))} — JLCPCB їх не поставить.")
    if no_bom:
        warnings.append(f"Координати без позиції в BOM ({len(no_bom)}): {_short(sorted(no_bom))} — не ставитимуться "
                        "(фідуціали, отвори, тест-точки — це нормально).")
    if dnp_placed:
        warnings.append(f"DNP, але з координатами: {_short(sorted(dnp_placed))} — не ставитимуться.")
    top = sum(1 for r in bom_refs if cpl.get(r, {}).get("side") == "top")
    bottom = sum(1 for r in bom_refs if cpl.get(r, {}).get("side") == "bottom")
    sides = "both" if top and bottom else ("bottom" if bottom else "top")
    return {"sides": sides, "top": top, "bottom": bottom, "problems": problems, "warnings": warnings[:20],
            "refs_bom": len(bom_refs), "refs_cpl": len(cpl), "dnp": len(dnp_refs)}


# ── Файли для JLCPCB ──────────────────────────────────────────────────────────

def _csv(rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode("utf-8")


def bom_file(lines, parts=None) -> bytes:
    """CSV BOM для JLCPCB; parts {індекс позиції: C-номер} — вибрані деталі (заміна) замість C-номера з файлу."""
    rows = [("Comment", "Designator", "Footprint", "JLCPCB Part #")]
    for i, ln in enumerate(lines):
        if ln.get("skip"):
            continue
        c = (parts or {}).get(i) or ln.get("lcsc") or ""
        rows.append((ln.get("value") or ln.get("mpn") or ln.get("description") or "", ln.get("refs", ""),
                     ln.get("footprint", ""), c))
    return _csv(rows)


def _num(d) -> str:
    s = f"{Decimal(d):f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def cpl_file(placements) -> bytes:
    rows = [("Designator", "Mid X", "Mid Y", "Layer", "Rotation")]
    for p in placements:
        rows.append((p["ref"], _num(p["x"]) + "mm", _num(p["y"]) + "mm", "Top" if p["side"] == "top" else "Bottom",
                     _num(p["rot"] if p["rot"] is not None else 0)))
    return _csv(rows)
