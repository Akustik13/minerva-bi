"""
suppliers/services/platforms.py — де шукати деталі для оцінки BOM: 🟦 Mouser, 🟥 DigiKey і 🟩 JLCPCB.

  CHOICES / NAMES / ICONS — платформи (BomEstimate.platform);
  client(platform)        — клієнт пошуку з тим самим інтерфейсом (search_numbers, search_keyword):
                            suppliers.services.mouser.Client / digikey_parts.Client / jlc_parts.Client;
  ready(platform)         — є ключі пошуку; missing(platform) — що бракує (текст для людини);
  info(platform)          — {key, name, icon, settings_url, site, cart, orders, auto_alt} для сторінок;
  relabel(text, platform) — текст для Mouser → для іншої платформи (назви колонок, лист, файли: «Mouser №» →
                            «DigiKey №» / «JLCPCB №», «mouser.de» → сайт платформи); для Mouser — як є;
  DEFAULT_ON              — галочки нової оцінки за замовчуванням (JLCPCB — лише якщо людина вибрала).

Кошик через API, імпорт замовлень і «Підключення» — лише Mouser (cart / orders); файл для сайту — усі
(suppliers.services.mouser_cart.upload_table — колонки за платформою). auto_alt — 🔁 аналоги одразу після пошуку
(JLCPCB: пошук сайту без денного ліміту; Mouser і DigiKey — за кнопкою, бо ліміт запитів).
"""
from __future__ import annotations

MOUSER, DIGIKEY, JLCPCB = "mouser", "digikey", "jlcpcb"
CHOICES = [(MOUSER, "Mouser"), (DIGIKEY, "DigiKey"), (JLCPCB, "JLCPCB")]
NAMES = dict(CHOICES)
ICONS = {MOUSER: "🟦", DIGIKEY: "🟥", JLCPCB: "🟩"}
KEYS = tuple(NAMES)
DEFAULT_ON = (MOUSER, DIGIKEY)


def clean(value) -> str:
    return value if value in NAMES else MOUSER


def name(platform) -> str:
    return NAMES.get(platform, NAMES[MOUSER])


def client(platform):
    if platform == DIGIKEY:
        from suppliers.services.digikey_parts import Client
        return Client()
    if platform == JLCPCB:
        from suppliers.services.jlc_parts import Client
        return Client()
    from suppliers.services.mouser import Client
    return Client()


def ready(platform) -> bool:
    if platform == DIGIKEY:
        from suppliers.services.digikey_parts import ready as dk_ready
        return dk_ready()
    if platform == JLCPCB:
        from suppliers.services.jlc_parts import ready as jlc_ready
        return jlc_ready()
    from suppliers.models import MouserSettings
    return bool(MouserSettings.get().search_key)


def missing(platform) -> str:
    if ready(platform):
        return ""
    if platform == DIGIKEY:
        return "немає доступу до DigiKey ProductSearch — Client ID і Secret у «Налаштуваннях DigiKey»"
    if platform == JLCPCB:
        from suppliers.services.jlc_parts import MISSING
        return MISSING
    return "немає ключа Mouser Search API — «🔌 Підключення Mouser»"


def settings_url(platform) -> str:
    from django.urls import reverse
    if platform == DIGIKEY:
        return reverse("admin:bots_digikeyconfig_changelist")
    if platform == JLCPCB:
        return reverse("admin:jlcpcb_jlcconfig_changelist")
    return reverse("admin:suppliers_mousersettings_changelist")


def site(platform) -> str:
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        s = str(DigiKeyConfig.get().locale_site or "DE").lower()
        return "www.digikey.de" if s == "de" else ("www.digikey.com" if s == "us" else f"www.digikey.{s}")
    if platform == JLCPCB:
        return "jlcpcb.com"
    from suppliers.models import MouserSettings
    return MouserSettings.get().site or "www.mouser.de"


def currency(platform) -> str:
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        return str(DigiKeyConfig.get().locale_currency or "").upper()[:3]
    if platform == JLCPCB:
        return "USD"
    from suppliers.models import MouserSettings
    return MouserSettings.get().currency_code


_TOOLS = {DIGIKEY: "BOM Manager", JLCPCB: "BOM"}


def relabel(text, platform) -> str:
    if platform not in (DIGIKEY, JLCPCB) or not text:
        return text
    where = site(platform)
    return (str(text).replace("www.mouser.de", where).replace("mouser.de", where.replace("www.", ""))
            .replace("Mouser", name(platform)).replace("BOM Tool", _TOOLS[platform]))


def extended_fee() -> str:
    """Плата JLCPCB за кожну позицію Extended при монтажі (USD, «⚙️ Налаштування JLCPCB»)."""
    from jlcpcb.models import JLCConfig
    return f"{JLCConfig.get().pcba_extended_fee:.2f}"


def file_tag(platform) -> str:
    """Частина назви файлу: «Mouser» / «DigiKey»."""
    return name(clean(platform))


def info(platform) -> dict:
    platform = clean(platform)
    return {"key": platform, "name": name(platform), "icon": ICONS[platform], "site": site(platform),
            "settings_url": settings_url(platform), "cart": platform == MOUSER, "orders": platform == MOUSER,
            "auto_alt": platform == JLCPCB, "jlc": platform == JLCPCB,
            "extended_fee": extended_fee() if platform == JLCPCB else ""}
