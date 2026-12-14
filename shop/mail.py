"""Листи покупцям магазину (особистий кабінет): підтвердження email, скидання пароля, сповіщення.

SMTP — акаунт «Відправник листів покупцям» магазину (email_assistant.EmailAccount) або, якщо його немає,
SMTP сповіщень Minerva (config.NotificationSettings). Копія в «Надісланих» НЕ зберігається
(на відміну від email_assistant.SMTPClient): у листах одноразові посилання, їх не повинно бути в скриньці CRM.
"""
from __future__ import annotations

import html
import logging
import ssl
from email.utils import formataddr, parseaddr

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection

logger = logging.getLogger("shop")


class MailNotConfigured(Exception):
    pass


def _backend() -> str:
    # У тестах — locmem (tabele/settings_test.py)
    return getattr(settings, "SHOP_MAIL_BACKEND", "") or "core.smtp_utf8.EmailBackend"


# З якої скриньки який лист: account — «Відправник листів покупцям» (mail_sender), решта — Shop.mail_routes
# {призначення: "acc:<pk>" | "ns"}; немає або скринька недоступна — як account. Вибір — таблиця «Що звідки йде».
ROUTED = ("notices", "team", "site")
NOTICE_KINDS = ("welcome", "paid", "changed", "deleted")


def usable(acc) -> bool:
    return acc is not None and acc.is_active and bool(acc.smtp_host) and bool(acc.email_address)


def route_of(shop, purpose: str) -> str:
    return str((shop.mail_routes or {}).get(purpose) or "") if purpose in ROUTED else ""


def route_account(route: str):
    """Скринька з «acc:<pk>» або None."""
    if not route.startswith("acc:") or not route[4:].isdigit():
        return None
    from email_assistant.models import EmailAccount
    return EmailAccount.objects.filter(pk=int(route[4:])).first()


def account_for(shop, purpose: str = "account"):
    """Скринька листів цього призначення; None — SMTP сповіщень Minerva (або для сайту — немає скриньки)."""
    route = route_of(shop, purpose)
    if route == "ns" and purpose != "site":
        return None
    acc = route_account(route)
    if usable(acc):
        return acc
    acc = shop.mail_sender
    return acc if usable(acc) else None


def purpose_of(kind: str) -> str:
    return "team" if kind in TEAM_KINDS else ("notices" if kind in NOTICE_KINDS else "account")


def smtp_settings(shop, purpose: str = "account") -> dict:
    """SMTP для листів магазину: скринька призначення або SMTP сповіщень Minerva."""
    acc = account_for(shop, purpose)
    if acc is not None:
        from email_assistant.microsoft import is_microsoft
        return {"host": acc.smtp_host, "port": int(acc.smtp_port or 587), "username": acc.smtp_username,
                "password": acc.smtp_password, "ssl": bool(acc.smtp_use_ssl),
                "tls": bool(acc.smtp_use_tls) and not acc.smtp_use_ssl, "source": "акаунт пошти",
                # 🔑 скринька Microsoft 365 — вхід XOAUTH2 (email_assistant/microsoft.py), не паролем
                "oauth_account": acc if is_microsoft(acc) else None,
                "from": formataddr((shop.mail_from_name or acc.display_name or shop.name, acc.email_address))}
    from config.models import NotificationSettings
    ns = NotificationSettings.get()
    name, addr = parseaddr((ns.email_from or ns.email_host_user or "").strip())
    if not (ns.email_host and addr):
        raise MailNotConfigured("Не задано SMTP: оберіть «Відправник листів покупцям» у магазині "
                                "або заповніть SMTP у Налаштування → Сповіщення.")
    return {"host": ns.email_host, "port": ns.email_port, "username": ns.email_host_user,
            "password": ns.email_host_password, "ssl": bool(ns.email_use_ssl),
            "tls": bool(ns.email_use_tls) and not ns.email_use_ssl, "source": "SMTP сповіщень Minerva",
            "from": formataddr((shop.mail_from_name or name or shop.name, addr))}


