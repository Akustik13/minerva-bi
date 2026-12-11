"""Фільтри сторінок «💳 Підтвердження оплат»."""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def money(value):
    """1 234,56 · −1 234,56 (порожньо — None)."""
    if value is None or value == "":
        return ""
    try:
        q = Decimal(value).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    s = f"{abs(q):,.2f}".replace(",", " ").replace(".", ",")
    return ("−" if q < 0 else "") + s


@register.filter
def absval(value):
    try:
        return abs(value)
    except TypeError:
        return value


@register.filter
def get(mapping, key):
    try:
        return mapping.get(key)
    except AttributeError:
        return None


@register.simple_tag(takes_context=True)
def qs(context, **changes):
    """Поточна адреса з іншими параметрами: {% qs who=name %} → «?p=…&who=…» (порожнє значення — прибрати)."""
    request = context.get("request")
    params = request.GET.copy() if request is not None else None
    if params is None:
        from django.http import QueryDict
        params = QueryDict(mutable=True)
    params.pop("all", None)
    for key, value in changes.items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = str(value)
    text = params.urlencode()
    return "?" + text if text else "?"
