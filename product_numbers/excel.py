"""Імпорт таблиці Online_Product_Catalogue.xlsx і вивантаження реєстру назад у Excel.

Таблиця: угорі довідники (рядок «Customer | Cust. No. | Product type | Frequency / Application | Created by | Product
status» і рядки під ним до «---»), нижче — рядок заголовків «Product No. | Product type | … | Additional Notes» і
номери. Значення формул беруться з того, що Excel зберіг у файлі; номер без значення — з кодів або назв довідників.

Імпорт за замовчуванням лише ДОДАЄ: довідники — нові коди, номери — яких ще немає в Minerva (той самий номер і опис).
«Оновити наявні» — перезаписує поля таблиці (проєкт, хто взяв і варіанти з Minerva лишаються).
"""
from __future__ import annotations

import datetime
import io
import re

from django.db import transaction
from django.utils import timezone

from .models import Application, Creator, NumberCustomer, NumberSettings, ProductNumber, ProductType
from . import defaults, services

HEAD_NUMBER = "product no."
HEAD_DICT = "customer"
END_MARK = "---"
COLUMNS = {   # заголовок рядка номерів → поле; запасні колонки — як у таблиці
    "customer": ("customer", 0), "cust. no.": ("cust_no", 1), "product no.": ("number", 2),
    "product type": ("type_code", 3), "frequency / application": ("app_code", 5), "created by": ("creator_code", 7),
    "ver.": ("ver", 9), "last modified": ("modified", 10), "product status": ("status", 11),
    "version description": ("description", 12), "hfss file name": ("hfss", 13), "altium file name": ("altium", 14),
    "gerber file names": ("gerber", 15), "additional notes": ("notes", 16),
}
DATE_FORMATS = ("%d.%m.%Y", "%d.%m.%y", "%d%m%Y", "%Y-%m-%d", "%d/%m/%Y")


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return " ".join(str(v).split())


def _code(v, width=2) -> str:
    v = _s(v)
    return v.zfill(width) if v.isdigit() else v


def _date(v):
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    v = _s(v)
    for fmt in DATE_FORMATS:
        try:
            return datetime.datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def _find_row(ws, text, limit=200):
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, limit)):
        for c in row:
            if _s(c.value).lower() == text:
                return c.row
    return None


def read(fileobj) -> dict:
    """Розібрати файл без запису в базу: {dictionaries: {types, apps, creators, customers}, rows: [...], errors}."""
    import openpyxl
    wb = openpyxl.load_workbook(fileobj, data_only=True, read_only=False)
    ws = wb.worksheets[0]
    head = _find_row(ws, HEAD_NUMBER)
    if head is None:
        raise ValueError("У першому аркуші немає рядка заголовків з «Product No.» — це не та таблиця.")
    dict_head = _find_row(ws, HEAD_DICT, limit=head)
    types, apps, creators, customers = {}, {}, {}, {}
    if dict_head:
        for r in range(dict_head + 1, head):
            v = [ws.cell(r, c).value for c in range(1, 15)]
            if all(_s(x) in ("", END_MARK) for x in v):
                continue
            name, no = _s(v[0]), _code(v[1], 0)
            if name and name != END_MARK:
                customers[name] = no
            if _s(v[3]) and _s(v[4]) and _s(v[3]) != END_MARK:
                types[_s(v[3]).upper()] = _s(v[4])
            if _s(v[5]) and _s(v[6]) and _s(v[6]) != END_MARK:
                apps[_code(v[5])] = _s(v[6])
            if _s(v[7]) and _s(v[8]) and _s(v[8]) != END_MARK:
                creators[_code(v[7])] = _s(v[8])
    cols = {}
    for c in range(1, ws.max_column + 1):
        h = _s(ws.cell(head, c).value).lower()
        if h in COLUMNS:
            cols[COLUMNS[h][0]] = c - 1
    for key, fallback in COLUMNS.values():
        cols.setdefault(key, fallback)
    last = max(cols.values())
    # варіанти: колонки праворуч без заголовка (R, T, V у таблиці) і «Variants» (вивантаження Minerva)
    extra_cols = [c - 1 for c in range(last + 2, ws.max_column + 1)
                  if _s(ws.cell(head, c).value).lower() in ("", "variants")]
    names = {v.lower(): k for k, v in types.items()}, {v.lower(): k for k, v in apps.items()}, \
        {v.lower(): k for k, v in creators.items()}
    rows, errors = [], []
    for r in range(head + 1, ws.max_row + 1):
        v = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
        get = (lambda key: v[cols[key]] if cols[key] < len(v) else None)
        number = _s(get("number"))
        if not number or number == END_MARK:
            # формула без збереженого значення: номер з кодів / назв (тип — колонка за кодом, назва — наступна)
            t = _s(get("type_code")) or names[0].get(_s(v[cols["type_code"] + 1]).lower(), "")
            a = _code(get("app_code")) or names[1].get(_s(v[cols["app_code"] + 1]).lower(), "")
            c = _code(get("creator_code")) or names[2].get(_s(v[cols["creator_code"] + 1]).lower(), "")
            ver = _code(get("ver"))
            number = f"{t}{a}{c}{ver}" if t and a and c and ver and ver != END_MARK else ""
            if not number:
                continue
        p = services.parse(number)
        if p is None:
            errors.append({"row": r, "number": number, "reason": "не схоже на номер (2 літери + 6 цифр)"})
            continue
        customer = _s(get("customer"))
        extra = [_s(v[i]) for i in extra_cols if i < len(v) and _s(v[i])]
        rows.append({
            "row": r, "number": p.number, "base": p.base, "suffix": p.suffix,
            "customer": "" if customer == END_MARK else customer,
            "cust_no": _code(get("cust_no"), 0),
            "status": services.normalize_status(get("status")) or ProductNumber.DEVELOPMENT,
            "status_text": _s(get("status")),
            "modified": _date(get("modified")), "description": _s(get("description")),
            "hfss": _s(get("hfss")), "altium": _s(get("altium")), "gerber": _s(get("gerber")),
            "notes": _s(get("notes")), "variants": "\n".join(extra),
        })
    return {"dictionaries": {"types": types, "apps": apps, "creators": creators, "customers": customers},
            "rows": rows, "errors": errors}


