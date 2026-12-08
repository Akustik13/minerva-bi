"""
suppliers/services/mouser_cart.py — 🛒 кошик Mouser з оцінки BOM і чернетка закупівлі.

  items(estimate, boards)          — що купити для тиражу: [{mouser_pn, qty, customer_pn, line}] (з bom.plan);
  create(estimate, boards, user)   — кошик Mouser (Cart API: insert без CartKey — новий; з cart_key оцінки —
                                     увесь кошик замінюється тим, що треба для тиражу) + знімок відповіді в оцінці;
                                     draft_po=True — чернетка закупівлі (PO, «Draft»: на склад не впливає, у
                                     «Очікується» не рахується) з цінами кошика;
  refresh(estimate)                — прочитати кошик з Mouser знову (ціни могли змінитися);
  draft_po(estimate, cart, user)   — чернетка закупівлі постачальника Mouser; уже є чернетка цієї оцінки —
                                     позиції замінюються. Номер чернетки («PO-123») — впишіть у полі «PO Number» на
                                     mouser.de при оформленні: імпорт замовлень прив'яже замовлення до неї;
  upload_rows(estimate, boards)    — що купити для тиражу — для завантаження на mouser.de (BOM Tool / Price &
                                     Availability Assistant): знайдене — Mouser № і кількість як у кошику, не знайдене
                                     — MPN і виробник (Mouser спробує сам), без «не купувати» й узятого з нашого складу;
  xlsx_bytes(estimate, boards)     — ⬇ Excel для mouser.de: один аркуш, перший рядок — назви колонок UPLOAD_HEADERS
                                     (без шапки й підсумків, що заважають імпорту), кількість — числом;
  csv_text(estimate, boards)       — те саме в CSV;
  cart_link(estimate)              — посилання на кошик (налаштування «Адреса кошика на сайті»).

Customer Part Number (до 21 знака) — артикул Minerva, якщо позиція — наш товар, інакше «B<оцінка>-<№ позиції>»:
Mouser друкує його на пакетиках, а імпорт замовлень за ним знаходить товар.
"""
from __future__ import annotations

import csv
import io
import re
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from suppliers.services import bom
from suppliers.services.mouser import Client, MouserError, norm, to_decimal

CPN_MAX = 21
CPN_RE = re.compile(r"^B(\d+)-(\d+)$")
NOTE_PREFIX = "🧮 З оцінки BOM"


def customer_pn(estimate, line) -> str:
    if line.product_id and len(line.product.sku) <= CPN_MAX and "*" not in line.product.sku:
        return line.product.sku
    return f"B{estimate.pk}-{line.position}"[:CPN_MAX]


def items(estimate, boards) -> list:
    data = bom.plan(estimate, save=False)
    if boards not in data["boards"]:
        raise bom.BomError(f"Тиражу {boards} немає в оцінці (є: {', '.join(map(str, data['boards']))}).")
    idx = data["boards"].index(boards)
    out = []
    for row in data["rows"]:
        ln, cell = row["line"], row["cells"][idx]
        if cell.get("qty") and ln.mouser_pn and cell.get("state") in ("ok", "short"):
            out.append({"mouser_pn": ln.mouser_pn, "qty": int(cell["qty"]), "customer_pn": customer_pn(estimate, ln),
                        "line": ln, "unit": cell.get("unit"), "total": cell.get("total")})
    return out


def create(estimate, boards, user=None, draft=True, client=None) -> dict:
    """→ знімок кошика. Помилка Mouser — MouserError; нічого купувати — BomError."""
    todo = items(estimate, int(boards))
    if not todo:
        raise bom.BomError("Для цього тиражу нічого купувати на Mouser (усе є на складі або деталі не знайдено).")
    client = client or Client()
    if estimate.cart_key:
        try:
            snap = client.cart_update(estimate.cart_key, todo)
        except MouserError as e:
            if e.code in ("no_key", "bad_key", "rate_limited", "network"):
                raise
            snap = client.cart_insert(todo)              # старий кошик уже оформлено / зник — новий
    else:
        snap = client.cart_insert(todo)
    if not snap.get("cart_key"):
        raise MouserError("Mouser не повернув номер кошика." + (f" {snap['errors']}" if snap.get("errors") else ""),
                          code="no_cart")
    estimate.cart_key = snap["cart_key"][:40]
    estimate.cart_boards = int(boards)
    estimate.cart = snap
    estimate.cart_at = timezone.now()
    estimate.save(update_fields=["cart_key", "cart_boards", "cart", "cart_at", "updated_at"])
    if draft:
        draft_po(estimate, snap, user)
    return snap


