"""🔑 Авторизація Amazon Business для власного застосунку: «Allow» на amazon.de → refresh token у налаштуваннях.

Початок — лише адміністратор Minerva: випадковий state у сесії (STATE_TTL), адреса повернення — та, що вписана
в застосунку (Solution Provider Portal → Edit App → OAuth Redirect URI). Повернення обмінює code лише для тієї
самої людини в тому самому браузері (hmac.compare_digest, одноразово), інакше нічого не змінюється.
"""
from __future__ import annotations

import hmac
import secrets
import time

from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse

from .amazon import client as amz
from .models import AmazonPleoSettings

SESSION_KEY = "amazon_business_oauth"
STATE_TTL = 15 * 60
CALLBACK = "/accounting/amazon/oauth/"


def _admin(request) -> bool:
    from core.utils import is_minerva_admin
    u = request.user
    return bool(u.is_authenticated and u.is_active and u.is_staff and is_minerva_admin(u))


def redirect_uri(request=None) -> str:
    """Адреса повернення: «Системні налаштування» → домен сайту, інакше адреса, з якої відкрито Minerva."""
    try:
        from config.models import SystemSettings
        ss = SystemSettings.objects.filter(pk=1).first()
        domain = (ss.site_domain or "").strip().lower() if ss else ""
        if domain and not domain.startswith(("localhost", "127.0.0.1")):    # стандартне «localhost:8000» — не задано
            return ss.site_url.rstrip("/") + CALLBACK
    except Exception:  # noqa: BLE001 — немає таблиці / поля — запасний варіант
        pass
    return request.build_absolute_uri(CALLBACK) if request is not None else CALLBACK


def _settings_page():
    return redirect(reverse("admin:accounting_amazonpleosettings_change", args=[1]))


def oauth_start(request):
    if not _admin(request):
        return HttpResponseForbidden("Немає права")
    s = AmazonPleoSettings.get()
    if not (s.amazon_app_id and s.amazon_client_id and s.amazon_client_secret):
        messages.error(request, "Спершу впишіть і збережіть App ID, Client ID і Client Secret застосунку.")
        return _settings_page()
    state = secrets.token_urlsafe(32)
    uri = redirect_uri(request)
    request.session[SESSION_KEY] = {"state": state, "uri": uri, "expires": time.time() + STATE_TTL}
    return redirect(amz.authorize_url(s.amazon_site, s.amazon_app_id, uri, state))


def oauth_callback(request):
    if not _admin(request):
        return HttpResponseForbidden("Немає права")
    saved = request.session.pop(SESSION_KEY, None)
    given = request.GET.get("state") or ""
    if not isinstance(saved, dict) or not saved.get("state"):
        messages.error(request, "Minerva не починала авторизацію Amazon у цьому браузері — натисніть "
                                "«🔑 Авторизувати в Amazon Business» ще раз.")
        return _settings_page()
    if time.time() > float(saved.get("expires") or 0):
        messages.error(request, "Минуло понад 15 хвилин — натисніть «🔑 Авторизувати в Amazon Business» ще раз.")
        return _settings_page()
    if not hmac.compare_digest(str(saved["state"]).encode(), given.encode()):
        messages.error(request, "Відповідь Amazon не належить до цієї авторизації — нічого не змінено.")
        return _settings_page()
    code = request.GET.get("code") or ""
    if not code:
        why = request.GET.get("error_description") or request.GET.get("error") or "немає коду"
        messages.error(request, f"Amazon не дав дозвіл: {why[:200]}")
        return _settings_page()
    s = AmazonPleoSettings.get()
    try:
        token = amz.exchange_code(client_id=s.amazon_client_id, client_secret=s.amazon_client_secret, code=code,
                                  redirect_uri=saved.get("uri") or redirect_uri(request))
    except amz.AmazonError as e:
        messages.error(request, str(e))
        return _settings_page()
    AmazonPleoSettings.objects.filter(pk=1).update(amazon_refresh_token=token)
    messages.success(request, "✓ Amazon Business підключено: refresh token збережено. Натисніть «🔌 Перевірити "
                              "зв’язок», потім увімкніть «Забирати покупки й рахунки».")
    return _settings_page()