def _match_crm(name):
    try:
        from crm.models import Customer
    except Exception:  # noqa: BLE001
        return None
    qs = Customer.objects.filter(company__iexact=name)
    return qs.first() if qs.count() == 1 else None


def _match_user(name):
    from django.contrib.auth import get_user_model
    parts = name.split()
    if len(parts) < 2:
        return None
    qs = get_user_model().objects.filter(first_name__iexact=parts[0], last_name__iexact=" ".join(parts[1:]),
                                         is_active=True)
    return qs.first() if qs.count() == 1 else None


def _key(number, description) -> tuple:
    return number.upper(), " ".join(str(description or "").lower().split())


def apply(parsed: dict, *, update=False, dry_run=False, user=None) -> dict:
    """Записати розібране: → підсумок {types, apps, creators, customers, created, updated, unchanged, errors,
    duplicates}. dry_run — порахувати й відкотити."""
    out = {"types": 0, "apps": 0, "creators": 0, "customers": 0, "created": 0, "updated": 0, "unchanged": 0,
           "errors": list(parsed.get("errors", [])), "duplicates": [], "rows": len(parsed.get("rows", [])),
           "dry_run": dry_run}
    d = parsed["dictionaries"]
    with transaction.atomic():
        NumberSettings.objects.select_for_update().get_or_create(pk=1)
        if not ProductType.objects.exists() and not Application.objects.exists():
            defaults.ensure()
        for code, name in d["types"].items():
            if re.fullmatch(r"[A-Z]{2}", code) and not ProductType.objects.filter(code=code).exists():
                ProductType.objects.create(code=code, name=name[:120], order=ProductType.objects.count())
                out["types"] += 1
        for code, name in d["apps"].items():
            if re.fullmatch(r"\d{2}", code) and not Application.objects.filter(code=code).exists():
                lo, hi = defaults.band_from_name(name)
                Application.objects.create(code=code, name=name[:160], band_from_mhz=lo, band_to_mhz=hi,
                                           order=Application.objects.count())
                out["apps"] += 1
        for code, name in d["creators"].items():
            if re.fullmatch(r"\d{2}", code) and not Creator.objects.filter(code=code).exists():
                user_ = _match_user(name)
                if user_ is not None and Creator.objects.filter(user=user_).exists():
                    user_ = None
                Creator.objects.create(code=code, name=name[:120], user=user_)
                out["creators"] += 1
        for name, no in d["customers"].items():
            obj = NumberCustomer.objects.filter(name__iexact=name).first()
            if obj is None:
                NumberCustomer.objects.create(name=name[:160], code=no[:10], crm_customer=_match_crm(name))
                out["customers"] += 1
            elif no and not obj.code:
                obj.code = no[:10]
                obj.save(update_fields=["code"])
        types = {t.code: t for t in ProductType.objects.all()}
        apps = {a.code: a for a in Application.objects.all()}
        creators = {c.code: c for c in Creator.objects.all()}
        existing = {}
        for o in ProductNumber.objects.all():
            existing.setdefault(_key(o.number, o.description), []).append(o)
        by_number = {}
        for o in ProductNumber.objects.all():
            by_number.setdefault(o.number.upper(), []).append(o)
        in_file = {}
        for r in parsed["rows"]:
            in_file.setdefault(r["number"].upper(), set()).add(_key(r["number"], r["description"])[1])
        out["duplicates"] = sorted(n for n, descs in in_file.items() if len(descs) > 1)
        for r in parsed["rows"]:
            cust = None
            if r["customer"]:
                cust = NumberCustomer.objects.filter(name__iexact=r["customer"]).first()
                if cust is None:
                    cust = NumberCustomer.objects.create(name=r["customer"][:160], code=r["cust_no"][:10],
                                                         crm_customer=_match_crm(r["customer"]))
                    out["customers"] += 1
            fields = {
                "base": r["base"], "suffix": r["suffix"], "type": types.get(r["base"][:2]),
                "application": apps.get(r["base"][2:4]), "creator": creators.get(r["base"][4:6]),
                "serial": int(r["base"][6:8]), "description": r["description"], "customer": cust,
                "status": r["status"], "modified_on": r["modified"], "hfss_file": r["hfss"][:255],
                "altium_file": r["altium"][:255], "gerber_files": r["gerber"], "notes": r["notes"],
            }
            match = existing.get(_key(r["number"], r["description"]))
            obj = match[0] if match else None
            if obj is None and len(in_file.get(r["number"].upper(), ())) == 1:
                same = by_number.get(r["number"].upper(), [])
                obj = same[0] if len(same) == 1 else None
            if obj is None:
                o = ProductNumber.objects.create(number=r["number"], source=ProductNumber.IMPORT, excel_row=r["row"],
                                                 variants=r["variants"], created_by=None, **fields)
                existing.setdefault(_key(o.number, o.description), []).append(o)
                by_number.setdefault(o.number.upper(), []).append(o)
                out["created"] += 1
                continue
            if not update:
                out["unchanged"] += 1
                continue
            changed = [k for k, v in fields.items() if getattr(obj, k) != v]
            if r["variants"] and r["variants"] not in obj.variants:
                obj.variants = (obj.variants + "\n" + r["variants"]).strip()
                changed.append("variants")
            if not changed:
                out["unchanged"] += 1
                continue
            for k, v in fields.items():
                setattr(obj, k, v)
            obj.excel_row = r["row"]
            obj.save()
            out["updated"] += 1
        if dry_run:
            transaction.set_rollback(True)
        else:
            s = NumberSettings.load()
            s.last_import_at = timezone.now()
            s.last_import = {k: v for k, v in out.items() if k != "errors"} | {"errors": len(out["errors"]),
                                                                                 "by": getattr(user, "username", "")}
            s.save(update_fields=["last_import_at", "last_import"])
    return out


