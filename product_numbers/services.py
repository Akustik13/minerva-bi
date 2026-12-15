"""Логіка номерів продукції — лише тут: розбір номера, наступний вільний, видача (під блокуванням), пошук і довідка.

Номер: тип (2 літери) + частота / застосування (2 цифри) + хто створив (2 цифри) + порядковий (2 цифри), за ним —
необов'язковий варіант («-01C», «-04H», «-01A_Rev001…»). Порядковий — найбільший у групі (перші 6 знаків) + 1:
пропуски не заповнюються (номер міг уже піти в Gerber чи на склад, навіть якщо рядка в реєстрі немає).

Видача — `take` у транзакції під `select_for_update` рядка `NumberSettings`: двоє людей одночасно отримують різні номери
(у таблиці Excel так з'являлись дублі: TB110401 тричі, TB140401 — дві різні плати).
"""
from __future__ import annotations

import datetime
import re
from collections import namedtuple

from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from .models import Application, Creator, NumberCustomer, NumberSettings, ProductNumber, ProductType

SERIAL_MAX = 99
REPEAT_MINUTES = 30            # «Взяти» з тим самим описом за цей час — спершу питаємо
LOOKUP_LIMIT = 30
PRODUCTS_LIMIT = 30
NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2})(\d{2})(\d{2})(\d{2})((?:[-_][A-Za-z0-9][A-Za-z0-9._\-]*)?)")
PREFIX_RE = re.compile(r"^([A-Za-z]{2})(\d{2}){0,3}$")
EXCEL_STATUS = {
    ProductNumber.DISCUSSION: "Under discussion", ProductNumber.STOPPED: "Stopped / Canceled",
    ProductNumber.DEVELOPMENT: "Under development", ProductNumber.PROTO_ORDERED: "Prototypes ordered",
    ProductNumber.PROTO_READY: "Prototypes available", ProductNumber.PATENT_PENDING: "Patent pending",
    ProductNumber.PATENT_GRANTED: "Patent granted", ProductNumber.RELEASED: "Product released",
    ProductNumber.AVAILABLE: "Product available", ProductNumber.OBSOLETE: "Obsolete",
}
STATUS_BY_TEXT = {v.lower(): k for k, v in EXCEL_STATUS.items()}
STATUS_BY_TEXT.update({"und. dis.": ProductNumber.DISCUSSION, "stopped": ProductNumber.STOPPED,
                       "canceled": ProductNumber.STOPPED, "cancelled": ProductNumber.STOPPED,
                       "und. dev.": ProductNumber.DEVELOPMENT, "prot. ord.": ProductNumber.PROTO_ORDERED,
                       "prot. ava.": ProductNumber.PROTO_READY, "pat. pend": ProductNumber.PATENT_PENDING,
                       "pat. gran.": ProductNumber.PATENT_GRANTED, "prod. rel.": ProductNumber.RELEASED,
                       "prod. av.": ProductNumber.AVAILABLE})
STATUS_TONE = {ProductNumber.DISCUSSION: "muted", ProductNumber.STOPPED: "bad", ProductNumber.DEVELOPMENT: "warn",
               ProductNumber.PROTO_ORDERED: "warn", ProductNumber.PROTO_READY: "info",
               ProductNumber.PATENT_PENDING: "info", ProductNumber.PATENT_GRANTED: "info",
               ProductNumber.RELEASED: "ok", ProductNumber.AVAILABLE: "ok", ProductNumber.OBSOLETE: "muted"}

Parsed = namedtuple("Parsed", "base suffix type app creator serial number")


class NumberError(Exception):
    """Номер не видано / не змінено — текст для людини."""


# ── Розбір ────────────────────────────────────────────────────────────────────

def parse(text) -> Parsed | None:
    """Перший номер у тексті: «AN220213-01C-175-MHF1» → base AN220213, suffix -01C-175-MHF1."""
    m = NUMBER_RE.search(str(text or "").strip())
    if not m:
        return None
    t, a, c, s, suffix = m.groups()
    base = f"{t.upper()}{a}{c}{s}"
    suffix = suffix or ""
    return Parsed(base, suffix.upper() if suffix else "", t.upper(), a, c, int(s), base + (suffix.upper() if suffix else ""))


