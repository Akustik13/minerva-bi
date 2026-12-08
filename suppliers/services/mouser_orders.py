"""
suppliers/services/mouser_orders.py — 📜 замовлення Mouser → закупівлі Minerva (inventory.PurchaseOrder).

Кожне замовлення Mouser — одна закупівля: постачальник Mouser, external_source «mouser», external_id — Web Order №
(без нього — «so:<Sales Order №>»), supplier_order_no — Sales Order №. Повтор нічого не дублює (inventory/services/
purchases.upsert). Позиції: external_line_id «mouser:<Mouser №>», external_sku — Mouser №; товар Minerva — за
Customer Part Number (артикул Minerva або «B<оцінка>-<позиція>» з кошика оцінки BOM), далі за MPN (артикул /
аліас) і за тим, як цю деталь купували раніше. Чернетка закупівлі з кошика оцінки BOM (Draft) прив'язується, якщо в
замовленні Mouser PO Number = її номер («PO-123»): вона й стає цією закупівлею. Трек-номери → вхідні посилки
«📥 До нас» (shipping/services/incoming.create) — далі трекінг і «📥 Посилку доставлено» як для всіх закупівель.
Скасоване в Mouser → закупівля скасована. Отримання на склад — як завжди (позиції закупівлі / доставлена посилка).

  supplier()                   — картка постачальника Mouser (налаштування → назва «Mouser» → нова);
  history(days, start, end)    — список замовлень з Mouser (кеш 10 хв) + наша закупівля, якщо вже є;
  detail(web, sales)           — одне замовлення з Mouser (позиції, трек-номери);
  import_order(item, user)     — створити / оновити закупівлю → (po, created, warnings);
  sync(days, user)             — усі замовлення за період → {created, updated, skipped, errors, text};
  due() / auto()               — cron `mouser_orders --if-due` (MouserSettings.orders_auto, кожні N годин).
"""
from __future__ import annotations

import datetime
import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from suppliers.services.mouser import Client, MouserError, norm, to_decimal

logger = logging.getLogger(__name__)

SOURCE = "mouser"
HISTORY_TTL = 600
MAX_DAYS = 730


def supplier():
    from inventory.models import Supplier
    from suppliers.models import MouserSettings
    cfg = MouserSettings.get()
    if cfg.supplier_id:
        return cfg.supplier
    s = Supplier.objects.filter(name__iexact="Mouser Electronics").first() or Supplier.objects.filter(
        Q(name__icontains="mouser") | Q(website__icontains="mouser.") | Q(email__icontains="@mouser.")).order_by(
        "pk").first()
    if s is None:
        s = Supplier.objects.create(name="Mouser Electronics", website="https://" + (cfg.site or "www.mouser.de"),
                                    currency=(cfg.currency_code or "EUR")[:3], addr_country="US")
    MouserSettings.objects.filter(pk=1).update(supplier=s)
    return s


def external_id(item) -> str:
    return (str(item.get("web") or "").strip() or ("so:" + str(item.get("sales") or "").strip()))[:64]


def _find_po(item):
    from inventory.models import PurchaseOrder
    keys = [k for k in {external_id(item), "so:" + str(item.get("sales") or "")} if k not in ("", "so:")]
    po = PurchaseOrder.objects.filter(external_source=SOURCE, external_id__in=keys).first()
    if po is None and item.get("sales"):
        po = PurchaseOrder.objects.filter(external_source=SOURCE, supplier_order_no=item["sales"]).first()
    return po


def _draft_for(item):
    """Чернетка закупівлі Mouser з номером = PO Number замовлення (кошик оцінки BOM)."""
    from inventory.models import PurchaseOrder
    ref = str(item.get("po_number") or "").strip()
    if not ref:
        return None
    return PurchaseOrder.objects.filter(code__iexact=ref, status=PurchaseOrder.Status.DRAFT,
                                        external_id="").first()


