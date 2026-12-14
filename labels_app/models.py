from django.db import models


class LabelText(models.Model):
    """Тексти етикетки для артикула (антена, фільтр, інший товар), які людина підтвердила у вікні перевірки
    (labels_app/product_label.py).

    Ключ — артикул на етикетці (з рядка замовлення): Supplier SKU DigiKey може відрізнятись від артикула товару.
    Поки запису немає — тексти беруться автоматично: склад → DigiKey → старий .dymo файл.
    `seen` — що давали джерела під час перевірки: змінилось → вікно перевірки знову."""

    sku = models.CharField("Артикул на етикетці", max_length=128, unique=True)
    product = models.ForeignKey(
        "inventory.Product", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="label_texts", verbose_name="Товар",
    )
    description = models.CharField("Опис", max_length=200, blank=True, default="")
    frequency = models.CharField("Частота", max_length=120, blank=True, default="")
    connector = models.CharField("Роз'єм", max_length=120, blank=True, default="")
    digikey_pn = models.CharField("Digi-Key P/N", max_length=80, blank=True, default="")
    seen = models.JSONField("Автоматичні значення під час перевірки", default=dict, blank=True)
    checked_at = models.DateTimeField("Перевірено", null=True, blank=True)
    checked_by = models.CharField("Хто перевірив", max_length=150, blank=True, default="")

    class Meta:
        verbose_name = "Тексти етикетки"
        verbose_name_plural = "Тексти етикеток"

    def __str__(self):
        return f"{self.sku}: {self.description}"


class LabelField(models.Model):
    """Своє поле на етикетці товару з шаблону (labels_app/product_label.py): рядок «Назва: значення» над Copyright.

    Для кого: артикул (усі його етикетки), артикул лише в замовленнях клієнта, або всі етикетки товарів клієнта
    (артикул порожній). Значення може мати {order}, {order_date}, {customer}, {date}, {qty}, {pn}."""

    class Place(models.TextChoices):
        START = "start", "↑ першим рядком"
        END = "end", "↓ перед Copyright"

    sku = models.CharField("Артикул на етикетці", max_length=128, blank=True, default="", db_index=True,
                           help_text="Порожньо — на етикетках усіх товарів клієнта.")
    customer = models.ForeignKey(
        "crm.Customer", on_delete=models.CASCADE, null=True, blank=True,
        related_name="label_fields", verbose_name="Лише для клієнта",
    )
    name = models.CharField("Назва", max_length=60, blank=True, default="",
                            help_text="Перед значенням: «Customer P/N: …». Порожньо — лише значення.")
    value = models.CharField("Значення", max_length=200)
    place = models.CharField("Де", max_length=8, choices=Place.choices, default=Place.END)
    position = models.PositiveSmallIntegerField("Порядок", default=0)
    created_by = models.CharField("Хто додав", max_length=150, blank=True, default="")
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Своє поле етикетки"
        verbose_name_plural = "Свої поля етикеток"
        ordering = ("place", "position", "pk")
        constraints = [
            models.CheckConstraint(condition=~models.Q(sku="") | models.Q(customer__isnull=False),
                                   name="labelfield_sku_or_customer"),
        ]

    def __str__(self):
        return f"{self.sku or '*'}: {self.name + ': ' if self.name else ''}{self.value}"
