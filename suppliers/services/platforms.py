"""
suppliers/services/platforms.py — де шукати деталі для оцінки BOM: 🟦 Mouser і 🟥 DigiKey.

  CHOICES / NAMES / ICONS — платформи (BomEstimate.platform);
  client(platform)        — клієнт пошуку з тим самим інтерфейсом (search_numbers, search_keyword):
                            suppliers.services.mouser.Client / suppliers.services.digikey_parts.Client;
  ready(platform)         — є ключі пошуку; missing(platform) — що бракує (текст для людини);
  info(platform)          — {key, name, icon, settings_url, site, cart, orders} для сторінок;
  relabel(text, platform) — текст для Mouser → для DigiKey (назви колонок, лист, файли: «Mouser №» → «DigiKey №»,
                            «mouser.de» → сайт DigiKey); для Mouser — як є.

Кошик через API, імпорт замовлень і «Підключення» — лише Mouser (cart / orders = False для DigiKey); файл для сайту —
обидві (suppliers.services.mouser_cart.upload_table — колонки за платформою).
"""
from __future__ import annotations

MOUSER, DIGIKEY = "mouser", "digikey"
CHOICES = [(MOUSER, "Mouser"), (DIGIKEY, "DigiKey")]
NAMES = dict(CHOICES)
ICONS = {MOUSER: "🟦", DIGIKEY: "🟥"}
KEYS = tuple(NAMES)


def clean(value) -> str:
    return value if value in NAMES else MOUSER


def name(platform) -> str:
    return NAMES.get(platform, NAMES[MOUSER])


def client(platform):
    if platform == DIGIKEY:
        from suppliers.services.digikey_parts import Client
        return Client()
    from suppliers.services.mouser import Client
    return Client()


def ready(platform) -> bool:
    if platform == DIGIKEY:
        from suppliers.services.digikey_parts import ready as dk_ready
        return dk_ready()
    from suppliers.models import MouserSettings
    return bool(MouserSettings.get().search_key)


def missing(platform) -> str:
    if ready(platform):
        return ""
    if platform == DIGIKEY:
        return "немає доступу до DigiKey ProductSearch — Client ID і Secret у «Налаштуваннях DigiKey»"
    return "немає ключа Mouser Search API — «🔌 Підключення Mouser»"


def settings_url(platform) -> str:
    from django.urls import reverse
    if platform == DIGIKEY:
        return reverse("admin:bots_digikeyconfig_changelist")
    return reverse("admin:suppliers_mousersettings_changelist")


def site(platform) -> str:
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        s = str(DigiKeyConfig.get().locale_site or "DE").lower()
        return "www.digikey.de" if s == "de" else ("www.digikey.com" if s == "us" else f"www.digikey.{s}")
    from suppliers.models import MouserSettings
    return MouserSettings.get().site or "www.mouser.de"


def currency(platform) -> str:
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        return str(DigiKeyConfig.get().locale_currency or "").upper()[:3]
    from suppliers.models import MouserSettings
    return MouserSettings.get().currency_code


def relabel(text, platform) -> str:
    if platform != DIGIKEY or not text:
        return text
    return (str(text).replace("www.mouser.de", site(DIGIKEY)).replace("mouser.de", site(DIGIKEY).replace("www.", ""))
            .replace("Mouser", "DigiKey").replace("BOM Tool", "BOM Manager"))


def file_tag(platform) -> str:
    """Частина назви файлу: «Mouser» / «DigiKey»."""
    return name(clean(platform))


def info(platform) -> dict:
    platform = clean(platform)
    return {"key": platform, "name": name(platform), "icon": ICONS[platform], "site": site(platform),
            "settings_url": settings_url(platform), "cart": platform == MOUSER, "orders": platform == MOUSER}
