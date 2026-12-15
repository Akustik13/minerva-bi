"""REST API номерів продукції (product_numbers/): реєстр, «що це за номер», наступний вільний, підбір і видача.

    GET   /product-numbers/?q=&type=&application=&creator=&status=&customer=&project=  — пошук у реєстрі
    GET   /product-numbers/{номер або id}/   — довідка: розшифровка, записи, товари складу, група (номер може бути
                                               й артикулом: AN220213-01C-175-MHF1 → AN220213)
    PATCH /product-numbers/{id}/             — змінити опис, стан, клієнта, проєкт, файли, примітки
    POST  /product-numbers/                  — ВЗЯТИ наступний вільний номер {type, application, creator,
                                               description, customer, project, status, request} → 201
    GET   /product-numbers/next/?type=&application=&creator= — який номер буде наступним (нічого не бере)
    GET   /product-numbers/dictionaries/     — типи, частоти, розробники, клієнти, стани
    POST  /product-numbers/suggest/          — підбір за описом {text, ai: true} → варіанти з наступними номерами
                                               (нічого не бере; AI — як на сторінці, витрати — бюджет AI)

Права ключа: product_numbers:read / product_numbers:write (лише POST / і PATCH). Ключ сайту магазину — 403.
Логіка — product_numbers/services.py і assist.py (ті самі, що на сторінці «🔢 Номери продукції»).
"""
from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from product_numbers import assist, services
from product_numbers.models import ProductNumber

from .models import APIKey
from .views import _bound_shop

SHOP_DENIED = "ключ сайту магазину не має доступу до номерів продукції"
LIST_MAX = 500
SUGGEST_PER_10_MIN = 30
EDITABLE = ("description", "status", "customer", "project", "modified_on", "hfss_file", "altium_file", "gerber_files",
            "variants", "notes")


def _fail(message, code, http=status.HTTP_400_BAD_REQUEST):
    return Response({"error": code, "message": message}, status=http)


def _person(request):
    """Від чийого імені: людина ключа («Агент — від імені кого» або власник), сесія — сама людина."""
    key = request.auth if isinstance(request.auth, APIKey) else None
    if key is None:
        return request.user if getattr(request.user, "is_authenticated", False) else None
    return key.agent_user or key.owner


def _project(value):
    from projects.models import Project
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return Project.objects.filter(pk=int(value)).first()
    return Project.objects.filter(code__iexact=value.split()[0]).first()


class _Base(APIView):
    resource_scope = "product_numbers"
    queryset = ProductNumber.objects.all()          # сесія адмінки: право product_numbers.view_productnumber
    shop_key_forbidden = True
    shop_denied_text = SHOP_DENIED

    def check_permissions(self, request):
        if _bound_shop(request) is not None:
            self.permission_denied(request, message={"detail": SHOP_DENIED, "code": "shop_key_forbidden"})
        super().check_permissions(request)


class ProductNumbersView(_Base):
    """GET — пошук у реєстрі; POST — взяти наступний вільний номер."""

    def get(self, request):
        p = request.query_params
        project = _project(p.get("project")) if p.get("project") else None
        if p.get("project") and project is None:
            return _fail("Такого проєкту немає (id або код P-…).", "bad_param")
        qs = services.search(p.get("q", ""), type_=p.get("type", ""), application=p.get("application", ""),
                             creator=p.get("creator", ""), status=p.get("status", ""), customer=p.get("customer", ""),
                             project=project)
        try:
            limit = max(1, min(int(p.get("limit") or 100), LIST_MAX))
        except ValueError:
            limit = 100
        total = qs.count()
        return Response({"count": total, "results": [services.info(o) for o in qs.order_by("base", "suffix", "pk")[:limit]]})

    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        project = None
        if d.get("project"):
            project = _project(d.get("project"))
            if project is None:
                return _fail("Такого проєкту немає (id або код P-…).", "bad_param")
        try:
            obj = services.take(d.get("type"), d.get("application"), d.get("creator"),
                                description=d.get("description", ""), customer=d.get("customer") or None,
                                project=project, status=d.get("status", ""), user=_person(request),
                                source=ProductNumber.API, request_text=d.get("request", ""))
        except services.NumberError as e:
            return _fail(str(e), "not_taken")
        return Response(services.info(obj), status=status.HTTP_201_CREATED)


