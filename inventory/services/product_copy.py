"""📋 Копіювати товар: новий товар з картки іншого — для варіантів (кабель іншої довжини, антена з іншим роз'ємом).

Що копіюється — групами (GROUPS, людина знімає зайві галочки); новий товар завжди активний і з життєвим циклом
за замовчуванням. Не копіюється (NOT_COPIED): короткий артикул, залишок і рухи складу, історія цін, позиції в
інтернет-магазинах, лістинг DigiKey, аліаси, тексти етикеток, прив'язки JLCPCB, проєкти й завдання — новий товар
починає з нуля, щоб на сайті й DigiKey не з'явилось двох однакових пропозицій.
Сторінка — inventory/admin_copy.py.
"""
import os

from django.core.files.base import ContentFile
from django.db import transaction

from inventory.models import Product, ProductAlias, ProductComponent

# (ключ, назва для людини, поля товару)
GROUPS = (
    ("main", "Основне: категорія, тип, BOM-тип, одиниця, виробник, назва для експорту, примітки, точка дозамовлення, "
             "строк поставки",
     ("name_export", "category", "kind", "bom_type", "unit_type", "manufacturer", "notes", "reorder_point",
      "lead_time_days")),
    ("prices", "Ціни: закупівля, продаж, базові ціни зі ступенями, мінімальна партія для магазину",
     ("purchase_price", "sale_price", "shop_min_qty", "shop_qty_step", "shop_qty_choices")),
    ("params", "Технічні параметри (пошук за параметрами, етикетки)", ("tech_attributes",)),
    ("customs", "Митне: HS-код, країна виробника, вага нетто",
     ("hs_code", "country_of_origin", "net_weight_g", "net_weight_source", "net_weight_note", "net_weight_checked_at")),
    ("media", "Фото й даташит: посилання, ключі спільних файлів і самі файли (копією)",
     ("datasheet_url", "image_url", "image_key", "datasheet_key")),
    ("bom", "BOM: компоненти, кількість на виріб, 🔁 заміни", ()),
    ("packaging", "Рекомендована упаковка", ()),
)
GROUP_KEYS = tuple(g[0] for g in GROUPS)
NOT_COPIED = ("короткий артикул", "залишок і рухи складу", "історія цін", "позиції в інтернет-магазинах",
              "лістинг DigiKey", "аліаси", "тексти етикеток", "JLCPCB", "проєкти й завдання")


class ProductCopyError(Exception):
    pass


def check_sku(sku):
    """Новий артикул: не порожній, такого товару чи аліаса ще немає. → очищений артикул або ProductCopyError."""
    sku = " ".join((sku or "").split())
    if not sku:
        raise ProductCopyError("Вкажіть новий артикул.")
    if len(sku) > Product._meta.get_field("sku").max_length:
        raise ProductCopyError("Задовгий артикул.")
    if Product.objects.filter(sku__iexact=sku).exists():
        raise ProductCopyError(f"Товар з артикулом «{sku}» уже є.")
    if ProductAlias.objects.filter(alias__iexact=sku).exists():
        raise ProductCopyError(f"«{sku}» — уже аліас іншого товару.")
    return sku


def _copy_file(field_file, new_sku):
    """Копія файлу (фото, даташит) під новим іменем — щоб картки не ділили один файл. None — файлу немає."""
    if not field_file:
        return None
    try:
        field_file.open("rb")
        try:
            data = field_file.read()
        finally:
            field_file.close()
    except (OSError, ValueError):
        return None
    base, ext = os.path.splitext(os.path.basename(field_file.name))
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in new_sku)[:80] or "copy"
    return ContentFile(data, name=f"{safe}{ext.lower()}")


def copy_product(src, sku, *, name=None, groups=GROUP_KEYS, user=None):
    """Новий товар з картки src: артикул sku (check_sku), назва name (None — як у src), groups — що копіювати.
    → (новий товар, [що зроблено]). Усе в одній транзакції."""
    sku = check_sku(sku)
    groups = [g for g in GROUP_KEYS if g in set(groups)]
    done = []
    with transaction.atomic():
        values = {"sku": sku, "name": (src.name if name is None else " ".join(name.split()))[:255]}
        for key, _label, fields in GROUPS:
            if key in groups:
                values.update({f: getattr(src, f) for f in fields})
        new = Product.objects.create(**values)
        if "prices" in groups and src.base_prices:
            from inventory.services.base_prices import set_base_prices
            set_base_prices(new, src.base_prices, source="manual", user=user, currency=src.base_price_currency,
                            source_label=f"Скопійовано з {src.sku}", note=f"📋 Скопійовано з {src.sku}")
        if "media" in groups:
            for field, note in (("image", "файл фото скопійовано"), ("datasheet_file", "файл даташита скопійовано")):
                copy = _copy_file(getattr(src, field), sku)
                if copy is not None:
                    getattr(new, field).save(copy.name, copy, save=False)
                    done.append(note)
            new.save()
        if "bom" in groups:
            rows = [ProductComponent(parent=new, component_id=pc.component_id, qty_per=pc.qty_per,
                                     optional=pc.optional, note=pc.note, alt_group=pc.alt_group,
                                     alt_order=pc.alt_order)
                    for pc in ProductComponent.objects.filter(parent=src).order_by("alt_order", "pk")]
            ProductComponent.objects.bulk_create(rows)
            if rows:
                done.append(f"BOM: {len(rows)} компонент(ів)")
        if "packaging" in groups:
            try:
                from shipping.models import ProductPackaging
            except ImportError:            # без доставки — без упаковки
                ProductPackaging = None
            if ProductPackaging is not None:
                rows = [ProductPackaging(product=new, packaging_id=pp.packaging_id, qty_per_box=pp.qty_per_box,
                                         estimated_weight_g=pp.estimated_weight_g, is_default=pp.is_default,
                                         notes=pp.notes)
                        for pp in ProductPackaging.objects.filter(product=src)]
                ProductPackaging.objects.bulk_create(rows)
                if rows:
                    done.append(f"упаковка: {len(rows)}")
    return new, done