def history(days=None, start=None, end=None, client=None, fresh=False) -> list:
    from core.shared_cache import cache
    from suppliers.models import MouserSettings
    end = end or timezone.localdate()
    if start is None:
        start = end - datetime.timedelta(days=max(1, min(int(days or MouserSettings.get().orders_days or 60), MAX_DAYS)))
    key = f"mouser-history:{start.isoformat()}:{end.isoformat()}"
    rows = None if fresh else cache.get(key)
    if rows is None:
        rows = (client or Client()).order_history(start, end)
        cache.set(key, rows, HISTORY_TTL)
    from inventory.models import PurchaseOrder
    ids = [external_id(r) for r in rows] + ["so:" + r["sales"] for r in rows if r.get("sales")]
    pos = {p.external_id: p for p in PurchaseOrder.objects.filter(external_source=SOURCE, external_id__in=ids)}
    drafts = {p.code.lower(): p for p in PurchaseOrder.objects.filter(
        code__in=[r["po_number"] for r in rows if r.get("po_number")], status=PurchaseOrder.Status.DRAFT)}
    out = []
    for r in rows:
        po = pos.get(external_id(r)) or pos.get("so:" + r.get("sales", ""))
        draft = drafts.get((r.get("po_number") or "").lower()) if po is None else None
        out.append({**r, "po": po, "draft": draft, "cancelled": "cancel" in (r.get("status") or "").lower()})
    return out


def detail(web="", sales="", client=None) -> dict:
    from core.shared_cache import cache
    key = f"mouser-order:{web}:{sales}"
    d = cache.get(key)
    if d is None:
        d = (client or Client()).order_detail(web=web, sales=sales)
        cache.set(key, d, HISTORY_TTL)
    return d


def _product_for(line, by_mouser):
    from inventory.services.stock import resolve_sku
    from suppliers.models import BomLine
    from suppliers.services.mouser_cart import CPN_RE
    cpn = line.get("customer_pn") or ""
    m = CPN_RE.match(cpn)
    if m:
        bl = BomLine.objects.filter(estimate_id=int(m.group(1)), position=int(m.group(2))).select_related(
            "product").first()
        if bl and bl.product_id:
            return bl.product
    elif cpn:
        p = resolve_sku(cpn)
        if p:
            return p
    if line.get("mpn"):
        p = resolve_sku(line["mpn"])
        if p:
            return p
    return by_mouser.get(norm(line.get("mouser_pn")))


def _known_products(lines) -> dict:
    """Mouser № → товар, як цю деталь купували раніше (позиції закупівель з товаром)."""
    from inventory.models import PurchaseOrderLine
    pns = [ln["mouser_pn"] for ln in lines if ln.get("mouser_pn")]
    if not pns:
        return {}
    out = {}
    for pl in PurchaseOrderLine.objects.filter(external_sku__in=pns, product__isnull=False).select_related(
            "product").order_by("-pk"):
        out.setdefault(norm(pl.external_sku), pl.product)
    return out


def ordered_text(old, codes, limit=500) -> str:
    """«Що замовляли» закупівлі (`PurchaseOrder.ordered_skus`): наявні артикули (вписані людиною чи з документів)
    + MPN позицій без товару Minerva — інакше колонка списку закупівель для деталей Mouser порожня."""
    from inventory.services.po_documents import ordered_codes
    out, seen = [], set()
    for c in ordered_codes(old) + [str(x).strip() for x in codes if x and str(x).strip()]:
        if c.upper() in seen:
            continue
        if len(", ".join(out + [c])) > limit:
            break
        seen.add(c.upper())
        out.append(c)
    return ", ".join(out)


