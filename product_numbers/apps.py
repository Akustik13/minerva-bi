from django.apps import AppConfig


class ProductNumbersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "product_numbers"
    verbose_name = "🔢 Номери продукції"

    def ready(self):
        from django.db.models.signals import post_migrate
        post_migrate.connect(_seed, sender=self)


def _seed(sender, **kwargs):
    """Порожні довідники типів і частот → стандартні (як у таблиці Online_Product_Catalogue)."""
    from .defaults import ensure
    try:
        ensure()
    except Exception:  # noqa: BLE001 — migrate не зупиняється через довідники
        import logging
        logging.getLogger(__name__).exception("product numbers: default dictionaries")
