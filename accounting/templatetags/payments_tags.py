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