def prefix_of(text) -> str:
    """Частина номера без порядкового: «an», «AN08», «AN0802» → верхній регістр; інакше ''."""
    text = str(text or "").strip().replace(" ", "")
    return text.upper() if PREFIX_RE.match(text) and len(text) < 8 else ""


def normalize_status(value) -> str:
    """Код стану з коду або тексту таблиці («Prototypes available», «Prot. ava.»); невідоме → ''."""
    value = str(value or "").strip()
    if value in dict(ProductNumber.STATUSES):
        return value
    low = value.lower().strip()
    if low in STATUS_BY_TEXT:
        return STATUS_BY_TEXT[low]
    for label, code in ((v.lower(), k) for k, v in ProductNumber.STATUSES):
        if low == label:
            return code
    return ""


# ── Довідники ─────────────────────────────────────────────────────────────────

def resolve_type(value) -> ProductType | None:
    """Код (AN), pk або назва (Antenna (passive))."""
    if isinstance(value, ProductType):
        return value
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return ProductType.objects.filter(pk=int(value)).first()
    return (ProductType.objects.filter(code__iexact=value).first()
            or ProductType.objects.filter(name__iexact=value).first())


def resolve_application(value) -> Application | None:
    """Код (24 або «4» → 04) або назва."""
    if isinstance(value, Application):
        return value
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return Application.objects.filter(code=value.zfill(2)).first()
    return Application.objects.filter(name__iexact=value).first()


def resolve_creator(value) -> Creator | None:
    """Код (04), ім'я або користувач Minerva."""
    if isinstance(value, Creator):
        return value
    if value is not None and hasattr(value, "is_authenticated"):
        return creator_for(value)
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return Creator.objects.filter(code=value.zfill(2)).first()
    return Creator.objects.filter(name__iexact=value).first()


def resolve_customer(value) -> NumberCustomer | None:
    """Назва, Cust. No. або pk; клієнт CRM → прив'язаний до нього."""
    if isinstance(value, NumberCustomer):
        return value
    if value is not None and value.__class__.__name__ == "Customer":
        return NumberCustomer.objects.filter(crm_customer=value).first()
    value = str(value or "").strip()
    if not value:
        return None
    if value.startswith("#") and value[1:].isdigit():
        return NumberCustomer.objects.filter(pk=int(value[1:])).first()
    return (NumberCustomer.objects.filter(name__iexact=value).first()
            or NumberCustomer.objects.filter(code=value).first()
            or NumberCustomer.objects.filter(name__icontains=value).first())


def creator_for(user) -> Creator | None:
    """Розробник, прив'язаний до людини; немає — за ім'ям і прізвищем (як у таблиці: «Ім'я Прізвище»)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    c = Creator.objects.filter(user=user).first()
    if c:
        return c
    full = f"{user.first_name} {user.last_name}".strip()
    if full:
        c = Creator.objects.filter(user__isnull=True, name__iexact=full).first()
        if c:
            return c
    return None


def next_creator_code() -> str:
    used = {int(c) for c in Creator.objects.values_list("code", flat=True) if str(c).isdigit()}
    used |= {int(b[4:6]) for b in ProductNumber.objects.values_list("base", flat=True) if b[4:6].isdigit()}
    for n in range(1, 100):
        if n not in used:
            return f"{n:02d}"
    raise NumberError("Усі коди «Хто створив» 01–99 зайняті.")


@transaction.atomic
def add_creator(user, name="") -> Creator:
    """«＋ Додати мене»: розробник для людини з наступним вільним кодом (або прив'язати наявного з тим самим ім'ям)."""
    NumberSettings.objects.select_for_update().get_or_create(pk=1)
    c = creator_for(user)
    if c:
        if c.user_id is None:
            c.user = user
            c.save(update_fields=["user"])
        return c
    name = (name or f"{user.first_name} {user.last_name}".strip() or user.get_username()).strip()[:120]
    return Creator.objects.create(code=next_creator_code(), name=name, user=user)


@transaction.atomic
def link_creator(user, code) -> Creator:
    """«👷 Це я»: прив'язати людину до наявного розробника (код з таблиці, ще без користувача Minerva)."""
    NumberSettings.objects.select_for_update().get_or_create(pk=1)
    c = Creator.objects.select_for_update().filter(code=str(code or "").strip().zfill(2)[:2]).first()
    if c is None:
        raise NumberError("Такого розробника немає в довіднику.")
    mine = Creator.objects.filter(user=user).exclude(pk=c.pk).first()
    if mine:
        raise NumberError(f"Ви вже в довіднику розробників з кодом {mine.code} — змінити може адміністратор "
                          "(«👷 Хто створив»).")
    if c.user_id and c.user_id != user.pk:
        raise NumberError(f"Код {c.code} уже прив'язаний до іншої людини.")
    if c.user_id != user.pk:
        c.user = user
        c.save(update_fields=["user"])
    return c