def import_order(item, user=None, client=None, data=None):
    """Замовлення зі списку history → закупівля. → (po, created, warnings). Див. опис модуля."""
    from inventory.models import PurchaseOrder
    from inventory.services import purchases
    d = data or detail(item.get("web", ""), item.get("sales", ""), client=client)
    item = {**item, **{k: d[k] for k in ("web", "sales", "po_number") if d.get(k)}}
    ext = external_id(item)
    if ext in ("", "so:"):
        raise MouserError("У замовлення Mouser немає номера.", code="no_order")
    sup = supplier()
    currency = (d.get("currency") or "EUR")[:8]
    by_mouser = _known_products(d.get("lines") or [])
    lines, seen, warnings = [], {}, []
    for ln in d.get("lines") or []:
        pn = ln.get("mouser_pn") or ln.get("mpn")
        if not pn:
            continue
        lid = f"mouser:{pn}"[:64]
        seen[lid] = seen.get(lid, 0) + 1
        if seen[lid] > 1:
            lid = f"{lid}:{seen[lid]}"[:64]
        prod = _product_for(ln, by_mouser)
        lines.append({"line_id": lid, "sku": prod.sku if prod else "", "_mouser": pn, "_prod": prod,
                      "_cpn": ln.get("customer_pn") or "", "_mpn": ln.get("mpn") or "",
                      "qty": ln.get("qty") or 0, "unit_price": ln.get("unit") or None,
                      "description": " · ".join(x for x in (ln.get("mpn"), ln.get("description")) if x)[:255],
                      "currency": currency,
                      "notes": (f"Mouser {pn}" + (f" · ціна {ln['unit']} {currency}/шт" if ln.get("unit") else ""))[:255]})
    with transaction.atomic():
        po = _find_po(item)
        created = False
        if po is None:
            draft = _draft_for(item)
            if draft is not None:
                draft = PurchaseOrder.objects.select_for_update().get(pk=draft.pk)
                draft.external_source, draft.external_id = SOURCE, ext
                draft.status = PurchaseOrder.Status.ORDERED
                draft.save(update_fields=["external_source", "external_id", "status", "updated_at"])
                keep = {x["line_id"] for x in lines}
                draft.lines.exclude(external_line_id__in=keep).filter(qty_received=0).delete()
                po = draft
            else:
                created = True
        payload = {"external_id": ext, "supplier": sup.name, "supplier_order_no": item.get("sales") or "",
                   "currency": currency,
                   "lines": [{k: v for k, v in x.items() if not k.startswith("_") and v not in (None, "")}
                             for x in lines if x["sku"]]}
        if item.get("date"):
            payload["order_date"] = item["date"]
        cancelled = "cancel" in (d.get("status") or item.get("status") or "").lower()
        po, made, warns = purchases.upsert(payload, SOURCE, po=po)
        created = created and made
        warnings += warns
        # позиції без товару Minerva — upsert вимагає sku: пишемо напряму (на склад не впливають)
        from inventory.models import PurchaseOrderLine
        existing = {pl.external_line_id: pl for pl in po.lines.all()}
        for x in lines:
            pl = existing.get(x["line_id"])
            if x["sku"]:
                if pl is not None and pl.external_sku != x["_mouser"]:
                    pl.external_sku = x["_mouser"][:100]
                    pl.notes = x["notes"]
                    pl.save(update_fields=["external_sku", "notes"])
                continue
            if pl is None:
                pl = PurchaseOrderLine(purchase_order=po, external_line_id=x["line_id"])
            if Decimal(x["qty"] or 0) < pl.qty_received:
                continue
            pl.qty_ordered = Decimal(x["qty"] or 0)
            pl.unit_price = to_decimal(x["unit_price"])
            pl.currency, pl.description, pl.notes = currency, x["description"], x["notes"]
            pl.external_sku = x["_mouser"][:100]
            pl.save()
        total = to_decimal(d.get("merchandise")) or to_decimal(d.get("total"))
        notes = (f"Mouser · Web {item.get('web') or '—'} · Sales Order {item.get('sales') or '—'} · "
                 f"стан: {d.get('status') or item.get('status') or '—'}")
        if d.get("shipping"):
            notes += f" · доставка: {d['shipping']}"
        upd = {"total_price": total.quantize(Decimal("0.01")) if total is not None else po.total_price,
               "ordered_skus": ordered_text(po.ordered_skus, [x["_mpn"] or x["_mouser"] for x in lines
                                                              if not x["sku"]])}
        if not po.notes or po.notes.startswith(("Mouser ·", "🧮")):
            upd["notes"] = notes + ("\n" + po.notes if po.notes.startswith("🧮") else "")
        PurchaseOrder.objects.filter(pk=po.pk).update(**upd)
        po.refresh_from_db()
        purchases.refresh_status(po)
        if cancelled and po.status != PurchaseOrder.Status.CANCELLED:
            purchases.cancel(po, "скасовано в Mouser")
    _parcels(po, d)
    _link_estimates(po, lines)
    return po, created, warnings


