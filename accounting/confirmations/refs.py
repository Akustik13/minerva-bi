"""Номери замовлень і рахунків Minerva в призначенні платежу → посилання (лише тим, хто має право бачити)."""
from __future__ import annotations

import re

ORDER_RE = re.compile(r"(?<![A-Z0-9-])(?:PO-\d+-\d+|WS-\d{6}-[0-9A-F]{20}|AN-\d{6}-[0-9A-F]{20})(?![A-Z0-9-])",
                      re.I)
INVOICE_RE = re.compile(r"(?<![A-Z0-9-])[A-Z]{2,10}-\d{4}-\d{3,6}(?![A-Z0-9-])", re.I)


def find(text: str) -> list[str]:
    text = str(text or "")
    found = {m.upper() for m in ORDER_RE.findall(text)}
    found |= {m.upper() for m in INVOICE_RE.findall(text)}
    return sorted(found)


def links(entries, user) -> dict:
    """{номер: (підпис, адреса)} — замовлення (номер або номер сайту) і рахунки-фактури Minerva."""
    wanted = {r for e in entries for r in e.refs}
    if not wanted:
        return {}
    out = {}
    if user.has_perm("sales.view_salesorder"):
        from sales.models import SalesOrder
        for pk, number in SalesOrder.objects.filter(order_number__in=wanted).values_list("pk", "order_number"):
            out[str(number).upper()] = (f"🧾 {number}", f"/admin/sales/salesorder/{pk}/change/")
        try:
            from shop.models import ShopOrder
            for ref, pk, number in ShopOrder.objects.filter(site_ref__in=wanted).values_list(
                    "site_ref", "order_id", "order__order_number"):
                if pk and str(ref).upper() not in out:
                    out[str(ref).upper()] = (f"🧾 {number}", f"/admin/sales/salesorder/{pk}/change/")
        except Exception:  # noqa: BLE001 — без магазину лише замовлення
            pass
    if user.has_perm("accounting.view_invoice"):
        from accounting.models import Invoice
        for pk, number in Invoice.objects.filter(number__in=wanted).values_list("pk", "number"):
            out[str(number).upper()] = (f"📄 {number}", f"/admin/accounting/invoice/{pk}/change/")
    return out