def dictionaries(user=None) -> dict:
    """Довідники для сторінки, API й MCP. free — розробник ще не прив'язаний до користувача Minerva."""
    me = creator_for(user) if user is not None else None
    return {
        "types": [{"code": t.code, "name": t.name} for t in ProductType.objects.filter(is_active=True)],
        "applications": [{"code": a.code, "name": a.name} for a in Application.objects.filter(is_active=True)],
        "creators": [{"code": c.code, "name": c.name, "me": bool(me and c.pk == me.pk), "free": c.user_id is None}
                     for c in Creator.objects.filter(is_active=True)],
        "customers": [{"id": c.pk, "name": c.name, "code": c.code}
                      for c in NumberCustomer.objects.filter(is_active=True)],
        "statuses": [{"code": k, "name": v, "excel": EXCEL_STATUS[k]} for k, v in ProductNumber.STATUSES],
        "me": me.code if me else "",
    }


# ── Наступний вільний і видача ────────────────────────────────────────────────

def group_prefix(type_, application, creator) -> str:
    return f"{type_.code}{application.code}{creator.code}"


def next_serial(prefix: str) -> int:
    """Найбільший порядковий у групі + 1 (за основою номера — і для імпортованих рядків без довідників)."""
    serials = [int(b[6:8]) for b in ProductNumber.objects.filter(base__startswith=prefix).values_list("base", flat=True)
               if len(b) == 8 and b[6:8].isdigit()]
    return (max(serials) if serials else 0) + 1


def _parts(type_, application, creator):
    t, a, c = resolve_type(type_), resolve_application(application), resolve_creator(creator)
    missing = [name for name, v in (("тип", t), ("частоту / застосування", a), ("хто створив", c)) if v is None]
    if missing:
        raise NumberError("Виберіть " + ", ".join(missing) + ".")
    if not (t.is_active and a.is_active and c.is_active):
        raise NumberError("Цей тип, частота чи розробник вимкнені в довідниках.")
    return t, a, c


def peek(type_, application, creator) -> dict:
    """Який номер отримаєте зараз (нічого не бере): {number, prefix, serial, taken_in_group}."""
    t, a, c = _parts(type_, application, creator)
    prefix = group_prefix(t, a, c)
    serial = next_serial(prefix)
    if serial > SERIAL_MAX:
        raise NumberError(f"У групі {prefix} зайняті всі номери 01–{SERIAL_MAX}.")
    return {"number": f"{prefix}{serial:02d}", "prefix": prefix, "serial": serial, "taken_in_group": serial - 1,
            "meaning": meaning_text(t, a, c, serial)}


def meaning_text(t, a, c, serial=None) -> str:
    bits = [f"{t.code} — {t.name}", f"{a.code} — {a.name}", f"{c.code} — {c.name}"]
    if serial is not None:
        bits.append(f"{serial:02d} — {'перший у групі' if serial == 1 else f'{serial}-й у групі'}")
    return " · ".join(bits)


