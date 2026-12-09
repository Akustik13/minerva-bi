"""Пароль бухгалтерії на весь розділ: /admin/accounting/…, /accounting/…, панель праворуч для моделей бухгалтерії.

Діє, коли пароль задано (⚙️ Налаштування підтверджень оплат). Не введено або минуло «без дій» — сторінка
пароля (GET) або 403 JSON (інші запити). Перевірка прав і модулів — як завжди, окремо (цей шар лише додається).
"""
from urllib.parse import quote

from django.http import JsonResponse
from django.shortcuts import redirect

PREFIXES = ("/admin/accounting/", "/accounting/", "/core/panel/accounting.")
OPEN = ("/accounting/gate/",)


def protected(path: str) -> bool:
    return path.startswith(PREFIXES) and not path.startswith(OPEN)


class AccountingGateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if protected(request.path) and getattr(request, "user", None) is not None \
                and request.user.is_authenticated:
            from . import vault
            if vault.gate_required() and not vault.gate_ok(request):
                if request.method == "GET" and not request.headers.get("x-requested-with") \
                        and "application/json" not in request.headers.get("accept", ""):
                    return redirect(f"/accounting/gate/?next={quote(request.get_full_path())}")
                return JsonResponse({"ok": False, "error": "accounting_locked",
                                     "message": "Бухгалтерія закрита: введіть пароль бухгалтерії."}, status=403)
        return self.get_response(request)
