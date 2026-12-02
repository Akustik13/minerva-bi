"""🧾 Де вже працювали з постачальником — коротко й посиланнями: закупівлі (PO), запити пропозицій (RFQ), проєкти.

Картка візитки (`SupplierCardMixin.card_review_view`): для прив'язаного постачальника і для кожного схожого
(«✅ Схоже, цей постачальник уже є в базі») — щоб одразу видно було, хто це для нас. Лише читання бази.

  summary(supplier, user) → {pos, pos_total, rfqs, rfqs_total, projects, card_url, empty}:
    pos   — останні PO_MAX закупівель: номер, дата, стан, що (товари), сума; посилання — лише з правом бачити закупівлі;
    rfqs  — останні RFQ_MAX запитів: номер, що питали, стан відповіді, 🏆 вибрали; посилання — з правом бачити запити;
    projects — проєкти цих закупівель (підтверджені зв'язки) і запитів; посилання — з правом бачити проєкти;
    card_url — картка постачальника (там усе: огляд закупівель, усі запити).
"""
from django.urls import reverse

PO_MAX = 5
RFQ_MAX = 5
PROJECTS_MAX = 5
WHAT_MAX = 2                 # товарів у рядку закупівлі, решта — «+N»
PO_STATES = {"draft": "чернетка", "ordered": "замовлено", "partial": "частково отримано", "received": "отримано",
             "cancelled": "скасовано"}


def _money(amount, currency) -> str:
    from suppliers.services.rfq_compare import money
    return f"{money(amount)} {currency or ''}".strip() if amount is not None else ""


def _what(po) -> str:
    names = []
    for ln in po.lines.all():
        name = (ln.product.sku if ln.product_id else "") or (ln.description or "").strip()[:40]
        if name and name not in names:
            names.append(name)
    return ", ".join(names[:WHAT_MAX]) + (f" +{len(names) - WHAT_MAX}" if len(names) > WHAT_MAX else "")


def _po_sum(po):
    if po.total_price is not None:
        return po.total_price
    lines = [ln for ln in po.lines.all() if ln.unit_price is not None and ln.qty_ordered]
    return sum((ln.unit_price * ln.qty_ordered for ln in lines), 0) if lines else None


def summary(supplier, user) -> dict:
    from django.apps import apps
    from inventory.models import PurchaseOrder
    from suppliers.models import SupplierRequestRecipient as R
    from suppliers.services import stages
    can_po = user.has_perm("inventory.view_purchaseorder")
    can_rfq = user.has_perm("suppliers.view_supplierrequest")
    can_pj = apps.is_installed("projects") and user.has_perm("projects.view_project")
    po_qs = PurchaseOrder.objects.filter(supplier=supplier).exclude(status=PurchaseOrder.Status.CANCELLED)
    pos = list(po_qs.prefetch_related("lines__product").order_by("-order_date", "-pk")[:PO_MAX])
    rq_qs = R.objects.filter(supplier=supplier).exclude(state=R.PLANNED)
    rqs = list(rq_qs.select_related("request").order_by("-sent_at", "-pk")[:RFQ_MAX])
    projects, seen = [], set()
    if apps.is_installed("projects"):
        from projects.models import Project, ProjectLink
        pids = list(ProjectLink.objects.filter(purchase_order__supplier=supplier, status=ProjectLink.CONFIRMED)
                    .values_list("project_id", flat=True))
        pids += [x for x in rq_qs.exclude(request__project=None).values_list("request__project_id", flat=True)]
        for p in Project.objects.filter(pk__in=set(pids)).order_by("-pk")[:PROJECTS_MAX]:
            if p.pk not in seen:
                seen.add(p.pk)
                projects.append({"code": p.code, "name": p.name,
                                 "url": reverse("admin:projects_project_change", args=[p.pk]) if can_pj else ""})
    out = {
        "pos": [{"code": po.code or f"#{po.pk}", "date": po.order_date,
                 "state": PO_STATES.get(po.status, po.status), "what": _what(po),
                 "sum": _money(_po_sum(po), po.currency),
                 "url": reverse("admin:inventory_purchaseorder_change", args=[po.pk]) if can_po else ""}
                for po in pos],
        "pos_total": po_qs.count(),
        "rfqs": [{"code": r.request.code, "title": r.request.title, "state": r.get_state_display(),
                  "chosen": r.chosen, "date": r.sent_at,
                  "url": reverse("admin:suppliers_supplierrequest_work", args=[r.request_id]) if can_rfq else ""}
                 for r in rqs],
        "rfqs_total": rq_qs.count(),
        "projects": projects,
        "card_url": reverse("admin:inventory_supplier_change", args=[supplier.pk]),
        "stage": stages.info(supplier),         # 🚦 етап, чому, як рухався (suppliers/services/stages.py)
    }
    out["empty"] = not (out["pos_total"] or out["rfqs_total"] or projects)
    return out