def take(type_, application, creator, *, description="", customer=None, project=None, status="", user=None,
         source=ProductNumber.MINERVA, request_text="", notes="") -> ProductNumber:
    """Взяти наступний вільний номер групи (атомарно). Помилка — NumberError з поясненням."""
    t, a, c = _parts(type_, application, creator)
    cust = resolve_customer(customer) if customer not in (None, "") else None
    if customer not in (None, "") and cust is None:
        raise NumberError(f"Клієнта «{customer}» немає в довіднику номерів.")
    status = normalize_status(status) or NumberSettings.load().default_status
    with transaction.atomic():
        NumberSettings.objects.select_for_update().get_or_create(pk=1)   # замок: одна видача одночасно
        prefix = group_prefix(t, a, c)
        serial = next_serial(prefix)
        if serial > SERIAL_MAX:
            raise NumberError(f"У групі {prefix} зайняті всі номери 01–{SERIAL_MAX}.")
        base = f"{prefix}{serial:02d}"
        return ProductNumber.objects.create(
            number=base, base=base, type=t, application=a, creator=c, serial=serial,
            description=str(description or "").strip(), customer=cust, project=project, status=status,
            modified_on=timezone.localdate(), source=source, request_text=str(request_text or "")[:2000],
            notes=str(notes or "").strip(), created_by=user if getattr(user, "is_authenticated", False) else None)


def _same_text(s) -> str:
    return " ".join(str(s or "").lower().split())


def recent_same(user, description="", request_text="") -> ProductNumber | None:
    """Номер, який людина щойно взяла з тим самим описом / запитом (подвійне «Взяти»), — інакше None."""
    desc, req = _same_text(description), _same_text(request_text)
    if user is None or not getattr(user, "is_authenticated", False) or not (desc or req):
        return None
    since = timezone.now() - datetime.timedelta(minutes=max(NumberSettings.load().undo_minutes, REPEAT_MINUTES))
    for o in (ProductNumber.objects.filter(created_by=user, created_at__gte=since).exclude(source=ProductNumber.IMPORT)
              .order_by("-created_at")[:20]):
        if (desc and _same_text(o.description) == desc) or (req and _same_text(o.request_text) == req):
            return o
    return None


@transaction.atomic
def renumber(obj: ProductNumber, user=None) -> ProductNumber:
    """Дубль (той самий номер має інший виріб): цьому запису — наступний вільний номер тієї самої групи.
    Старий номер лишається за іншим записом; у примітках — звідки."""
    NumberSettings.objects.select_for_update().get_or_create(pk=1)
    obj = ProductNumber.objects.select_for_update().get(pk=obj.pk)
    if not ProductNumber.objects.filter(number__iexact=obj.number).exclude(pk=obj.pk).exists():
        raise NumberError("Цей номер не має дубля — номер не змінюється.")
    prefix = obj.base[:6]
    serial = next_serial(prefix)
    if serial > SERIAL_MAX:
        raise NumberError(f"У групі {prefix} зайняті всі номери 01–{SERIAL_MAX}.")
    old = obj.number
    obj.base = f"{prefix}{serial:02d}"
    obj.serial = serial
    obj.number = obj.base + obj.suffix
    who = (user.get_full_name() or user.get_username()) if getattr(user, "is_authenticated", False) else ""
    line = f"Раніше {old} (той самий номер мав інший виріб) → {obj.number}, {timezone.localdate():%d.%m.%Y}"
    obj.notes = (obj.notes.rstrip() + "\n" if obj.notes.strip() else "") + line + (f" · {who}" if who else "")
    obj.modified_on = timezone.localdate()
    obj.save()
    return obj


def can_undo(obj: ProductNumber, user) -> bool:
    """Скасувати можна свій щойно взятий номер, поки ним не користувались (немає товару з цим номером)."""
    if obj is None or user is None or obj.created_by_id != getattr(user, "pk", None) or obj.source == obj.IMPORT:
        return False
    minutes = NumberSettings.load().undo_minutes
    if timezone.now() - obj.created_at > datetime.timedelta(minutes=minutes):
        return False
    from inventory.models import Product
    return not Product.objects.filter(sku__istartswith=obj.base).exists()


def undo(obj: ProductNumber, user) -> str:
    """↶ Скасувати: запис видаляється (номер знову вільний, якщо він останній у групі). '' — готово."""
    if not can_undo(obj, user):
        return "Скасувати вже не можна: минув час, номер не ваш або ним уже користуються. Змініть стан на «Зупинено»."
    obj.delete()
    return ""


