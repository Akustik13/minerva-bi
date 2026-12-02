"""📍 Мітка складу в шаблонах: {% load location_tags %} {{ loc|loc_badge }} (склад або його код), {{ loc|loc_icon }}."""
from django import template

from inventory import location_look

register = template.Library()


@register.filter
def loc_badge(value, name=""):
    """Склад (Location) або код складу → мітка «🟩 PCB» кольором складу; name="1" — з назвою."""
    if value is None or value == "":
        return "—"
    if isinstance(value, str):
        return location_look.badge_code(value, name=bool(name))
    return location_look.badge(value, name=bool(name))


@register.filter
def loc_icon(value):
    """Значок складу (свій або типу) — для <option>, де кольору немає."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return (location_look.info().get(value) or {}).get("icon", "")
    return location_look.look(value)[0]
