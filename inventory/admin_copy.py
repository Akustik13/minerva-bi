"""📋 Копіювати товар — сторінка `/admin/inventory/product/<pk>/copy/` (дія списку й кнопка в картці).

Логіка — inventory/services/product_copy.py. Право — додавати товари (has_add_permission) і бачити оригінал.
"""
import re

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from .models import Product
from .services import product_copy


def copy_view(ma, request, pk):
    src = get_object_or_404(Product, pk=pk)
    if not ma.has_view_or_change_permission(request, src) or not ma.has_add_permission(request):
        raise PermissionDenied
    form = {"sku": "", "name": src.name, "groups": list(product_copy.GROUP_KEYS)}
    if request.method == "POST":
        form = {"sku": request.POST.get("sku") or "", "name": request.POST.get("name") or "",
                "groups": [g for g in request.POST.getlist("groups") if g in product_copy.GROUP_KEYS]}
        try:
            new, done = product_copy.copy_product(src, form["sku"], name=form["name"], groups=form["groups"],
                                                  user=request.user)
        except product_copy.ProductCopyError as e:
            messages.error(request, str(e))
        else:
            labels = {k: re.split(r":| \(", label)[0] for k, label, _f in product_copy.GROUPS}
            what = ", ".join(labels[g] for g in form["groups"]) or "лише артикул і назву"
            ma.log_addition(request, new, f"📋 Скопійовано з {src.sku} ({what})")
            messages.success(request, f"📋 Створено {new.sku} — копію {src.sku} ({what})."
                                      + (f" {'; '.join(done)}." if done else ""))
            return redirect(reverse("admin:inventory_product_change", args=[new.pk]))
    ctx = {
        **ma.admin_site.each_context(request),
        "title": f"📋 Копіювати {src.sku}",
        "opts": Product._meta, "original": src, "src": src, "form": form,
        "groups": [{"key": k, "label": label, "on": k in form["groups"]} for k, label, _f in product_copy.GROUPS],
        "not_copied": product_copy.NOT_COPIED,
        "card_url": reverse("admin:inventory_product_change", args=[src.pk]),
    }
    return TemplateResponse(request, "admin/inventory/product/copy.html", ctx)