# ── Довідка про номер ─────────────────────────────────────────────────────────

def admin_url(obj) -> str:
    return reverse("admin:product_numbers_productnumber_change", args=[obj.pk])


def products_for(base: str, limit=PRODUCTS_LIMIT) -> list:
    """Товари складу, артикул яких починається з номера (AN220213-01C-175-MHF1), з доступним залишком."""
    try:
        from inventory.models import Product
        from inventory.services.stock import annotate_stock
        qs = annotate_stock(Product.objects.filter(sku__istartswith=base)).order_by("sku")[:limit]
        return [{"id": p.pk, "sku": p.sku, "name": p.name or "", "active": p.is_active,
                 "on_hand": float(p._on_hand or 0), "available": float(p._available or 0),
                 "url": reverse("admin:inventory_product_change", args=[p.pk])} for p in qs]
    except Exception:  # noqa: BLE001 — довідка про номер без складу краще, ніж помилка
        import logging
        logging.getLogger(__name__).exception("products for %s", base)
        return []


def info(obj: ProductNumber, with_products=False) -> dict:
    d = {
        "id": obj.pk, "number": obj.number, "base": obj.base, "suffix": obj.suffix,
        "type": obj.type.code if obj.type_id else obj.base[:2],
        "type_name": obj.type.name if obj.type_id else "",
        "application": obj.application.code if obj.application_id else obj.base[2:4],
        "application_name": obj.application.name if obj.application_id else "",
        "creator": obj.creator.code if obj.creator_id else obj.base[4:6],
        "creator_name": obj.creator.name if obj.creator_id else "",
        "serial": obj.base[6:8],
        "description": obj.description, "status": obj.status, "status_name": obj.get_status_display(),
        "status_excel": EXCEL_STATUS.get(obj.status, ""), "tone": STATUS_TONE.get(obj.status, ""),
        "customer": obj.customer.name if obj.customer_id else "",
        "customer_code": obj.customer.code if obj.customer_id else "",
        "modified_on": obj.modified_on.isoformat() if obj.modified_on else None,
        "hfss_file": obj.hfss_file, "altium_file": obj.altium_file, "gerber_files": obj.gerber_files,
        "variants": obj.variants, "notes": obj.notes,
        "project": ({"id": obj.project_id, "code": obj.project.code, "name": obj.project.name,
                     "url": reverse("admin:projects_project_change", args=[obj.project_id])}
                    if obj.project_id else None),
        "source": obj.source, "created_by": obj.created_by.get_username() if obj.created_by_id else "",
        "created_at": obj.created_at.isoformat() if obj.created_at else None,
        "url": admin_url(obj) if obj.pk else "",
    }
    if with_products:
        d["products"] = products_for(obj.base)
    return d


def _qs():
    return ProductNumber.objects.select_related("type", "application", "creator", "customer", "project", "created_by")


def decode(base: str) -> dict:
    """Що означає кожна частина номера (навіть якщо такого номера ще немає)."""
    t = ProductType.objects.filter(code=base[:2].upper()).first() if len(base) >= 2 else None
    a = Application.objects.filter(code=base[2:4]).first() if len(base) >= 4 else None
    c = Creator.objects.filter(code=base[4:6]).first() if len(base) >= 6 else None
    out = []
    if len(base) >= 2:
        out.append({"part": "type", "code": base[:2].upper(), "label": "Тип",
                    "name": t.name if t else "", "known": t is not None})
    if len(base) >= 4:
        out.append({"part": "application", "code": base[2:4], "label": "Частота / застосування",
                    "name": a.name if a else "", "known": a is not None})
    if len(base) >= 6:
        out.append({"part": "creator", "code": base[4:6], "label": "Хто створив",
                    "name": c.name if c else "", "known": c is not None})
    if len(base) >= 8:
        out.append({"part": "serial", "code": base[6:8], "label": "Порядковий", "name": "", "known": True})
    return {"parts": out, "type": t, "application": a, "creator": c}