def refresh(estimate, client=None) -> dict:
    if not estimate.cart_key:
        raise bom.BomError("Кошика Mouser для цієї оцінки ще немає.")
    snap = (client or Client()).cart_get(estimate.cart_key)
    estimate.cart = snap
    estimate.cart_at = timezone.now()
    estimate.save(update_fields=["cart", "cart_at", "updated_at"])
    return snap


def draft_po(estimate, snap, user=None):
    """Чернетка закупівлі з кошика (див. опис модуля). Оформлену (не Draft) закупівлю не змінює."""
    from inventory.models import PurchaseOrder, PurchaseOrderLine
    from suppliers.services import mouser_orders
    lines_by_cpn = {customer_pn(estimate, ln): ln for ln in estimate.lines.select_related("product")}
    lines_by_pn = {norm(ln.mouser_pn): ln for ln in estimate.lines.select_related("product") if ln.mouser_pn}
    currency = (snap.get("currency") or estimate.currency or "EUR")[:8]
    with transaction.atomic():
        po = estimate.purchase_order
        if po is not None:
            po = PurchaseOrder.objects.select_for_update().filter(pk=po.pk).first()
        if po is None or po.status != PurchaseOrder.Status.DRAFT:
            po = PurchaseOrder.objects.create(supplier=mouser_orders.supplier(), status=PurchaseOrder.Status.DRAFT,
                                              currency=currency)
        po.lines.all().delete()
        total, codes = Decimal("0"), []
        for it in snap.get("items") or []:
            ln = lines_by_cpn.get(it.get("customer_pn")) or lines_by_pn.get(norm(it.get("mouser_pn")))
            unit = to_decimal(it.get("unit"))
            ext = to_decimal(it.get("total"))
            if ext is not None:
                total += ext
            desc = " · ".join(x for x in (it.get("mpn"), it.get("description")) if x)[:255]
            if not (ln and ln.product_id):
                codes.append((ln.mpn if ln else "") or it.get("mpn") or it.get("mouser_pn"))
            PurchaseOrderLine.objects.create(
                purchase_order=po, product=ln.product if ln and ln.product_id else None,
                description=desc or it.get("mouser_pn", ""), qty_ordered=Decimal(it.get("qty") or 0),
                unit_price=unit, currency=currency, external_line_id=f"mouser:{it.get('mouser_pn')}"[:64],
                external_sku=str(it.get("mouser_pn") or "")[:100],
                notes=(f"ціна {it.get('unit')} {currency}/шт" if unit is not None else "")[:255])
        po.currency = currency
        po.ordered_skus = mouser_orders.ordered_text("", codes)     # чернетка перебудовується з кошика цілком
        po.total_price = total.quantize(Decimal("0.01")) if total else None
        if not po.notes or po.notes.startswith(NOTE_PREFIX):
            po.notes = (f"{NOTE_PREFIX} «{estimate.name}» (#{estimate.pk}), тираж {estimate.cart_boards} · кошик "
                        f"Mouser {estimate.cart_key}. При оформленні на сайті Mouser впишіть PO Number: {po}")
        po.save()
        if estimate.purchase_order_id != po.pk:
            estimate.purchase_order = po
            estimate.save(update_fields=["purchase_order", "updated_at"])
    return po


# (ключ рядка upload_rows, назва колонки, як її розуміє Mouser, ширина в Excel); вибір людини — bom_columns
UPLOAD_COLUMNS = (
    ("mouser_pn", "Mouser Part Number", 24),
    ("qty", "Quantity", 10),
    ("customer_pn", "Customer Part Number", 22),
    ("mpn", "Manufacturer Part Number", 26),
    ("manufacturer", "Manufacturer", 22),
    ("description", "Description", 50),
    ("refs", "Reference Designator", 30),
)
UPLOAD_HEADERS = tuple(h for _, h, _ in UPLOAD_COLUMNS)
# Те саме для digikey.de (myLists / BOM Manager → «Upload a file»: назви колонок, які DigiKey зіставляє сам)
DIGIKEY_HEADERS = {"mouser_pn": "Digi-Key Part Number", "qty": "Quantity", "customer_pn": "Customer Reference",
                   "mpn": "Manufacturer Part Number", "manufacturer": "Manufacturer", "description": "Description",
                   "refs": "Reference Designator"}


