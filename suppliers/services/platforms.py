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

🌍 Регіон і валюта цін (BomEstimate.price_region / price_currency, вибір на «Новій оцінці» й у «⚙️ Як рахувати»):
  REGIONS / CURRENCIES    — сайти DigiKey (код країни → назва) і валюти, які DigiKey віддає;
  regional(platform)      — платформа приймає регіон і валюту в запиті (лише DigiKey: X-DIGIKEY-Locale-Site /
                            -Currency); Mouser Search API ні регіону, ні валюти не приймає — ціни в регіоні й
                            валюті акаунта, до якого виписано ключ (лише кошик і замовлення — countryCode /
                            currencyCode); JLCPCB — один світовий прайс у USD;
  defaults(platform)      — {region, currency} з налаштувань платформи; locale(platform, region, currency) —
                            що діє (порожнє — за замовчуванням), region_note(platform) — пояснення для людини;
  client_for(estimate)    — клієнт пошуку з регіоном і валютою оцінки (усі пошуки оцінки — через нього).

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


# Сайти DigiKey (X-DIGIKEY-Locale-Site) і валюти (X-DIGIKEY-Locale-Currency) — найуживаніші з тих, що приймає
# ProductSearch v4; ціни на digikey.de і digikey.com різні навіть в одній валюті.
REGIONS = [("DE", "Німеччина · digikey.de"), ("AT", "Австрія"), ("CH", "Швейцарія"), ("NL", "Нідерланди"),
           ("BE", "Бельгія"), ("FR", "Франція"), ("IT", "Італія"), ("ES", "Іспанія"), ("PL", "Польща"),
           ("CZ", "Чехія"), ("SK", "Словаччина"), ("HU", "Угорщина"), ("RO", "Румунія"), ("DK", "Данія"),
           ("SE", "Швеція"), ("NO", "Норвегія"), ("FI", "Фінляндія"), ("IE", "Ірландія"),
           ("UK", "Велика Британія · digikey.co.uk"), ("US", "США · digikey.com"), ("CA", "Канада"),
           ("IL", "Ізраїль"), ("CN", "Китай"), ("JP", "Японія"), ("KR", "Корея"), ("SG", "Сінгапур"),
           ("AU", "Австралія"), ("IN", "Індія")]
REGION_NAMES = dict(REGIONS)
CURRENCIES = ["EUR", "USD", "GBP", "CHF", "PLN", "CZK", "HUF", "RON", "DKK", "SEK", "NOK", "CAD", "ILS", "CNY",
              "JPY", "KRW", "SGD", "AUD", "INR"]
_DK_DOMAINS = {"US": "www.digikey.com", "UK": "www.digikey.co.uk", "JP": "www.digikey.jp", "KR": "www.digikey.kr",
               "CN": "www.digikey.cn", "AU": "www.digikey.com.au", "IN": "www.digikey.in", "IL": "www.digikey.co.il",
               "SG": "www.digikey.sg"}


def regional(platform) -> bool:
    return platform == DIGIKEY


def defaults(platform) -> dict:
    """Регіон і валюта з налаштувань платформи (те, що діє, коли в оцінці порожньо)."""
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        cfg = DigiKeyConfig.get()
        return {"region": str(cfg.locale_site or "DE").upper()[:2],
                "currency": str(cfg.locale_currency or "EUR").upper()[:3]}
    if platform == JLCPCB:
        return {"region": "", "currency": "USD"}
    from suppliers.models import MouserSettings
    s = MouserSettings.get()
    return {"region": str(s.country_code or "").upper()[:2], "currency": str(s.currency_code or "").upper()[:3]}


def clean_region(value) -> str:
    v = str(value or "").strip().upper()[:2]
    return v if v in REGION_NAMES else ""


def clean_currency(value) -> str:
    v = str(value or "").strip().upper()[:3]
    return v if v in CURRENCIES else ""


def locale(platform, region="", currency="") -> dict:
    """Що діє для пошуку: вибране в оцінці (лише regional-платформа), інакше налаштування платформи."""
    d = defaults(platform)
    if not regional(platform):
        return d
    return {"region": clean_region(region) or d["region"], "currency": clean_currency(currency) or d["currency"]}


def region_note(platform) -> str:
    if platform == DIGIKEY:
        return "Ціни DigiKey залежать від регіону сайту (digikey.de, digikey.com…) і валюти — їх і буде запитано."
    if platform == JLCPCB:
        return "JLCPCB — один світовий прайс у USD; порівняння перерахує за курсом."
    d = defaults(MOUSER)
    return ("Mouser Search API не приймає ні регіону, ні валюти — ціни в регіоні й валюті акаунта, до якого виписано "
            f"ключ ({site(MOUSER)}" + (f", {d['currency']}" if d["currency"] else "") + "); порівняння перерахує "
            "за курсом.")


def client_for(estimate):
    """Клієнт пошуку для оцінки — з її регіоном і валютою (DigiKey)."""
    platform = clean(getattr(estimate, "platform", MOUSER))
    return client(platform, region=getattr(estimate, "price_region", ""),
                  currency=getattr(estimate, "price_currency", ""))


def client(platform, region="", currency=""):
    if platform == DIGIKEY:
        from suppliers.services.digikey_parts import Client
        return Client(site=clean_region(region), currency=clean_currency(currency))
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


def site(platform, region="") -> str:
    if platform == DIGIKEY:
        s = (clean_region(region) or defaults(DIGIKEY)["region"] or "DE").upper()
        return _DK_DOMAINS.get(s) or f"www.digikey.{s.lower()}"
    if platform == JLCPCB:
        return "jlcpcb.com"
    from suppliers.models import MouserSettings
    return MouserSettings.get().site or "www.mouser.de"


def currency(platform, wanted="") -> str:
    if platform == DIGIKEY:
        from bots.models import DigiKeyConfig
        return clean_currency(wanted) or str(DigiKeyConfig.get().locale_currency or "").upper()[:3]
    if platform == JLCPCB:
        return "USD"
    from suppliers.models import MouserSettings
    return MouserSettings.get().currency_code


_TOOLS = {DIGIKEY: "BOM Manager", JLCPCB: "BOM"}


def relabel(text, platform, region="") -> str:
    if platform not in (DIGIKEY, JLCPCB) or not text:
        return text
    where = site(platform, region)
    return (str(text).replace("www.mouser.de", where).replace("mouser.de", where.replace("www.", ""))
            .replace("Mouser", name(platform)).replace("BOM Tool", _TOOLS[platform]))


def extended_fee() -> str:
    """Плата JLCPCB за кожну позицію Extended при монтажі (USD, «⚙️ Налаштування JLCPCB»)."""
    from jlcpcb.models import JLCConfig
    return f"{JLCConfig.get().pcba_extended_fee:.2f}"


def file_tag(platform) -> str:
    """Частина назви файлу: «Mouser» / «DigiKey»."""
    return name(clean(platform))


def info(platform, region="", currency="") -> dict:
    platform = clean(platform)
    loc = locale(platform, region, currency)
    return {"key": platform, "name": name(platform), "icon": ICONS[platform], "site": site(platform, region),
            "regional": regional(platform), "region": loc["region"], "currency": loc["currency"],
            "region_name": REGION_NAMES.get(loc["region"], loc["region"]), "region_note": region_note(platform),
            "settings_url": settings_url(platform), "cart": platform == MOUSER, "orders": platform == MOUSER,
            "auto_alt": platform == JLCPCB, "jlc": platform == JLCPCB,
            "extended_fee": extended_fee() if platform == JLCPCB else ""}