def _connection(cfg: dict, swap: bool = False):
    """swap: інший режим — SSL ↔ STARTTLS (коли SSL увімкнено для порту 587 або навпаки)."""
    use_ssl, use_tls = cfg["ssl"], cfg["tls"]
    if swap:
        use_ssl, use_tls = not cfg["ssl"], cfg["ssl"]
    backend, extra = _backend(), {}
    if cfg.get("oauth_account") is not None:
        extra["oauth_account"] = cfg["oauth_account"]
        if backend == "core.smtp_utf8.EmailBackend":
            backend = "email_assistant.microsoft.EmailBackend"
    return get_connection(backend=backend, host=cfg["host"], port=cfg["port"], username=cfg["username"],
                          password=cfg["password"], use_ssl=use_ssl, use_tls=use_tls and not use_ssl,
                          timeout=20, fail_silently=False, **extra)


def sender(shop):
    """(з'єднання SMTP, адреса From) для листів магазину."""
    cfg = smtp_settings(shop)
    return _connection(cfg), cfg["from"]


def _mode_mismatch(cfg: dict) -> bool:
    """SSL на порту STARTTLS (587/25) або без SSL на порту 465 — типова помилка WRONG_VERSION_NUMBER."""
    return (cfg["ssl"] and cfg["port"] in (25, 587)) or (not cfg["ssl"] and cfg["port"] == 465)


def describe_sender(shop, purpose: str = "account") -> str:
    """Для адмінки: через що підуть листи цього призначення."""
    try:
        cfg = smtp_settings(shop, purpose)
    except MailNotConfigured as e:
        return f"❌ {e}"
    mode = "SSL" if cfg["ssl"] else "TLS (STARTTLS)" if cfg["tls"] else "без шифрування"
    text = f"{cfg['from']} · {cfg['host']}:{cfg['port']} · {mode} ({cfg['source']})"
    if _mode_mismatch(cfg):
        text += (f" ⚠ порт {cfg['port']} і режим «{mode}» не збігаються (587 — TLS без SSL, 465 — SSL без TLS); "
                 "Minerva перемикає режим автоматично, але краще виправити в налаштуваннях SMTP")
    return text


# ── Тексти (de / en) ─────────────────────────────────────────────────────────