class ProductNumberDetailView(_Base):
    """GET — довідка про номер (або артикул); PATCH /{id}/ — змінити поля запису."""

    def get(self, request, ref):
        if ref.isdigit():
            obj = services._qs().filter(pk=int(ref)).first()
            if obj is None:
                return _fail("Такого запису немає.", "not_found", status.HTTP_404_NOT_FOUND)
            return Response({**services.info(obj, with_products=True), "parts": services.decode(obj.base)["parts"],
                             "group": services.group_info(obj.group, limit=5)})
        data = services.lookup(ref)
        if data.get("kind") != "number":
            return _fail("Це не номер (2 латинські літери + 6 цифр, напр. TB240401).", "bad_number")
        return Response(data)

    def patch(self, request, ref):
        if not ref.isdigit():
            return _fail("Змінювати — за id запису (його дає GET /product-numbers/{номер}/).", "bad_param")
        obj = ProductNumber.objects.filter(pk=int(ref)).first()
        if obj is None:
            return _fail("Такого запису немає.", "not_found", status.HTTP_404_NOT_FOUND)
        d = request.data if isinstance(request.data, dict) else {}
        unknown = sorted(set(d) - set(EDITABLE))
        if unknown:
            return _fail("Ці поля не змінюються: " + ", ".join(unknown) + ". Можна: " + ", ".join(EDITABLE) + ".",
                         "bad_field")
        changed = []
        for field in EDITABLE:
            if field not in d:
                continue
            value = d[field]
            if field == "status":
                value = services.normalize_status(value)
                if not value:
                    return _fail("Невідомий стан — дивіться /product-numbers/dictionaries/.", "bad_status")
            elif field == "customer":
                value = services.resolve_customer(value) if value else None
                if d[field] and value is None:
                    return _fail("Такого клієнта немає в довіднику номерів.", "bad_customer")
            elif field == "project":
                value = _project(value) if value else None
                if d[field] and value is None:
                    return _fail("Такого проєкту немає.", "bad_param")
            elif field == "modified_on":
                from agent.toolsets import parse_date
                value = parse_date(value) if value else None
                if d[field] and value is None:
                    return _fail("Дата — 2026-12-15 або 15.12.2026.", "bad_date")
            else:
                value = str(value or "").strip()
            setattr(obj, field, value)
            changed.append(field)
        if changed and "modified_on" not in changed:
            from django.utils import timezone
            obj.modified_on = timezone.localdate()
        obj.save()
        return Response(services.info(obj))


class ProductNumberNextView(_Base):
    """GET — наступний вільний номер групи (нічого не бере)."""

    def get(self, request):
        p = request.query_params
        try:
            return Response(services.peek(p.get("type"), p.get("application"), p.get("creator")))
        except services.NumberError as e:
            return _fail(str(e), "bad_param")


class ProductNumberDictionariesView(_Base):
    """GET — довідники: типи, частоти, розробники, клієнти, стани."""

    def get(self, request):
        return Response(services.dictionaries(_person(request)))


class ProductNumberSuggestView(_Base):
    """POST — підбір номера за описом (нічого не бере): варіанти з наступними вільними номерами."""
    action_scopes = {"suggest": "read"}
    action = "suggest"

    def post(self, request):
        from core.shared_cache import cache
        d = request.data if isinstance(request.data, dict) else {}
        text = str(d.get("text") or "").strip()
        if not text:
            return _fail("Опишіть виріб у полі text.", "bad_param")
        who = request.auth.pk if isinstance(request.auth, APIKey) else f"u{request.user.pk}"
        key = f"pn-api-suggest:{who}"
        n = (cache.get(key) or 0) + 1
        cache.set(key, n, 600)
        if n > SUGGEST_PER_10_MIN:
            return _fail("Забагато підборів за 10 хвилин.", "rate_limited", status.HTTP_429_TOO_MANY_REQUESTS)
        use_ai = str(d.get("ai", True)).lower() not in ("0", "false", "no")
        data = assist.suggest(text, _person(request), use_ai=use_ai, creator=str(d.get("creator") or ""))
        data.pop("guess", None)
        return Response(data)
