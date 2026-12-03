"""🔧 Зібрати виріб «Збирається заздалегідь» (LNA = плата + чіп + корпус): сторінка …/product/<pk>/assemble/.

Логіка — лише inventory/services/assembly.py. GET — що забере збірка (?qty=), історія збірок, компоненти, які
списали продажі; POST: action=assemble (право додавати рухи складу), undo / return (право видаляти рухи)."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from .models import Location, Product
from .services import assembly

TEMPLATE = "admin/inventory/product/assemble.html"


def _next(request):
    """Куди повернутись після збірки: лише сторінка адмінки цієї Minerva (картка замовлення)."""
    url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    return url if url.startswith("/admin/") and not url.startswith("//") and "\\" not in url else ""


def _qty(raw, default):
    try:
        q = Decimal(str(raw).replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return default
    return q if q > 0 else default


def assemble_view(ma, request, pk):
    product = get_object_or_404(Product, pk=pk)
    if not ma.has_view_or_change_permission(request, product):
        raise PermissionDenied
    user = request.user
    can_build = user.has_perm("inventory.add_inventorytransaction")
    can_fix = user.has_perm("inventory.delete_inventorytransaction")
    url = reverse("admin:inventory_product_assemble", args=[product.pk])
    nxt = _next(request)
    back = f"{url}?next={nxt}" if nxt else url

    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action == "assemble":
            if not can_build:
                raise PermissionDenied
            raw = (request.POST.get("location") or "").strip()
            loc = Location.objects.filter(pk=raw, is_active=True).first() if raw.isdigit() else None
            try:
                res = assembly.assemble(product, (request.POST.get("qty") or "").replace(",", "."),
                                        location=loc, user=user, note=request.POST.get("note") or "")
            except assembly.AssemblyError as e:
                messages.error(request, f"🔧 {e}")
                return redirect(f"{url}?qty={request.POST.get('qty') or ''}" + (f"&next={nxt}" if nxt else ""))
            used = ", ".join(f"{r['product'].sku} −{assembly._num(r['need'])}" for r in res["rows"])
            messages.success(request, f"🔧 Зібрано {product.sku} × {assembly._num(res['qty'])} → "
                                      f"{res['location'].code}. Компоненти: {used}.")
            return redirect(nxt or url)
        if action == "undo":
            if not can_fix:
                raise PermissionDenied
            try:
                res = assembly.undo(product, request.POST.get("key") or "", user=user)
            except assembly.AssemblyError as e:
                messages.error(request, f"↩ {e}")
            else:
                messages.success(request, f"↩ Збірку {product.sku} × {assembly._num(res['qty'])} скасовано — "
                                          f"компоненти повернуто на склад.")
            return redirect(back)
        if action == "return":
            if not can_fix:
                raise PermissionDenied
            try:
                done = assembly.return_moves(product, request.POST.getlist("tx"), user=user)
            except assembly.AssemblyError as e:
                messages.error(request, f"↩ {e}")
            else:
                if not done:
                    messages.warning(request, "Нічого не вибрано.")
                for order, comps in done:
                    num = order.order_number if order is not None else "?"
                    messages.success(request, f"↩ {num}: повернуто на склад "
                                              + ", ".join(f"{sku} {assembly._num(n)}" for sku, n in comps))
            return redirect(back)
        return redirect(back)

    is_asm = assembly.is_assembled(product)
    st = assembly.state(product) if is_asm else None
    default_qty = st["build"] if st and st["build"] > 0 else Decimal("1")
    qty = _qty(request.GET.get("qty"), default_qty)
    plan = assembly.plan(product, qty) if is_asm else None
    locs = assembly.target_locations(product)
    default_loc = assembly.default_location(product) if is_asm else None
    ctx = {
        **ma.admin_site.each_context(request),
        "title": f"🔧 Зібрати: {product.sku}",
        "opts": Product._meta, "original": product, "product": product,
        "is_asm": is_asm, "state": st, "bar": assembly.product_bar(product, st) if is_asm else "",
        "qty": qty, "qty_text": assembly._num(qty), "plan": plan,
        "rows": [{**r, "per_t": assembly._num(r["per"]), "need_t": assembly._num(r["need"]),
                  "on_hand_t": assembly._num(r["on_hand"]), "available_t": assembly._num(r["available"]),
                  "after_t": assembly._num(r["after"]), "short": r["need"] > max(r["available"], Decimal("0"))}
                 for r in (plan or {}).get("rows", [])],
        "capacity_t": assembly._num(plan["capacity"]) if plan else "0",
        "locations": locs, "default_loc": default_loc,
        "history": [{**h, "qty_t": assembly._num(h["qty"]),
                     "comps_t": ", ".join(f"{sku} {assembly._num(n)}" for sku, n in h["comps"])}
                    for h in assembly.history(product)] if is_asm else [],
        "sold": [{**m, "qty_t": assembly._num(m["qty"])} for m in assembly.sold_moves(product)],
        "can_build": can_build, "can_fix": can_fix, "next": nxt,
        "card_url": reverse("admin:inventory_product_change", args=[product.pk]),
        "url": url,
    }
    return TemplateResponse(request, TEMPLATE, ctx)