TEXTS = {
    "verify": {
        "de": ("E-Mail-Adresse bestätigen – {shop}",
               "vielen Dank für Ihre Registrierung im Online-Shop von {shop}. Bitte bestätigen Sie Ihre "
               "E-Mail-Adresse. Zur Bestätigung geben Sie auf der Seite Ihr Passwort ein.",
               "Konto bestätigen",
               "Der Link ist {hours} Stunden gültig. Falls Sie kein Kundenkonto angelegt haben, ignorieren Sie "
               "diese E-Mail – ohne Bestätigung wird kein Konto aktiviert."),
        "en": ("Confirm your e-mail address – {shop}",
               "thank you for registering with the {shop} online shop. Please confirm your e-mail address. "
               "You will be asked for your password on the confirmation page.",
               "Confirm account",
               "The link is valid for {hours} hours. If you did not create an account, please ignore this "
               "e-mail – no account will be activated without confirmation."),
    },
    "exists": {
        "de": ("Ihr Kundenkonto – {shop}",
               "mit dieser E-Mail-Adresse wurde gerade versucht, ein Kundenkonto im Online-Shop von {shop} "
               "anzulegen. Für diese Adresse besteht bereits ein Konto – Sie können sich direkt anmelden. "
               "Falls Sie Ihr Passwort nicht mehr wissen, nutzen Sie „Passwort vergessen“ auf der Anmeldeseite.",
               "Zur Anmeldung",
               "Wenn Sie das nicht waren, können Sie diese E-Mail ignorieren. Ihr Konto bleibt unverändert."),
        "en": ("Your customer account – {shop}",
               "someone just tried to create an account in the {shop} online shop with this e-mail address. "
               "An account already exists for it – you can sign in directly. If you have forgotten your "
               "password, use “Forgot password” on the sign-in page.",
               "Sign in",
               "If this was not you, you can ignore this e-mail. Your account has not been changed."),
    },
    "reset": {
        "de": ("Passwort zurücksetzen – {shop}",
               "Sie haben ein neues Passwort für Ihr Kundenkonto im Online-Shop von {shop} angefordert.",
               "Neues Passwort festlegen",
               "Der Link ist {minutes} Minuten gültig und kann nur einmal verwendet werden. Falls Sie kein neues "
               "Passwort angefordert haben, ignorieren Sie diese E-Mail – Ihr Passwort bleibt unverändert."),
        "en": ("Reset your password – {shop}",
               "you have requested a new password for your customer account in the {shop} online shop.",
               "Set a new password",
               "The link is valid for {minutes} minutes and can only be used once. If you did not request a new "
               "password, please ignore this e-mail – your password remains unchanged."),
    },
    "changed": {
        "de": ("Ihr Passwort wurde geändert – {shop}",
               "das Passwort Ihres Kundenkontos im Online-Shop von {shop} wurde soeben geändert. "
               "Alle anderen Anmeldungen wurden beendet.",
               "Zum Kundenkonto",
               "Waren Sie das nicht? Setzen Sie Ihr Passwort sofort über „Passwort vergessen“ zurück und "
               "informieren Sie uns."),
        "en": ("Your password has been changed – {shop}",
               "the password of your customer account in the {shop} online shop has just been changed. "
               "All other sessions have been signed out.",
               "Go to my account",
               "Was this not you? Reset your password immediately via “Forgot password” and let us know."),
    },
    "deleted": {
        "de": ("Ihr Kundenkonto wurde gelöscht – {shop}",
               "Ihr Kundenkonto im Online-Shop von {shop} wurde gelöscht. Ihre Anmeldedaten und gespeicherten "
               "Adressen sind entfernt. Bestellungen bewahren wir aufgrund gesetzlicher Aufbewahrungsfristen auf.",
               "", "Sie können jederzeit ein neues Konto anlegen."),
        "en": ("Your customer account has been deleted – {shop}",
               "your customer account in the {shop} online shop has been deleted. Your sign-in details and saved "
               "addresses have been removed. We keep orders as required by statutory retention periods.",
               "", "You can create a new account at any time."),
    },
    "invite": {
        "de": ("Ihr Kundenkonto bei {shop}",
               "für Sie wurde ein Kundenkonto im Online-Shop von {shop} angelegt. Legen Sie über den Link Ihr "
               "Passwort fest – danach sehen Sie dort Ihre Bestellungen mit Status und Sendungsverfolgung, Ihre "
               "Adressen und Ihren Warenkorb.",
               "Passwort festlegen",
               "Der Link ist {days} Tage gültig. Danach können Sie auf der Anmeldeseite jederzeit „Passwort "
               "vergessen“ nutzen. Falls Sie kein Konto wünschen, ignorieren Sie diese E-Mail."),
        "en": ("Your customer account at {shop}",
               "a customer account has been created for you in the {shop} online shop. Use the link to set your "
               "password – you will then see your orders with status and tracking, your addresses and your cart.",
               "Set password",
               "The link is valid for {days} days. After that you can use “Forgot password” on the sign-in page at "
               "any time. If you do not want an account, please ignore this e-mail."),
    },
    "paid": {
        "de": ("Zahlung erhalten – Bestellung {number}",
               "vielen Dank! Ihre Zahlung über {amount} für die Bestellung {number} ist bei {shop} eingegangen. "
               "Wir bereiten den Versand vor und informieren Sie, sobald die Sendung unterwegs ist.",
               "Bestellung ansehen",
               "Bei Fragen antworten Sie einfach auf diese E-Mail."),
        "en": ("Payment received – order {number}",
               "thank you! Your payment of {amount} for order {number} has been received by {shop}. "
               "We are preparing the shipment and will let you know as soon as it is on its way.",
               "View order",
               "If you have any questions, simply reply to this e-mail."),
    },
    "welcome": {
        "de": ("Willkommen bei {shop}",
               "vielen Dank – Ihr Kundenkonto im Online-Shop von {shop} ist jetzt aktiv. Im Kundenkonto sehen Sie "
               "Ihre Bestellungen mit Status und Sendungsverfolgung, Ihre Adressen und Ihren Warenkorb.",
               "Zum Kundenkonto",
               "Bei Fragen antworten Sie einfach auf diese E-Mail – wir helfen gern."),
        "en": ("Welcome to {shop}",
               "thank you – your customer account in the {shop} online shop is now active. In your account you "
               "can see your orders with status and tracking, your addresses and your cart.",
               "Go to my account",
               "If you have any questions, simply reply to this e-mail – we are happy to help."),
    },
    "test": {
        "de": ("Testnachricht – {shop}", "dies ist eine Testnachricht aus Minerva: Die E-Mails des "
               "Kundenkontos (Bestätigung, Passwort) werden über diesen Absender versendet.", "", ""),
        "en": ("Test message – {shop}", "this is a test message from Minerva: customer account e-mails "
               "(confirmation, password) are sent via this sender.", "", ""),
    },
}
TEXTS["team_paid"] = {
    "de": ("💳 Zahlung eingegangen: {number} · {amount} · {customer}", "Stripe-Zahlung: {reference}", "", ""),
    "en": ("💳 Payment received: {number} · {amount} · {customer}", "Stripe payment: {reference}", "", ""),
}
TEXTS["team_registered"] = {
    "de": ("👤 Neues Kundenkonto: {email} · {company}", "Name: {name}\nFirma: {company}\nE-Mail: {email}\n"
           "Das Konto wird aktiv, sobald die E-Mail-Adresse bestätigt ist.", "", ""),
    "en": ("👤 New customer account: {email} · {company}", "Name: {name}\nCompany: {company}\nE-mail: {email}\n"
           "The account becomes active once the e-mail address is confirmed.", "", ""),
}
TEXTS["team_transfer"] = {
    "de": ("💶 Überweisung eingegangen: {number} · {amount} · {customer}",
           "Überweisung vom {date} mit der Bestellnummer im Verwendungszweck. Die Bestellung ist in Minerva bezahlt.\n"
           "{url}", "", ""),
    "en": ("💶 Bank transfer received: {number} · {amount} · {customer}",
           "Transfer of {date} with the order number in the reference. The order is paid in Minerva.\n{url}", "", ""),
}
TEXTS["team_transfer_check"] = {
    "de": ("⚠️ Zahlungsabgleich prüfen: {problem}", "{problem}\n{details}", "", ""),
    "en": ("⚠️ Check payment: {problem}", "{problem}\n{details}", "", ""),
}
GREETING = {"de": "Guten Tag {name},", "en": "Hello {name},"}
NO_GREETING = ("team_paid", "team_registered", "team_transfer", "team_transfer_check")
TEAM_KINDS = ("team_paid", "team_registered", "team_transfer", "team_transfer_check")
SECRET_KINDS = ("verify", "reset", "invite")   # одноразові посилання — без копій