def group_info(prefix: str, limit=8) -> dict:
    """Група (перші 6 знаків): скільки номерів, останні, наступний вільний."""
    qs = _qs().filter(base__startswith=prefix).order_by("-base", "-pk")
    serial = next_serial(prefix)
    return {"prefix": prefix, "count": qs.count(),
            "next": f"{prefix}{serial:02d}" if serial <= SERIAL_MAX else "",
            "latest": [info(o) for o in qs[:limit]]}


def search(q="", *, type_="", application="", creator="", status="", customer="", project=None):
    """Пошук у реєстрі: номер / частина номера, опис, клієнт, файли, примітки; фільтри — коди довідників."""
    qs = _qs()
    q = str(q or "").strip()
    if q:
        p = parse(q)
        pre = prefix_of(q)
        if p:
            qs = qs.filter(base=p.base)
        elif pre:
            qs = qs.filter(base__startswith=pre)
        else:
            cond = Q()
            for word in q.split()[:6]:
                cond &= (Q(number__icontains=word) | Q(description__icontains=word) | Q(notes__icontains=word)
                         | Q(customer__name__icontains=word) | Q(hfss_file__icontains=word)
                         | Q(altium_file__icontains=word) | Q(gerber_files__icontains=word)
                         | Q(variants__icontains=word) | Q(request_text__icontains=word)
                         | Q(project__code__icontains=word) | Q(project__name__icontains=word))
            qs = qs.filter(cond)
    if type_:
        qs = qs.filter(base__startswith=str(type_).upper()[:2])
    if application:
        qs = qs.filter(base__regex=r"^.{2}" + re.escape(str(application).zfill(2)[:2]))
    if creator:
        qs = qs.filter(base__regex=r"^.{4}" + re.escape(str(creator).zfill(2)[:2]))
    if status:
        qs = qs.filter(status=normalize_status(status) or status)
    if customer:
        c = resolve_customer(customer)
        qs = qs.filter(customer=c) if c else qs.none()
    if project is not None:
        qs = qs.filter(project=project)
    return qs


def lookup(q, limit=LOOKUP_LIMIT) -> dict:
    """«Дав номер — що це?»: повний номер / артикул → записи, розшифровка, товари складу, група; частина номера —
    група; інакше — пошук за словами. Нічого не змінює."""
    q = str(q or "").strip()[:200]
    if not q:
        return {"kind": "empty", "records": []}
    p = parse(q)
    if p:
        records = list(_qs().filter(base=p.base).order_by("suffix", "pk"))
        exact = [r for r in records if r.number.upper() == p.number.upper()]
        dec = decode(p.base)
        out = {
            "kind": "number", "query": q, "number": p.number, "base": p.base, "suffix": p.suffix,
            "found": bool(records), "exact": bool(exact),
            "records": [info(r) for r in records[:limit]],
            "duplicate": len({(r.suffix or "") for r in records}) < len(records),
            "parts": dec["parts"], "products": products_for(p.base),
            "group": group_info(p.base[:6], limit=5),
        }
        if not records:
            out["free"] = p.serial >= next_serial(p.base[:6])
        return out
    pre = prefix_of(q)
    if pre:
        records = list(_qs().filter(base__startswith=pre).order_by("base", "suffix", "pk")[:limit])
        out = {"kind": "prefix", "query": q, "prefix": pre, "records": [info(r) for r in records],
               "total": ProductNumber.objects.filter(base__startswith=pre).count(), "parts": decode(pre)["parts"]}
        if len(pre) == 6:
            out["group"] = group_info(pre, limit=5)
        return out
    qs = search(q).order_by("-updated_at")
    return {"kind": "search", "query": q, "records": [info(r) for r in qs[:limit]], "total": qs.count()}


def duplicate_numbers() -> list:
    """Номери, які мають кілька різних записів (успадковано з таблиці) — щоб людина розібралась."""
    from django.db.models import Count
    return list(ProductNumber.objects.values("number").annotate(n=Count("pk")).filter(n__gt=1)
                .order_by("number").values_list("number", flat=True))


def stats() -> dict:
    qs = ProductNumber.objects.all()
    last = qs.aggregate(m=Max("created_at"))["m"]
    return {"total": qs.count(), "development": qs.filter(status=ProductNumber.DEVELOPMENT).count(),
            "duplicates": len(duplicate_numbers()), "last": last}
