"""🖼 Мініатюра фото товару в шаблонах: {% load product_thumbs %} {% product_thumb line.product %}.

Маленьке фото (кеш inventory/thumbs.py) — посилання на повне фото; data-big — повне фото, його показує
більшим при наведенні JS сторінки (картки замовлень: `svThumb` у salesorder_changelist.html). Фото немає — ''.
"""
from django import template
from django.utils.html import format_html

from inventory import thumbs

register = template.Library()


@register.simple_tag
def product_thumb(product, size=34):
    if product is None or not getattr(product, "pk", None):
        return ""
    small = thumbs.thumb_url(product)
    if not small:
        return ""
    big = thumbs.image_href(product) or small
    return format_html(
        '<a class="sv-thumb" href="{}" target="_blank" rel="noopener" data-big="{}" data-small="{}" '
        'aria-label="Фото товару {}" onclick="event.stopPropagation()">'
        '<img src="{}" alt="" loading="lazy" width="{}" height="{}" '
        'onerror="this.parentNode.remove()"></a>',
        big, big, small, product.sku, small, int(size), int(size))