# ── Копії кожного листа (Shop.mail_letters {лист: {"cc": "a@x, b@y", "bcc": "…"}}) ──
# Ключ листа Minerva = kind (exists, welcome, paid, changed, deleted, team_paid, team_registered), рахунок — invoice
# (sales/invoice_service.send_mail); листи сайту — ключі його /admin/ → «📨 Листи» (api/admin/index.php ADMIN_LETTERS).
# Покупцю — копія (CC, адресу видно) і прихована копія (BCC); команді — лише копія. Таблиця — mail_map.py.
CUSTOMER_LETTERS = ("exists", "welcome", "paid", "changed", "deleted", "invoice", "order_customer", "quote_customer")
TEAM_LETTERS = ("team_paid", "team_registered", "team_transfer", "team_transfer_check", "order_team", "quote_team",
                "contact_team")
SITE_LETTERS = ("order_customer", "quote_customer", "order_team", "quote_team", "contact_team")
COPY_MAX = 10   # адрес у копії одного листа (кожне поле)
LETTER_TITLES = {
    "exists": "«Konto existiert bereits»", "welcome": "«Willkommen»", "paid": "«Zahlung erhalten»",
    "changed": "«Passwort geändert»", "deleted": "«Konto gelöscht»", "invoice": "Рахунок (Rechnung)",
    "order_customer": "Підтвердження замовлення", "quote_customer": "Підтвердження запиту пропозиції",
    "team_paid": "Команді: оплату отримано", "team_registered": "Команді: новий акаунт покупця",
    "team_transfer": "Команді: переказ отримано", "team_transfer_check": "Команді: переказ треба перевірити",
    "order_team": "Команді: нове замовлення з сайту", "quote_team": "Команді: новий запит пропозиції",
    "contact_team": "Контактна форма сайту",
}

