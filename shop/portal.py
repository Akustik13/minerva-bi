"""🏪 Портал магазину на сайті (sevskiy.de/marketplace) — як портал продавця DigiKey: замовлення (нові, до відправки,
не оплачені, відправлені…), покупці, оплати, товари, огляд. Крок 1 — лише читання з Minerva.

Хто: команда магазину — «👥 Доступ до адмінки сайту» (ShopStaff) з правом `orders.view` (усі ролі), вхід логіном і
паролем Minerva на сайті (`site_admin.staff_login(..., portal=True)`). Що бачить — ще й за правами Minerva людини:
замовлення й суми — `sales.view_salesorder`, покупці — `shop.view_shopcustomer`, товари — `shop.view_shoplisting`.

Як: вхід видає `portal_token` — підписаний Minerva (django.core.signing, сіль SALT) {staff, shop}, дійсний
TOKEN_HOURS; сайт тримає його лише в сесії свого порталу й надсилає заголовком X-Staff-Token разом зі своїм ключем
(ключ, прив'язаний до магазину). Без входу співробітника ключ сайту цих даних не отримає; доступ знято в Minerva
(ShopStaff вимкнено, людину деактивовано, роль без права) — токен одразу перестає діяти. API — api/shop_portal.py,
дані — shop/customer_data.py.
"""
from __future__ import annotations

from django.core import signing

SALT = "shop-portal-v1"
TOKEN_HOURS = 8
PERM = "orders.view"
RIGHTS = {"orders": "sales.view_salesorder", "customers": "shop.view_shopcustomer",
          "products": "shop.view_shoplisting"}
RECENT = 8


class PortalError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def can_portal(staff) -> bool:
    return bool(staff is not None and staff.is_active and PERM in staff.permissions)


def issue(staff) -> str:
    return signing.dumps({"s": staff.pk, "h": staff.shop_id}, salt=SALT, compress=True)


def staff_for(shop, token):
    """ShopStaff за токеном порталу цього магазину — або PortalError 401 / 403."""
    from .models import ShopStaff
    token = str(token or "").strip()
    if not token:
        raise PortalError(401, "login", "Увійдіть у портал магазину.")
    try:
        data = signing.loads(token, salt=SALT, max_age=TOKEN_HOURS * 3600)
    except signing.SignatureExpired:
        raise PortalError(401, "expired", "Сесія порталу закінчилась — увійдіть знову.")
    except signing.BadSignature:
        raise PortalError(401, "login", "Увійдіть у портал магазину.")
    if not isinstance(data, dict) or data.get("h") != shop.pk:
        raise PortalError(401, "login", "Увійдіть у портал магазину.")
    staff = ShopStaff.objects.select_related("user").filter(pk=data.get("s"), shop=shop).first()
    if staff is None or not staff.user.is_active or not can_portal(staff):
        raise PortalError(403, "no_access", "Доступ до порталу магазину знято в Minerva.")
    return staff


def rights(staff) -> dict:
    user = staff.user
    return {name: bool(user.has_perm(perm)) for name, perm in RIGHTS.items()}


def need(staff, what: str) -> dict:
    r = rights(staff)
    if not r.get(what):
        raise PortalError(403, "forbidden", "У Minerva немає права це бачити.")
    return r


def me(staff) -> dict:
    user = staff.user
    return {"username": user.get_username(), "name": user.get_full_name() or user.get_username(),
            "role": staff.role, "role_label": staff.get_role_display(), "rights": rights(staff)}


def summary(shop, staff) -> dict:
    """Перша сторінка порталу: хто, вкладки замовлень з лічильниками, останні замовлення, огляд за 30 днів."""
    from . import customer_data as data
    from . import intake
    r = rights(staff)
    out = {"me": me(staff), "shop": {"code": shop.slug, "name": shop.name, "currency": shop.currency,
                                     "test": shop.is_test, "accounts_enabled": shop.accounts_enabled},
           "groups": [], "recent": [], "stats": None,
           "intake": {"mode": shop.intake_mode, "ship": shop.intake_ship, "hours": shop.intake_hours,
                      "can_act": intake.can_edit(staff), "can_settings": intake.can_settings(staff),
                      "overdue": 0}}
    if r["orders"]:
        counts = data.group_counts(data.orders(shop))
        out["groups"] = [{"key": g, "label": label, "count": counts.get(g, 0)} for g, label in data.GROUPS]
        out["intake"]["overdue"] = data.orders(shop).filter(intake.overdue_q(shop)).count()
        out["recent"] = [dict(data.order_row(o), waiting=intake.waiting(o, shop), products=data.order_items(o))
                         for o in data.orders(shop)[:RECENT]]
    if r["orders"] or r["customers"]:
        out["stats"] = data.stats(shop, 30, people=r["customers"], money=r["orders"])
    from . import portal_products as pp
    if pp.can_see(staff):                       # ⬆️ публікація товарів: скільки чекає перевірки (меню порталу)
        from .models import ShopProductRequest as R
        out["publish"] = dict(pp.overview(shop, staff),
                              pending=R.objects.filter(shop=shop, status=R.PENDING).count())
    return out