def _parcels(po, d):
    """Трек-номери замовлення → вхідні посилки «📥 До нас» (уже є з тим номером — лише прив'язка не змінюється)."""
    from shipping.services import incoming
    for t in d.get("tracking") or []:
        number = t.get("number")
        if not number:
            continue
        try:
            incoming.create(number, purchase_order=po, sender_company=po.supplier.name if po.supplier_id else "Mouser",
                            sender_country="US", reference=po.code or "", notes="Mouser — трек-номер з API")
        except incoming.Duplicate:
            continue
        except Exception as e:  # noqa: BLE001 — немає перевізника тощо: закупівля важливіша
            logger.info("mouser parcel %s: %s", number, e)
            if not po.tracking_number:
                type(po).objects.filter(pk=po.pk).update(tracking_number=number[:255])


def _link_estimates(po, lines):
    """Оцінки BOM, чиї позиції в цьому замовленні (Customer PN «B<оцінка>-…»), — закупівля в оцінці."""
    from suppliers.models import BomEstimate
    from suppliers.services.mouser_cart import CPN_RE
    ids = {int(m.group(1)) for m in (CPN_RE.match(x.get("_cpn") or "") for x in lines) if m}
    if ids:
        BomEstimate.objects.filter(purchase_order__isnull=True, pk__in=ids).update(purchase_order=po)


def sync(days=None, user=None, client=None, only=None) -> dict:
    """Усі замовлення за період (only — лише ці номери Web / Sales) → закупівлі."""
    client = client or Client()
    rows = history(days=days, client=client, fresh=True)
    out = {"created": 0, "updated": 0, "skipped": 0, "errors": 0, "messages": [], "pos": []}
    wanted = {str(x).strip() for x in (only or []) if str(x).strip()}
    for r in rows:
        if wanted and r.get("web") not in wanted and r.get("sales") not in wanted:
            continue
        try:
            po, created, _w = import_order(r, user=user, client=client)
        except MouserError as e:
            out["errors"] += 1
            out["messages"].append(f"{r.get('web') or r.get('sales')}: {e}")
            if e.code in ("bad_key", "no_key", "rate_limited"):
                break
            continue
        except Exception as e:  # noqa: BLE001
            logger.warning("mouser import %s failed", r, exc_info=True)
            out["errors"] += 1
            out["messages"].append(f"{r.get('web') or r.get('sales')}: {type(e).__name__}")
            continue
        out["created" if created else "updated"] += 1
        out["pos"].append(po.pk)
    out["text"] = (f"Замовлень Mouser: {len(rows)} · нових закупівель {out['created']} · оновлено {out['updated']}"
                   + (f" · помилок {out['errors']}" if out["errors"] else ""))
    return out


def due(now=None) -> bool:
    from suppliers.models import MouserSettings
    cfg = MouserSettings.get()
    if not cfg.orders_auto or not cfg.order_key:
        return False
    now = now or timezone.now()
    last = cfg.orders_synced_at
    return last is None or now - last >= datetime.timedelta(hours=max(1, cfg.orders_interval_hours or 6))


def auto(force=False) -> dict | None:
    from suppliers.models import MouserSettings
    if not force and not due():
        return None
    now = timezone.now()
    # бронь: другий процес cron у ту саму хвилину не забирає вдруге
    q = MouserSettings.objects.filter(pk=1)
    if not force:
        q = q.filter(Q(orders_synced_at__isnull=True) | Q(orders_synced_at__lt=now - datetime.timedelta(minutes=30)))
    if not q.update(orders_synced_at=now):
        return None
    try:
        out = sync()
        text = out["text"]
    except MouserError as e:
        out, text = {"errors": 1}, f"⚠️ {e}"
    MouserSettings.objects.filter(pk=1).update(orders_result=f"{timezone.localtime(now):%d.%m.%Y %H:%M} · {text}"[:500])
    return out