# Поля, які можна вставити в шаблон (адмінка показує їх і перевіряє шаблон)
PLACEHOLDERS = {
    "verify": ["shop", "name", "hours"], "exists": ["shop", "name"], "reset": ["shop", "name", "minutes"],
    "changed": ["shop", "name"], "invite": ["shop", "name", "days"], "deleted": ["shop", "name"],
    "paid": ["shop", "name", "number", "amount"], "team_paid": ["shop", "number", "amount", "customer", "reference"],
    "welcome": ["shop", "name"], "team_registered": ["shop", "email", "company", "name"],
    "team_transfer": ["shop", "number", "amount", "customer", "date", "url"],
    "team_transfer_check": ["shop", "problem", "details"],
    "test": ["shop"],
}
SAMPLE = {"name": "Max Mustermann", "number": "WS-261021-ABC123", "amount": "123,45 EUR", "hours": 48,
          "minutes": 60, "days": 7, "customer": "Musterfirma GmbH", "reference": "pi_3Example",
          "email": "einkauf@musterfirma.de", "company": "Musterfirma GmbH", "date": "08.12.2026",
          "url": "https://minerva.example.com/admin/sales/salesorder/1/change/",
          "problem": "PO-31728-001: eingegangen 33,00 EUR, erwartet 33,63 EUR",
          "details": "https://minerva.example.com/admin/sales/salesorder/1/change/"}


def addresses(value) -> list[str]:
    """«a@x.de, b@y.de» → список адрес (порожні й дублікати відкидаються)."""
    out = []
    for part in str(value or "").replace(";", ",").split(","):
        part = part.strip()
        if part and part.lower() not in (a.lower() for a in out):
            out.append(part)
    return out


def copies(shop, letter: str, to=()) -> tuple[list[str], list[str]]:
    """(CC, BCC) листа з Shop.mail_letters; без адрес, що вже в «Кому» (to). Одноразові посилання й тестовий лист —
    без копій, листи команді — лише CC."""
    if letter not in CUSTOMER_LETTERS and letter not in TEAM_LETTERS:
        return [], []
    item = (getattr(shop, "mail_letters", None) or {}).get(letter)
    item = item if isinstance(item, dict) else {}
    seen = {a.lower() for a in addresses(", ".join(to))}
    cc = [a for a in addresses(item.get("cc")) if a.lower() not in seen]
    seen |= {a.lower() for a in cc}
    bcc = [a for a in addresses(item.get("bcc")) if a.lower() not in seen] if letter in CUSTOMER_LETTERS else []
    return cc, bcc


def copies_from_post(post) -> dict:
    """Поля таблиці «Хто що кому шле» mlc__<лист> / mlb__<лист> → {лист: {"cc": текст, "bcc": текст}}."""
    raw = {}
    for name in post:
        if name.startswith(("mlc__", "mlb__")):
            raw.setdefault(name[5:], {})["cc" if name.startswith("mlc__") else "bcc"] = post.get(name)
    return raw