def import_file(fileobj, **kw) -> dict:
    return apply(read(fileobj), **kw)


# ── Вивантаження ──────────────────────────────────────────────────────────────

EXPORT_HEAD = ["Customer", "Cust. No.", "Product No.", "Product type", "", "Frequency / Application", "",
               "Created by", "", "Ver.", "Last modified", "Product status", "Version description", "HFSS file name",
               "Altium file name", "Gerber file names", "Additional Notes", "Variants", "Project", "Taken in Minerva by"]


def export(qs) -> bytes:
    """Реєстр у .xlsx у порядку колонок таблиці (+ варіанти, проєкт, хто взяв) і аркуш «Codes» з довідниками."""
    import openpyxl
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Product numbers"
    ws.append(EXPORT_HEAD)
    for c in ws[1]:
        c.font = Font(bold=True)
    for o in qs.select_related("type", "application", "creator", "customer", "project", "created_by"):
        ws.append([
            o.customer.name if o.customer_id else "", o.customer.code if o.customer_id else "", o.number,
            o.base[:2], o.type.name if o.type_id else "", o.base[2:4], o.application.name if o.application_id else "",
            o.base[4:6], o.creator.name if o.creator_id else "", o.base[6:8] + o.suffix,
            o.modified_on.strftime("%d.%m.%Y") if o.modified_on else "", services.EXCEL_STATUS.get(o.status, ""),
            o.description, o.hfss_file, o.altium_file, o.gerber_files, o.notes, o.variants,
            f"{o.project.code} {o.project.name}" if o.project_id else "",
            o.created_by.get_username() if o.created_by_id else "",
        ])
    ws.freeze_panes = "A2"
    for col, width in zip("ABCDEFGHIJKLMNOPQRST", (16, 8, 14, 6, 20, 6, 30, 6, 18, 6, 12, 18, 60, 30, 20, 30,
                                                   24, 24, 24, 14)):
        ws.column_dimensions[col].width = width
    codes = wb.create_sheet("Codes")
    codes.append(["Product type", "", "Frequency / Application", "", "Created by", "", "Customer", "Cust. No.",
                  "Product status"])
    lists = [[(t.code, t.name) for t in ProductType.objects.all()], [(a.code, a.name) for a in Application.objects.all()],
             [(c.code, c.name) for c in Creator.objects.all()], [(c.name, c.code) for c in NumberCustomer.objects.all()],
             [(v, "") for v in services.EXCEL_STATUS.values()]]
    for i in range(max(len(x) for x in lists)):
        row = []
        for j, lst in enumerate(lists):
            pair = lst[i] if i < len(lst) else ("", "")
            row += [pair[0]] if j == 4 else list(pair)
        codes.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