JLCPCB_HEADERS = {"mouser_pn": "JLCPCB Part #", "qty": "Quantity", "customer_pn": "Customer Reference",
                  "mpn": "Manufacturer Part Number", "manufacturer": "Manufacturer", "description": "Comment",
                  "refs": "Designator"}
SHEET_TITLES = {"digikey": "DigiKey BOM", "jlcpcb": "JLCPCB BOM"}


def upload_columns(platform="mouser") -> tuple:
    """[(ключ, назва колонки у файлі, ширина)] — назви, які розуміє сайт платформи оцінки."""
    heads = {"digikey": DIGIKEY_HEADERS, "jlcpcb": JLCPCB_HEADERS}.get(platform)
    if heads:
        return tuple((k, heads[k], w) for k, _h, w in UPLOAD_COLUMNS)
    return UPLOAD_COLUMNS


def upload_rows(estimate, boards, only=None) -> list:
    """[{mouser_pn, qty, customer_pn, mpn, manufacturer, description, refs, found}] — див. опис модуля.
    only — лише ці позиції (pk), напр. «де дешевше» з порівняння платформ."""
    data = bom.plan(estimate, save=False)
    boards = int(boards)
    if boards not in data["boards"]:
        raise bom.BomError(f"Тиражу {boards} немає в оцінці (є: {', '.join(map(str, data['boards']))}).")
    idx = data["boards"].index(boards)
    out = []
    for row in data["rows"]:
        ln, cell = row["line"], row["cells"][idx]
        if ln.skip or cell.get("state") in ("skip", "stock") or (only is not None and ln.pk not in only):
            continue
        p = ln.part if ln.mouser_pn and (ln.part or {}).get("mouser_pn") else {}
        qty = int(cell.get("qty") or cell.get("to_buy") or 0)
        if qty <= 0:
            continue
        out.append({"mouser_pn": p.get("mouser_pn", ""), "qty": qty, "customer_pn": customer_pn(estimate, ln),
                    "mpn": (p.get("mpn") or ln.mpn)[:120], "manufacturer": (p.get("manufacturer") or ln.manufacturer)[:120],
                    "description": (ln.description or p.get("description") or "")[:250],
                    "refs": " ".join(str(ln.refs or "").split())[:250], "found": bool(p)})
    return out


def upload_table(estimate, boards, columns=None, only=None) -> tuple:
    """(колонки [(ключ, назва, ширина)], рядки) — лише вибрані колонки (None — усі, порядок — UPLOAD_COLUMNS).
    Рядок без номера деталі у вибраних колонках (не знайдено на Mouser, а колонки MPN немає) — не потрапляє."""
    cols = [c for c in upload_columns(estimate.platform) if columns is None or c[0] in columns]
    part_keys = [k for k, _, _ in cols if k in ("mouser_pn", "mpn")]
    rows = [[r[k] for k, _, _ in cols] for r in upload_rows(estimate, boards, only)
            if any(r[k] for k in part_keys)]
    return cols, rows


def xlsx_bytes(estimate, boards, columns=None, only=None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    cols, rows = upload_table(estimate, boards, columns, only)
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_TITLES.get(estimate.platform, "Mouser BOM")
    ws.append([h for _, h, _ in cols])
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in rows:
        ws.append(row)
    for i, (_, _, width) in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def csv_text(estimate, boards, columns=None) -> str:
    cols, rows = upload_table(estimate, boards, columns)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([h for _, h, _ in cols])
    w.writerows(rows)
    return buf.getvalue()


def cart_link(estimate) -> str:
    from suppliers.models import MouserSettings
    tpl = (MouserSettings.get().cart_url or "").strip() or "https://www.mouser.de/Cart/"
    if not tpl.startswith(("http://", "https://")):
        return ""
    return tpl.replace("{cart_key}", estimate.cart_key or "")