def clean_copies(raw: dict) -> tuple[dict, list[str]]:
    """{лист: {"cc": текст, "bcc": текст}} з форми → (mail_letters, помилки). Лише відомі листи й поля,
    адреси — validate_email, до COPY_MAX у полі; порожні записи не зберігаються."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    out, errors = {}, []
    for letter, fields in (raw or {}).items():
        if letter not in CUSTOMER_LETTERS and letter not in TEAM_LETTERS or not isinstance(fields, dict):
            continue
        item = {}
        for field in ("cc", "bcc") if letter in CUSTOMER_LETTERS else ("cc",):
            items = addresses(fields.get(field))
            bad = []
            for a in items:
                try:
                    validate_email(a)
                except ValidationError:
                    bad.append(a)
            what = f"{LETTER_TITLES.get(letter, letter)} — {'копія' if field == 'cc' else 'прихована копія'}"
            if bad:
                errors.append(f"{what}: не схоже на email: {', '.join(bad)}")
            elif len(items) > COPY_MAX:
                errors.append(f"{what}: більше {COPY_MAX} адрес")
            elif items:
                item[field] = ", ".join(items)
        if item:
            out[letter] = item
    return out, errors


class _Keep(dict):
    """Невідоме поле в шаблоні — лишити як є ({xyz}), а не падати."""
    def __missing__(self, key):
        return "{" + key + "}"


def _fill(text: str, values: dict) -> str:
    try:
        return (text or "").format_map(_Keep(values))
    except (ValueError, IndexError):  # непарні фігурні дужки — текст без підстановки
        return text or ""


def public_name(shop) -> str:
    return (shop.public_name or shop.mail_from_name or shop.name).strip()


def defaults(kind: str, lang: str) -> dict:
    subject, intro, button, outro = TEXTS[kind][lang]
    return {"subject": subject, "greeting": "" if kind in NO_GREETING else GREETING[lang],
            "intro": intro, "button": button, "outro": outro}


def template(shop, kind: str, lang: str) -> dict:
    """Власний шаблон магазину (активний) або стандартний текст."""
    from .models import ShopMailTemplate
    t = ShopMailTemplate.objects.filter(shop=shop, kind=kind, lang=lang, is_active=True).first() if shop.pk else None
    if t is None:
        return defaults(kind, lang)
    return {"subject": t.subject, "greeting": t.greeting, "intro": t.intro, "button": t.button, "outro": t.outro}


def compose(shop, kind: str, lang: str, *, name: str = "", link: str = "", tpl: dict | None = None,
            **vars) -> tuple[str, str, str]:
    """(тема, текст, html) листа: шаблон магазину або стандартний текст; поля {shop}, {name}, {number} …"""
    lang = lang if lang in ("de", "en") else "de"
    t = tpl or template(shop, kind, lang)
    fmt = {"shop": public_name(shop), "name": name, **{k: str(v) for k, v in vars.items()}}
    subject = _fill(t["subject"], fmt).replace("\n", " ").strip()
    intro, outro, button = _fill(t["intro"], fmt), _fill(t["outro"], fmt), _fill(t["button"], fmt)
    greeting = t["greeting"] if name else t["greeting"].replace(" {name}", "").replace("{name}", "")
    greet = _fill(greeting, fmt).strip()
    footer = (shop.mail_footer or public_name(shop)).strip()

    text = "\n\n".join(p for p in [greet, intro, (f"{button or link}:\n{link}" if link else ""), outro,
                                    "—\n" + footer] if p)
    esc = html.escape
    btn = (f'<p style="margin:24px 0"><a href="{esc(link)}" style="background:#0b5cad;color:#fff;padding:12px 22px;'
           f'border-radius:6px;text-decoration:none;font-weight:600;display:inline-block">{esc(button or link)}</a></p>'
           f'<p style="font-size:12px;color:#666;word-break:break-all">{esc(link)}</p>') if link else ""
    body = (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#222;max-width:560px">'
            + (f'<p>{esc(greet)}</p>' if greet else "")
            + f'<p style="white-space:pre-line">{esc(intro)}</p>{btn}'
            + (f'<p style="color:#555;white-space:pre-line">{esc(outro)}</p>' if outro else "")
            + f'<hr style="border:0;border-top:1px solid #ddd;margin:24px 0">'
              f'<p style="font-size:12px;color:#777;white-space:pre-line">{esc(footer)}</p></div>')
    return subject, text, body


def team_message(shop, kind: str = "team_paid", **vars) -> tuple[str, str]:
    """Сповіщення команді (мова — «Мова сповіщень команді»): (рядок для Telegram / теми, текст для email)."""
    lang = shop.team_lang if shop.team_lang in ("de", "en") else "de"
    t = template(shop, kind, lang)
    fmt = {"shop": public_name(shop), **{k: str(v) for k, v in vars.items()}}
    return _fill(t["subject"], fmt).strip(), _fill(t["intro"], fmt).strip()


def send(shop, to: str, kind: str, lang: str, purpose: str = "", **kwargs) -> None:
    """Надсилає лист зі скриньки його призначення (purpose_of; purpose — для тестового листа); помилки — винятком.
    SSL/TLS не відповідає порту (WRONG_VERSION_NUMBER) → ще одна спроба іншим режимом, як у email_assistant."""
    subject, text, body = compose(shop, kind, lang, **kwargs)
    cfg = smtp_settings(shop, purpose or purpose_of(kind))
    customer_mail = kind not in TEAM_KINDS and kind != "test"
    cc, bcc = copies(shop, kind, [to])   # копії цього листа (одноразові посилання й тест — без копій)
    msg = EmailMultiAlternatives(
        subject=subject, body=text, from_email=cfg["from"], to=[to], connection=_connection(cfg),
        reply_to=[shop.mail_reply_to] if shop.mail_reply_to and customer_mail else None,
        cc=cc or None, bcc=bcc or None)
    msg.attach_alternative(body, "text/html")
    _deliver(msg, cfg)
    logger.info("Shop mail %s → %s (%s)", kind, to, shop.slug)


def send_team(shop, kind: str, **vars) -> str:
    """Сповіщення команді: на «Сповіщення команді — на адреси» магазину (з відправника магазину), інакше —
    email з «Налаштування → Сповіщення». '' — нікому не надіслано. Telegram — окремо (payments._notify_team)."""
    import html as _html
    subject, details = team_message(shop, kind, **vars)
    to = addresses(shop.team_emails)
    if to:
        cfg = smtp_settings(shop, "team")
        msg = EmailMultiAlternatives(subject=subject, body=details, from_email=cfg["from"], to=to,
                                     cc=copies(shop, kind, to)[0] or None, connection=_connection(cfg))
        msg.attach_alternative(f'<p style="white-space:pre-line">{_html.escape(details)}</p>', "text/html")
        _deliver(msg, cfg)
        return "team"
    try:
        from dashboard.notifications import _get_ns, _send_event_email, recipients
        ns = _get_ns()
    except Exception:
        return ""
    if ns is None or not getattr(ns, "email_enabled", False) or not (ns.email_to or "").strip():
        return ""
    html_body = (f"<p>{_html.escape(subject)}</p>"
                 f"<p style=\"white-space:pre-line\">{_html.escape(details)}</p>")
    cc = copies(shop, kind, recipients(ns))[0]
    if not cc:
        _send_event_email(ns, subject, html_body)
        return "notifications"
    # Копія цього листа — тим самим SMTP сповіщень, що й без адрес команди в магазині
    from dashboard.notifications import _smtp_connection, outlook_safe
    to = recipients(ns)
    if not to:
        return ""
    msg = EmailMultiAlternatives(subject=subject, body="", to=to, cc=cc, connection=_smtp_connection(ns),
                                 from_email=(ns.email_from or ns.email_host_user or "noreply@minerva.local").strip())
    msg.attach_alternative(outlook_safe(html_body), "text/html")
    msg.send()
    return "notifications"


def team_chats(shop) -> list:
    """Telegram-чати команди магазину (team_telegram); порожньо — основний чат «Налаштування → Сповіщення»."""
    from dashboard.notify_routes import parse_chats
    return parse_chats(shop.team_telegram)[0]


def team_telegram(shop, kind: str, **vars) -> str:
    """Telegram команді магазину ('' — не надсилалось): чати магазину, інакше основний чат; бот — зі сповіщень."""
    if not shop.team_notify_telegram:
        return ""
    try:
        from dashboard.notifications import _get_ns, _send_telegram, esc
        ns = _get_ns()
    except Exception:
        return ""
    if ns is None or not getattr(ns, "telegram_enabled", False) or not ns.telegram_bot_token:
        return ""
    chats = team_chats(shop) or ([str(ns.telegram_chat_id).strip()] if str(ns.telegram_chat_id or "").strip() else [])
    text, sent = esc(team_message(shop, kind, **vars)[0]), 0
    for chat in chats:
        try:
            _send_telegram(ns, text, chat_id_override=chat)
            sent += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("Telegram %s → %s failed: %s", kind, chat, e)
    return "telegram" if sent else ""


def notify_team(shop, kind: str, **vars) -> list:
    """Сповіщення команді магазину: лист (send_team) і Telegram (team_telegram). Помилки — у журнал.
    → що надіслано: ['team' | 'notifications', 'telegram']."""
    done = []
    try:
        how = send_team(shop, kind, **vars)
        if how:
            done.append(how)
    except Exception as e:  # noqa: BLE001
        logger.warning("Team mail %s failed: %s", kind, e)
    if team_telegram(shop, kind, **vars):
        done.append("telegram")
    return done


def _deliver(msg, cfg) -> None:
    try:
        msg.send()
    except ssl.SSLError as e:
        if "WRONG_VERSION_NUMBER" not in str(e).upper():
            raise
        logger.warning("Shop mail %s:%s: SSL/TLS не відповідає порту (%s) — пробую інший режим",
                       cfg["host"], cfg["port"], e)
        msg.connection = _connection(cfg, swap=True)
        msg.send()
