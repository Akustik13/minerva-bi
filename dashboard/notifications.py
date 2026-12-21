"""Email + Telegram alert service — critical stock + overdue shipping deadlines."""
from __future__ import annotations

import contextvars
import functools
import html as _html
import json
import logging
import re
import urllib.request
import urllib.error
from contextlib import contextmanager
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)


def esc(value) -> str:
    """Значення для HTML листа й Telegram (parse_mode=HTML): «R&D GmbH», «SMA <-> N» не ламають розмітку
    (Telegram інакше відкидає все повідомлення), а в листі — не HTML-ін'єкція."""
    return _html.escape('' if value is None else str(value), quote=True)


TG_LIMIT = 3500          # запас до 4096 символів Telegram
TG_CUT_NOTE = '<i>... (обрізано)</i>'
_TG_TAG_RE = re.compile(r'<(/?)([a-z][a-z0-9-]*)\b[^>]*>', re.IGNORECASE)


def tg_cut(text: str, limit: int = TG_LIMIT, note: str = TG_CUT_NOTE) -> str:
    """Обрізати повідомлення Telegram (HTML) не посеред тегу чи «&amp;»: по межі рядка, відкриті теги закрити.
    Один задовгий рядок — без розмітки (текст, екранований заново)."""
    if len(text) <= limit:
        return text
    room = max(0, limit - len(note) - 64)
    cut = text.rfind('\n', 0, room)
    if cut <= 0:
        out = esc(_html.unescape(re.sub(r'<[^>]+>', '', text)))[:room]
        amp = out.rfind('&')
        if amp != -1 and ';' not in out[amp:]:      # не лишати половину «&amp;»
            out = out[:amp]
        return out + '\n' + note
    head = text[:cut]
    stack = []
    for m in _TG_TAG_RE.finditer(head):
        tag = m.group(2).lower()
        if m.group(1):
            if tag in stack:
                del stack[len(stack) - 1 - stack[::-1].index(tag)]
        else:
            stack.append(tag)
    return head + ''.join(f'</{t}>' for t in reversed(stack)) + '\n' + note


def _get_company_name() -> str:
    try:
        from config.models import SystemSettings
        return SystemSettings.get().company_name or 'Minerva'
    except Exception:
        return 'Minerva'


# ── Data collection ────────────────────────────────────────────────────────────

def _get_critical_stock():
    """Товари, які пора дозамовити, — ті самі, що на дашборді й сторінці сигналів
    (inventory/services/stock.low_stock_items: доступно з резервом і відкритими замовленнями, без скасованих продажів,
    точка дозамовлення, уже замовлене). Вимкнено «Попередження про низький залишок» — порожньо."""
    try:
        from inventory.services.stock import low_stock_items
        items = []
        for d in low_stock_items():
            months = d.get('months_left')
            items.append({
                'pk':          d['pk'],
                'sku':         d['sku'],
                'name':        d['name'],
                'stock':       round(d['available'], 1),
                'monthly':     round(float(d.get('monthly') or 0), 1),
                'months_left': round(months, 2) if months is not None else '—',
                'is_critical': d['status'] == 'critical',
            })
        return items
    except Exception:
        logger.exception('critical stock for notifications failed')
        return []


def _get_overdue_orders(overdue_days: int = 0):
    """Замовлення з минулим строком відправки, які ще чекають відправки — sales.revenue.to_ship (без
    відправлених, доставлених, скасованих і Angebote; ті самі, що на дашборді й у звітах)."""
    try:
        from sales.revenue import to_ship

        today  = timezone.localdate()
        cutoff = today - timedelta(days=overdue_days)

        qs = to_ship().filter(shipping_deadline__lte=cutoff).order_by('shipping_deadline')

        orders = []
        for o in qs:
            days_late = (today - o.shipping_deadline).days
            orders.append({
                'pk':           o.pk,
                'order_number': o.order_number,
                'client':       o.client or '—',
                'deadline':     o.shipping_deadline,
                'days_late':    days_late,
                'status':       o.get_status_display(),
            })
        return orders
    except Exception:
        return []


# ── Telegram builder ───────────────────────────────────────────────────────────

def _build_telegram_text(critical_items, overdue_orders, company_name='Minerva'):
    """Build Telegram HTML message (parse_mode='HTML'). Truncates at 3500 chars (tg_cut). Values escaped (esc)."""
    now_str = timezone.localtime().strftime('%d.%m.%Y %H:%M')
    total   = len(critical_items) + len(overdue_orders)

    lines = [
        f'🏛️ <b>Minerva — Системні сповіщення</b>',
        f'<i>{esc(company_name)} · {now_str}</i>',
        '',
    ]

    if total == 0:
        lines.append('✅ <b>Немає активних алертів</b>')
        lines.append('<i>Тестове повідомлення — канал налаштований правильно.</i>')
    else:
        parts = []
        if critical_items:
            parts.append(f'🔥 {len(critical_items)} критичних залишків')
        if overdue_orders:
            parts.append(f'⏰ {len(overdue_orders)} прострочених дедлайнів')
        lines.append('⚠️ ' + ' · '.join(parts))

    if critical_items:
        lines += ['', '🔥 <b>Критичний залишок:</b>']
        for item in critical_items:
            icon = '🔴' if item['is_critical'] else '⚠️'
            lines.append(
                f'<code>{esc(item["sku"])}</code> — {esc(item["name"])} | '
                f'{item["stock"]} шт | <b>{item["months_left"]} міс {icon}</b>'
            )

    if overdue_orders:
        lines += ['', '⏰ <b>Прострочені дедлайни:</b>']
        for o in overdue_orders:
            icon = '🔴' if o['days_late'] > 7 else '⚠️'
            lines.append(
                f'#{esc(o["order_number"])} | {esc(o["client"])} | '
                f'{o["deadline"].strftime("%d.%m.%Y")} | '
                f'<b>+{o["days_late"]} дн {icon}</b>'
            )

    return tg_cut('\n'.join(lines))


def _tg_call(ns, method, payload, timeout=10):
    """Один запит до Telegram Bot API; відмова Telegram → RuntimeError з його поясненням (без токена)."""
    url = f'https://api.telegram.org/bot{ns.telegram_bot_token}/{method}'
    req = urllib.request.Request(url, json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode('utf-8', 'replace')).get('description', '')
        except Exception:
            detail = ''
        raise RuntimeError(f'Telegram {e.code}: {detail or e.reason}') from None


def _to_chats(ns, method, payload, chat_id_override=None, timeout=10):
    """Той самий запит у кожен чат сповіщення (tg_chats: свої чати виду з «🗺 Хто що отримує», інакше Chat ID).
    Не вдалося нікому — помилка першого чату; частині — попередження в журнал."""
    chats = [chat_id_override] if chat_id_override else tg_chats(ns)
    if not chats:
        raise RuntimeError('Telegram: не вказано чат (Chat ID у «Налаштування → Сповіщення»)')
    result, errors = None, []
    for chat in chats:
        try:
            result = _tg_call(ns, method, {**payload, 'chat_id': chat}, timeout)
        except Exception as e:  # noqa: BLE001
            errors.append((chat, e))
    if errors and result is None:
        raise errors[0][1]
    for chat, e in errors:
        logger.warning('Telegram %s → чат %s не надіслано: %s', method, chat, e)
    return result


def _send_telegram(ns, text, chat_id_override=None):
    """Send a message via Telegram Bot API using stdlib urllib.

    Задовге повідомлення обрізається (tg_cut, ліміт Telegram 4096); відмову Telegram («can't parse entities»…)
    піднімає RuntimeError з його поясненням (без токена) — викликач записує в журнал. Чати — tg_chats
    (свої для виду сповіщення, інакше Chat ID налаштувань) або chat_id_override."""
    return _to_chats(ns, 'sendMessage', {
        'text':                     tg_cut(text, 4000),
        'parse_mode':               'HTML',
        'disable_web_page_preview': True,
    }, chat_id_override)


def _send_telegram_photo(ns, photo_url, caption=''):
    """Send a photo via Telegram Bot API (caption max 1024 chars)."""
    if len(caption) > 1024:
        caption = caption[:1020] + '\n...'
    return _to_chats(ns, 'sendPhoto', {'photo': photo_url, 'caption': caption, 'parse_mode': 'HTML'})


def _send_telegram_media_group(ns, photo_urls: list):
    """Send up to 10 photos as a Telegram album (sendMediaGroup)."""
    media = [{'type': 'photo', 'media': u} for u in photo_urls[:10]]
    return _to_chats(ns, 'sendMediaGroup', {'media': media}, timeout=15)


def _send_tg_images(ns, lines_data: list):
    """Send product images as Telegram album (2+) or single photo (1). Silent on error."""
    images = [
        _abs_url(ld.get('image', ''))
        for ld in lines_data
        if _abs_url(ld.get('image', '')).startswith('http')
    ]
    if not images:
        return
    try:
        if len(images) == 1:
            _send_telegram_photo(ns, images[0])
        else:
            _send_telegram_media_group(ns, images)
    except Exception as e:
        logger.warning('Telegram: фото товарів не надіслано: %s', e)


# ── Email HTML builder ─────────────────────────────────────────────────────────

def _build_html(critical_items, overdue_orders, company_name='Minerva'):
    now_str = timezone.localtime().strftime('%d.%m.%Y %H:%M')
    total   = len(critical_items) + len(overdue_orders)

    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
        '<body style="font-family:Arial,sans-serif;background:#f0f2f5;margin:0;padding:20px">'
        '<div style="max-width:680px;margin:0 auto;background:#fff;border-radius:8px;'
        'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.12)">'

        # ── header ──────────────────────────────────────────────────────────
        '<div style="background:#1a237e;color:#fff;padding:20px 24px">'
        '<div style="font-size:19px;font-weight:700;margin-bottom:4px">'
        f'&#9888;&#65039; Minerva &mdash; Системні сповіщення</div>'
        f'<div style="font-size:12px;opacity:.75">{esc(company_name)} &middot; {now_str}</div>'
        '</div>'
    )

    # ── summary banner ───────────────────────────────────────────────────────
    if total == 0:
        html += (
            '<div style="padding:16px 24px;background:#e8f5e9;border-left:4px solid #4caf50">'
            '<b style="color:#2e7d32">&#9989; Немає активних алертів</b><br>'
            '<span style="font-size:13px;color:#555">Тестове повідомлення — SMTP налаштований правильно.</span>'
            '</div>'
        )
    else:
        parts = []
        if critical_items:
            parts.append(f'&#128293; {len(critical_items)} критичних залишків')
        if overdue_orders:
            parts.append(f'&#128680; {len(overdue_orders)} прострочених дедлайнів')
        html += (
            '<div style="padding:12px 24px;background:#fff3e0;border-left:4px solid #ff9800">'
            f'<b style="color:#e65100">{"&nbsp;&nbsp;&middot;&nbsp;&nbsp;".join(parts)}</b>'
            '</div>'
        )

    # ── critical stock table ─────────────────────────────────────────────────
    if critical_items:
        html += (
            '<div style="padding:16px 24px 0">'
            '<h3 style="margin:0 0 10px;font-size:15px;color:#b71c1c">&#128293; Критичний залишок товарів</h3>'
            '<table style="width:100%;border-collapse:collapse;font-size:13px">'
            '<tr style="background:#fce4e4;color:#b71c1c;font-weight:600">'
            '<td style="padding:7px 10px;border-bottom:2px solid #ef9a9a">SKU</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ef9a9a">Назва товару</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ef9a9a;text-align:right">Залишок</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ef9a9a;text-align:right">Місяців</td>'
            '</tr>'
        )
        for i, item in enumerate(critical_items):
            bg    = '#fff8f8' if i % 2 == 0 else '#fff'
            color = '#b71c1c' if item['is_critical'] else '#e65100'
            html += (
                f'<tr style="background:{bg}">'
                f'<td style="padding:7px 10px;font-family:monospace;font-weight:600">{esc(item["sku"])}</td>'
                f'<td style="padding:7px 10px;color:#333">{esc(item["name"])}</td>'
                f'<td style="padding:7px 10px;text-align:right">{item["stock"]}</td>'
                f'<td style="padding:7px 10px;text-align:right;font-weight:700;color:{color}">'
                f'{item["months_left"]}</td>'
                '</tr>'
            )
        html += '</table></div>'

    # ── overdue orders table ─────────────────────────────────────────────────
    if overdue_orders:
        html += (
            '<div style="padding:16px 24px 0">'
            '<h3 style="margin:0 0 10px;font-size:15px;color:#6a1b9a">&#128680; Прострочені дедлайни доставки</h3>'
            '<table style="width:100%;border-collapse:collapse;font-size:13px">'
            '<tr style="background:#f3e5f5;color:#6a1b9a;font-weight:600">'
            '<td style="padding:7px 10px;border-bottom:2px solid #ce93d8">&#8470; замовлення</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ce93d8">Клієнт</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ce93d8">Дедлайн</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ce93d8;text-align:right">Прострочено</td>'
            '<td style="padding:7px 10px;border-bottom:2px solid #ce93d8">Статус</td>'
            '</tr>'
        )
        for i, o in enumerate(overdue_orders):
            bg    = '#fdf4ff' if i % 2 == 0 else '#fff'
            color = '#b71c1c' if o['days_late'] > 7 else '#e65100'
            html += (
                f'<tr style="background:{bg}">'
                f'<td style="padding:7px 10px;font-family:monospace;font-weight:600">'
                f'<a href="/admin/sales/salesorder/{o["pk"]}/change/" style="color:#1976d2">'
                f'{esc(o["order_number"])}</a></td>'
                f'<td style="padding:7px 10px">{esc(o["client"])}</td>'
                f'<td style="padding:7px 10px">{o["deadline"].strftime("%d.%m.%Y")}</td>'
                f'<td style="padding:7px 10px;text-align:right;font-weight:700;color:{color}">'
                f'{o["days_late"]} дн.</td>'
                f'<td style="padding:7px 10px;color:#555">{esc(o["status"])}</td>'
                '</tr>'
            )
        html += '</table></div>'

    # ── footer ───────────────────────────────────────────────────────────────
    html += (
        '<div style="padding:16px 24px;margin-top:20px;border-top:1px solid #eee;'
        'font-size:12px;color:#999">'
        'Minerva Business Intelligence &mdash; Автоматичне сповіщення'
        '</div>'
        '</div></body></html>'
    )
    return html


# ── Email sending ──────────────────────────────────────────────────────────────


# ── Outlook (настільний, рушій Word): CSS-розміри картинок і max-width блоків не розуміє ─────────────────────
_CONTAINER_RE = re.compile(r'<div style="[^"]*max-width:(\d+)px[^"]*">')
_HIDDEN_IMG_RE = re.compile(r'<img\b(?![^>]*mso-hide)[^>]*display:none[^>]*>')   # уже сховане — не вдруге
_FULL_TABLE_RE = re.compile(r'<table(?![^>]*\swidth=)([^>]*style="[^"]*width:100%)')
_BODY_FONT_RE = re.compile(r'<body\b[^>]*style="[^"]*font-family:([^;"]+)')


def outlook_safe(html: str) -> str:
    """HTML сповіщення, який і Outlook показує як браузер: картинки для збільшення при наведенні (display:none) —
    не для Outlook (умовний коментар mso, браузери й пошта Minerva їх бачать як раніше), лист — у таблиці
    фіксованої ширини замість max-width, таблицям — атрибут width і шрифт листа (комірки Outlook шрифт body
    не успадковують — був би Times)."""
    if not html:
        return html
    html = _HIDDEN_IMG_RE.sub(lambda m: '<!--[if !mso]><!-->' + m.group(0).replace(
        'style="', 'style="mso-hide:all;', 1) + '<!--<![endif]-->', html)
    html = _FULL_TABLE_RE.sub(r'<table width="100%"\1', html)
    font = _BODY_FONT_RE.search(html)
    if font and '<!--[if mso]><style>' not in html:
        css = f'<!--[if mso]><style>table,td{{font-family:{font.group(1).strip()}}}</style><![endif]-->'
        head = html.find('</head>')
        html = html[:head] + css + html[head:] if head >= 0 else css + html
    m = _CONTAINER_RE.search(html)
    if m and '<!--[if mso]><table' not in html:
        width = m.group(1)
        html = (html[:m.start()] + f'<!--[if mso]><table role="presentation" align="center" width="{width}" '
                f'cellpadding="0" cellspacing="0" border="0" style="width:{width}px"><tr><td><![endif]-->'
                + html[m.start():])
        end = html.rfind('</body>')
        closing = '<!--[if mso]></td></tr></table><![endif]-->'
        html = html[:end] + closing + html[end:] if end >= 0 else html + closing
    return html

# ── «Надіслати зараз» лише вибраним (config/admin.py → send_now_view) ──────────

_ONLY = contextvars.ContextVar('minerva_send_only', default=None)
MAX_RECIPIENTS = 20


@contextmanager
def send_only_to(emails, telegram: bool):
    """У межах with попередження й звіти йдуть лише на emails (замість «Кому (email)» налаштувань) і в Telegram —
    лише якщо telegram. Розклад (last_sent) такі надсилання не зсувають — команда отримає своє як завжди."""
    token = _ONLY.set({'emails': list(emails), 'telegram': bool(telegram)})
    try:
        yield
    finally:
        _ONLY.reset(token)


def targeted() -> bool:
    return _ONLY.get() is not None


# Вид сповіщення, що зараз надсилається (dashboard/notify_routes.EVENTS): його адреси й Telegram-чати з «🗺 Що кому
# йде» замінюють «Кому (email)» і Chat ID. Ставить for_event / event; поза ним — як завжди.
_EVENT = contextvars.ContextVar('minerva_notify_event', default='')


@contextmanager
def event(key: str):
    token = _EVENT.set(key or '')
    try:
        yield
    finally:
        _EVENT.reset(token)


def for_event(key):
    """Декоратор: функція надсилає сповіщення виду key (рядок або функція від тих самих аргументів → рядок)."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with event(key(*args, **kwargs) if callable(key) else key):
                return fn(*args, **kwargs)
        return wrapper
    return deco


def current_event() -> str:
    return _EVENT.get()


def configured_recipients(ns) -> list:
    return [e.strip() for e in (ns.email_to or '').replace(';', ',').split(',') if e.strip()]


def recipients(ns) -> list:
    """Кому лист: вибране в «Надіслати зараз» → свої адреси виду сповіщення → «Кому (email)»."""
    only = _ONLY.get()
    if only is not None:
        return list(only['emails'])
    from .notify_routes import route_to
    return route_to(ns, _EVENT.get()) or configured_recipients(ns)


def tg_chats(ns) -> list:
    """Куди в Telegram: свої чати виду сповіщення → Chat ID налаштувань."""
    from .notify_routes import default_chat, route_chats
    own = route_chats(ns, _EVENT.get())
    if own:
        return own
    chat = default_chat(ns)
    return [chat] if chat else []


def channels(ns, email_on: bool, tg_on: bool) -> tuple:
    """(email, telegram) з урахуванням send_only_to: вибране людиною — якщо канал налаштований (SMTP / бот)."""
    only = _ONLY.get()
    if only is None:
        return email_on, tg_on
    return (bool(only['emails']) and bool(ns.email_host),
            only['telegram'] and bool(ns.telegram_bot_token) and bool(tg_chats(ns)))


def parse_recipients(text) -> tuple:
    """«a@x.de, b@y.com; c@z» (кома, крапка з комою, рядки, пробіли) → (адреси без повторів, неправильні)."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    good, bad = [], []
    for raw in re.split(r'[,;\s]+', str(text or '')):
        email = raw.strip().strip('<>').strip()
        if not email:
            continue
        try:
            validate_email(email)
        except ValidationError:
            bad.append(email)
            continue
        if email.lower() not in {g.lower() for g in good}:
            good.append(email)
    return good, bad


def _send_email(ns, critical_items, overdue_orders, is_test=False):
    from django.core.mail import get_connection, EmailMultiAlternatives

    recipients_ = recipients(ns)
    if not recipients_:
        raise ValueError("Немає отримувачів (поле email_to порожнє)")

    # Subject
    if is_test:
        subject = '✅ Minerva — Тестове повідомлення (SMTP OK)'
    elif not critical_items and not overdue_orders:
        subject = '✅ Minerva — Немає алертів'
    else:
        parts = []
        if critical_items:
            parts.append(f'{len(critical_items)} critical stock')
        if overdue_orders:
            parts.append(f'{len(overdue_orders)} overdue orders')
        subject = '⚠️ Minerva Alert: ' + ', '.join(parts)

    # Company name
    try:
        from accounting.models import CompanySettings
        company_name = CompanySettings.get().name or 'Minerva'
    except Exception:
        company_name = 'Minerva'

    html_body = _build_html(critical_items, overdue_orders, company_name)
    from_email = (ns.email_from or ns.email_host_user or 'noreply@minerva.local').strip()

    connection = get_connection(
        backend='core.smtp_utf8.EmailBackend',
        host=ns.email_host,
        port=ns.email_port,
        username=ns.email_host_user,
        password=ns.email_host_password,
        use_tls=ns.email_use_tls,
        use_ssl=ns.email_use_ssl,
        fail_silently=False,
    )

    plain = (
        f'Minerva Alert\n'
        f'Critical stock: {len(critical_items)}\n'
        f'Overdue orders: {len(overdue_orders)}\n'
    )
    msg = EmailMultiAlternatives(
        subject=subject,
        body=plain,
        from_email=from_email,
        to=recipients_,
        connection=connection,
    )
    msg.attach_alternative(outlook_safe(html_body), 'text/html')
    msg.send()


# ── Public API ─────────────────────────────────────────────────────────────────

@for_event('alerts')
def run_alerts(force: bool = False, is_test: bool = False, test_channel: str | None = None) -> dict:
    """
    Main entry point.
    Returns dict with keys: sent (bool), reason/error (str), critical/overdue (int).
    """
    try:
        from config.models import NotificationSettings
        ns = NotificationSettings.get()
    except Exception as e:
        return {'sent': False, 'error': str(e)}

    from .notify_routes import flag
    email_active = ns.email_enabled and bool(recipients(ns)) and (is_test or flag(ns, 'alerts', 'email'))
    tg_active = (
        ns.telegram_enabled
        and bool(ns.telegram_bot_token)
        and bool(tg_chats(ns))
        and (is_test or flag(ns, 'alerts', 'telegram'))
    )
    email_active, tg_active = channels(ns, email_active, tg_active)
    if not email_active and not tg_active:
        return {'sent': False, 'reason': 'Жоден канал сповіщень не налаштований (email / Telegram)'}

    # Test mode — verify channels
    if is_test:
        email_result = {}
        tg_result    = {}
        if email_active and test_channel in (None, 'email'):
            try:
                _send_email(ns, [], [], is_test=True)
                email_result = {'sent': True}
            except Exception as e:
                email_result = {'error': str(e)}
        if tg_active and test_channel in (None, 'telegram'):
            try:
                tg_text = (
                    '✅ <b>Minerva — Тест Telegram (OK)</b>\n'
                    '<i>Канал налаштований правильно.</i>'
                )
                _send_telegram(ns, tg_text)
                tg_result = {'sent': True}
            except Exception as e:
                tg_result = {'error': str(e)}
        overall_sent = email_result.get('sent', False) or tg_result.get('sent', False)
        return {
            'sent':     overall_sent,
            'is_test':  True,
            'email':    email_result,
            'telegram': tg_result,
        }

    # Anti-spam interval check (0 у налаштуваннях = не частіше ніж раз на годину: cron перевіряє кожні 15 хв)
    interval_hours = max(1, ns.alert_min_interval_hours or 0)
    if not force and ns.last_alert_sent:
        hours_since = (timezone.now() - ns.last_alert_sent).total_seconds() / 3600
        if hours_since < interval_hours:
            remaining = interval_hours - hours_since
            return {
                'sent': False,
                'reason': f'Занадто рано: наступне сповіщення через {remaining:.1f} год.'
                          f' (інтервал: {interval_hours} год.)',
            }

    critical_items = _get_critical_stock()   if ns.stock_alerts_enabled    else []
    overdue_orders = _get_overdue_orders(ns.deadline_overdue_days) if ns.deadline_alerts_enabled else []

    if not critical_items and not overdue_orders:
        return {'sent': False, 'reason': 'Немає алертів для надсилання', 'ok': True}

    # Company name (for both channels)
    try:
        from accounting.models import CompanySettings
        company_name = CompanySettings.get().name or 'Minerva'
    except Exception:
        company_name = 'Minerva'

    email_result = {}
    tg_result    = {}

    # ── Email ──────────────────────────────────────────────────────────────────
    if email_active:
        try:
            _send_email(ns, critical_items, overdue_orders)
            email_result = {'sent': True}
        except Exception as e:
            email_result = {'error': str(e)}

    # ── Telegram ───────────────────────────────────────────────────────────────
    if tg_active:
        try:
            tg_text = _build_telegram_text(critical_items, overdue_orders, company_name)
            _send_telegram(ns, tg_text)
            tg_result = {'sent': True}
        except Exception as e:
            tg_result = {'error': str(e)}

    overall_sent = email_result.get('sent', False) or tg_result.get('sent', False)
    if overall_sent and not targeted():        # надіслане лише вибраним розклад команди не зсуває
        ns.last_alert_sent = timezone.now()
        ns.save(update_fields=['last_alert_sent'])

    return {
        'sent':     overall_sent,
        'critical': len(critical_items),
        'overdue':  len(overdue_orders),
        'email':    email_result,
        'telegram': tg_result,
    }


# ── Event-based notifications (real-time, triggered by signals) ────────────────

@for_event('sync_result')
def notify_sync_result(source: str, stats: dict, force_notify: bool = False):
    """
    Надсилає підсумок після синхронізації з деталями по кожному запису.

    source — назва джерела: 'DigiKey', 'Авто-трекінг відправлень', тощо
    stats  — dict:
        created  : int
        updated  : int
        errors   : list[str]
        changes  : list[dict]  — деталі змін:
            { order: str, client: str, old_status: str, new_status: str,
              tracking: str (опц.), extra: str (опц.) }
    """
    ns = _get_ns()
    if not ns:
        return

    send_email = ns.email_enabled and ns.sync_result_email
    send_tg    = ns.telegram_enabled and ns.sync_result_telegram
    if not send_email and not send_tg:
        return

    created  = stats.get("created", 0)
    updated  = stats.get("updated", 0)
    errors   = stats.get("errors", [])
    changes  = stats.get("changes", [])
    n_errors = len(errors) if isinstance(errors, list) else int(errors)

    if created == 0 and updated == 0 and n_errors == 0:
        if not force_notify and getattr(ns, 'sync_skip_if_no_changes', True):
            return

    now_str = timezone.localtime().strftime("%d.%m.%Y %H:%M")
    subject = f"⚙️ Minerva: {source} — {created} нових, {updated} оновлено"

    STATUS_COLORS_HEX = {
        'received':   '#2196f3',
        'processing': '#ff9800',
        'shipped':    '#1976d2',
        'delivered':  '#4caf50',
        'cancelled':  '#f44336',
        'in_transit': '#2196f3',
        'label_ready':'#ff9800',
        'submitted':  '#607d8b',
    }
    STATUS_UA = {
        'received':   'Отримано',
        'processing': 'В обробці',
        'shipped':    'Відправлено',
        'delivered':  'Доставлено',
        'cancelled':  'Скасовано',
        'in_transit': 'В дорозі',
        'label_ready':'Мітка готова',
        'submitted':  'Підтверджено',
    }

    if send_email:
        try:
            # ── summary row ──────────────────────────────────────────────────
            summary = ""
            for label, val, color in [
                ("Нових",    created,  "#4caf50"),
                ("Оновлено", updated,  "#2196f3"),
                ("Помилок",  n_errors, "#f44336"),
            ]:
                if val:
                    summary += (
                        f'<span style="display:inline-block;margin:0 8px 4px 0;'
                        f'background:#162030;padding:4px 12px;border-radius:12px;'
                        f'font-size:13px;color:{color};font-weight:700">'
                        f'{label}: {val}</span>'
                    )

            # ── changes table ─────────────────────────────────────────────────
            detail_html = ""
            if changes:
                rows = ""
                for i, ch in enumerate(changes):
                    bg       = "#1a2a38" if i % 2 == 0 else "#1e2a35"
                    new_col  = STATUS_COLORS_HEX.get(ch.get("new_status",""), "#c9d8e4")
                    old_lbl  = STATUS_UA.get(ch.get("old_status",""), ch.get("old_status","—"))
                    new_lbl  = STATUS_UA.get(ch.get("new_status",""), ch.get("new_status","—"))
                    tracking = ch.get("tracking","")
                    extra    = ch.get("extra","")
                    rows += (
                        f'<tr style="background:{bg}">'
                        f'<td style="padding:7px 12px;font-family:monospace;color:#64b5f6;white-space:nowrap">'
                        f'{esc(ch.get("order","—"))}</td>'
                        f'<td style="padding:7px 12px;color:#c9d8e4">{esc(ch.get("client","—"))}</td>'
                        f'<td style="padding:7px 12px;color:#607d8b;white-space:nowrap">'
                        f'{esc(old_lbl)} →</td>'
                        f'<td style="padding:7px 12px;font-weight:700;color:{new_col};white-space:nowrap">'
                        f'{esc(new_lbl)}</td>'
                        f'<td style="padding:7px 12px;font-family:monospace;color:#9aafbe;font-size:11px">'
                        f'{esc(tracking or extra or "")}</td>'
                        f'</tr>'
                    )
                detail_html = (
                    '<table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:12px">'
                    '<tr style="background:#0d1117;color:#607d8b;font-size:11px">'
                    '<th style="padding:6px 12px;text-align:left">Замовлення</th>'
                    '<th style="padding:6px 12px;text-align:left">Клієнт</th>'
                    '<th style="padding:6px 12px;text-align:left">Старий</th>'
                    '<th style="padding:6px 12px;text-align:left">Новий</th>'
                    '<th style="padding:6px 12px;text-align:left">Трекінг</th>'
                    '</tr>'
                    + rows +
                    '</table>'
                )

            html = (
                '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
                '<body style="font-family:Arial,sans-serif;background:#0d1117;margin:0;padding:16px">'
                '<div style="max-width:640px;margin:0 auto;background:#1e2a35;'
                'border-radius:8px;overflow:hidden;border:1px solid #2a3f52">'
                '<div style="background:#162030;padding:14px 20px;border-bottom:1px solid #2a3f52">'
                f'<div style="font-size:15px;font-weight:700;color:#c9d8e4">⚙️ {esc(source)}</div>'
                f'<div style="font-size:11px;color:#607d8b">Minerva · {now_str}</div>'
                '</div>'
                f'<div style="padding:14px 20px">{summary}{detail_html}</div>'
                '<div style="padding:10px 20px;border-top:1px solid #162030;'
                'font-size:11px;color:#455a64">Minerva Business Intelligence</div>'
                '</div></body></html>'
            )
            _send_event_email(ns, subject, html)
        except Exception as e:
            logger.warning('Сповіщення «%s» email не надіслано: %s', source, e)

    if send_tg:
        try:
            _cname = _get_company_name()
            lines = [f'🏛️ <b>{esc(_cname)}</b>', f'⚙️ <b>{esc(source)}</b>', f'<i>{now_str}</i>']
            if created:
                lines.append(f'➕ Нових: <b>{created}</b>')
            if updated:
                lines.append(f'🔄 Оновлено: <b>{updated}</b>')
            if n_errors:
                lines.append(f'❌ Помилок: <b>{n_errors}</b>')
            if changes:
                lines.append('')
                for ch in changes[:20]:   # обмеження Telegram
                    old_lbl = STATUS_UA.get(ch.get("old_status",""), ch.get("old_status","?"))
                    new_lbl = STATUS_UA.get(ch.get("new_status",""), ch.get("new_status","?"))
                    tracking = ch.get("tracking","")
                    extra    = ch.get("extra","")
                    line = (
                        f'<code>{esc(ch.get("order","—"))}</code> {esc(ch.get("client",""))}\n'
                        f'  {esc(old_lbl)} → <b>{esc(new_lbl)}</b>'
                    )
                    if tracking:
                        line += f'\n  🔍 <code>{esc(tracking)}</code>'
                    if extra:
                        line += f'\n  🔌 <i>{esc(extra)}</i>'
                    lines.append(line)
                if len(changes) > 20:
                    lines.append(f'<i>... і ще {len(changes)-20}</i>')
            _send_telegram(ns, '\n'.join(lines))
        except Exception as e:
            logger.warning('Сповіщення «%s» у Telegram не надіслано: %s', source, e)


@for_event('dk_auto_confirm')
def notify_digikey_auto_confirmed(sale, mode: str, raw_order: dict = None):
    """Надсилає сповіщення після успішного авто-підтвердження DigiKey замовлення."""
    ns = _get_ns()
    if not ns:
        return

    send_tg    = ns.telegram_enabled and getattr(ns, 'dk_auto_confirm_telegram', ns.new_order_telegram)
    send_email = ns.email_enabled    and getattr(ns, 'dk_auto_confirm_email',    ns.new_order_email)
    if not send_tg and not send_email:
        return

    MODE_LABELS = {
        'always':   'всі замовлення (always)',
        'in_stock': 'є на складі (in_stock)',
    }
    mode_label = MODE_LABELS.get(mode, mode)
    client = sale.client or sale.email or '—'
    now_str = timezone.localtime().strftime('%d.%m.%Y %H:%M')

    # Country label
    _COUNTRY_NAMES = {
        'AT':'Австрія','BE':'Бельгія','BG':'Болгарія','CH':'Швейцарія','CY':'Кіпр',
        'CZ':'Чехія','DE':'Німеччина','DK':'Данія','EE':'Естонія','ES':'Іспанія',
        'FI':'Фінляндія','FR':'Франція','GB':'Велика Британія','GR':'Греція',
        'HR':'Хорватія','HU':'Угорщина','IE':'Ірландія','IT':'Італія','LT':'Литва',
        'LU':'Люксембург','LV':'Латвія','MT':'Мальта','NL':'Нідерланди','NO':'Норвегія',
        'PL':'Польща','PT':'Португалія','RO':'Румунія','SE':'Швеція','SI':'Словенія',
        'SK':'Словаччина','UA':'Україна','US':'США','CA':'Канада','AU':'Австралія',
        'JP':'Японія','CN':'Китай','TR':'Туреччина',
    }
    _cc = (sale.addr_country or '').strip().upper()
    destination = _COUNTRY_NAMES.get(_cc, _cc)

    # Deadline
    deadline_str, days_left_str, days_left = '', '', None
    if sale.shipping_deadline:
        deadline_str = sale.shipping_deadline.strftime('%d.%m.%Y')
        days_left = (sale.shipping_deadline - timezone.now().date()).days
        days_left_str = (
            f'{days_left} дн.' if days_left > 1 else
            'Завтра ⚠️' if days_left == 1 else
            'Сьогодні! ⚠️' if days_left == 0 else
            f'Прострочено ({-days_left} дн.) 🔴'
        )

    # CRM order count
    crm_orders = None
    try:
        cust = sale.crm_customer
        if not cust:
            from crm.models import Customer as _Cust
            _cn = (sale.client or '').strip()
            if _cn:
                cust = (
                    _Cust.objects.filter(company__iexact=_cn).first()
                    or _Cust.objects.filter(name__iexact=_cn).first()
                )
        if cust:
            crm_orders = cust.total_orders()
    except Exception:
        pass

    # Collect product lines — prefer DB lines, fall back to raw DigiKey data
    lines_data = []
    try:
        for line in sale.lines.select_related('product').all():
            p = line.product
            img = ''
            try:
                img = _abs_url(p.image_display_url() or '') if p else ''
            except Exception:
                pass
            lines_data.append({
                'sku':       (p.sku if p else line.sku_raw) or '—',
                'name':      (p.name if p else '') or '—',
                'qty':       line.qty,
                'datasheet': (p.datasheet_url if p else '') or '',
                'image':     img,
                'in_stock':  None,
                'unit_price': float(line.unit_price or 0),
                'currency':  line.currency or '',
            })
    except Exception:
        pass

    # Fallback: build lines_data from raw DigiKey API response
    if not lines_data and raw_order:
        try:
            for detail in (raw_order.get('orderDetails') or []):
                sku  = (detail.get('supplierSku') or detail.get('manufacturerPartNumber') or '').strip()
                name = (detail.get('productDescription') or '').strip()
                qty  = detail.get('quantity') or detail.get('adjustedQuantity') or 0
                up   = detail.get('unitPrice')
                lines_data.append({
                    'sku':       sku or '—',
                    'name':      name or '—',
                    'qty':       qty,
                    'datasheet': '',
                    'image':     '',
                    'in_stock':  None,
                    'unit_price': float(up) if up else 0,
                    'currency':  sale.currency or '',
                })
        except Exception:
            pass

    # Total
    total_str = ''
    try:
        from django.db.models import Sum as _Sum
        t = sale.lines.aggregate(s=_Sum('total_price'))['s']
        if t:
            total_str = f'{t} {sale.currency or ""}'.strip()
        elif raw_order:
            t = raw_order.get('totalPrice')
            if t:
                total_str = f'{t} {sale.currency or ""}'.strip()
    except Exception:
        pass

    _inc_crm      = getattr(ns, 'notify_include_crm_count',  True)
    _inc_stock    = getattr(ns, 'notify_include_stock_info', True)
    _inc_deadline = getattr(ns, 'notify_include_deadline',   True)
    _inc_ds       = getattr(ns, 'notify_include_datasheet',  True)
    _inc_total    = getattr(ns, 'notify_include_total',      True)
    _inc_images   = getattr(ns, 'notify_include_images',     True)

    if send_tg:
        try:
            _cname = _get_company_name()
            tg = [f'🏛️ <b>{esc(_cname)}</b>']
            tg.append(f'✅ <b>DigiKey: авто-підтверджено</b> · <i>{now_str}</i>')
            tg.append('')
            tg.append(f'📋 <code>{esc(sale.order_number)}</code> · digikey')
            tg.append(f'👤 <b>{esc(client)}</b>')
            if _inc_crm and crm_orders is not None:
                tg.append(f'   📊 Замовлень всього: <b>{crm_orders}</b>')
            if destination:
                tg.append(f'📍 {esc(destination)}')
            if _inc_deadline and deadline_str:
                dl_warn = ' ⚠️' if days_left is not None and days_left <= 2 else ''
                tg.append(f'📦 Дедлайн: <b>{deadline_str}</b> ({days_left_str}){dl_warn}')
            if _inc_total and total_str:
                tg.append(f'💰 <b>{esc(total_str)}</b>')
            tg.append(f'🤖 <i>Підтверджено автоматично ({esc(mode_label)})</i>')

            if lines_data:
                tg.append('')
                tg.append('📦 <b>Товари:</b>')
                for ld in lines_data:
                    name_part = f' — {esc(ld["name"])}' if ld['name'] not in ('—', '', None) else ''
                    qty_val = ld["qty"] or 0
                    qty_str = str(int(qty_val)) if qty_val and float(qty_val) == int(float(qty_val)) else str(qty_val)
                    curr = esc(ld.get('currency', ''))
                    line_lines = [f'• <code>{esc(ld["sku"])}</code>{name_part}']
                    line_lines.append(f'   📦 × <b>{qty_str} шт</b>')
                    if ld.get('unit_price'):
                        line_lines.append(f'   💵 {ld["unit_price"]:.2f} {curr}/шт'.strip())
                    if _inc_ds and ld.get('datasheet'):
                        line_lines.append(f'   📄 <a href="{esc(ld["datasheet"])}">Datasheet</a>')
                    tg.append('\n'.join(line_lines))

            _send_telegram(ns, '\n'.join(tg))
            if _inc_images:
                _send_tg_images(ns, lines_data)
        except Exception as e:
            logger.warning('DigiKey авто-підтвердження %s: Telegram не надіслано: %s', sale.order_number, e)

    if send_email:
        try:
            lines_html = ''
            if lines_data:
                rows = ''
                for ld in lines_data:
                    ds = esc(ld.get('datasheet', ''))
                    sku_cell = (
                        f'<a href="{ds}" style="color:#1565c0;font-family:monospace;font-size:12px;'
                        f'text-decoration:none">{esc(ld["sku"])} 📄</a>'
                        if ds else
                        f'<span style="font-family:monospace;font-size:12px;color:#1565c0">{esc(ld["sku"])}</span>'
                    )
                    img_url = ld.get('image', '')
                    img_cell = (
                        f'<td style="padding:5px 8px;text-align:center;width:44px">'
                        f'<img src="{esc(img_url)}" width="38" height="38" style="object-fit:cover;'
                        f'border-radius:4px;display:block;margin:auto" onerror="this.style.display=\'none\'">'
                        f'</td>'
                        if img_url and img_url.startswith('http') else
                        '<td style="width:44px"></td>'
                    )
                    rows += (
                        f'<tr style="border-bottom:1px solid #eee">'
                        f'{img_cell}'
                        f'<td style="padding:5px 8px">{sku_cell}</td>'
                        f'<td style="padding:5px 8px;font-size:13px;color:#333">{esc(ld["name"])}</td>'
                        f'<td style="padding:5px 8px;text-align:center;color:#555">{esc(ld["qty"])}</td>'
                        f'</tr>'
                    )
                lines_html = (
                    '<div style="margin-top:12px"><b style="font-size:13px">📋 Товари:</b>'
                    '<table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:6px">'
                    '<tr style="background:#f0f4f8;color:#555;font-size:11px">'
                    '<th style="padding:5px 8px;width:44px"></th>'
                    '<th style="padding:5px 8px;text-align:left">SKU</th>'
                    '<th style="padding:5px 8px;text-align:left">Назва</th>'
                    '<th style="padding:5px 8px;text-align:center">К-сть</th>'
                    '</tr>' + rows + '</table></div>'
                )
            extra = (
                f'<br><b>🤖 Підтверджено:</b> автоматично системою'
                f' <span style="color:#555;font-size:12px">({esc(mode_label)})</span>'
                f'<br><b>Статус:</b> → <b style="color:#f57c00">В обробці</b>'
            )
            if lines_html:
                extra += f'<br>{lines_html}'
            html = _order_email_html(
                sale, '✅ DigiKey: авто-підтверджено', '#2e7d32', extra
            )
            _send_event_email(ns, f'✅ DigiKey авто-підтверджено: {sale.order_number}', html)
        except Exception as e:
            logger.warning('DigiKey авто-підтвердження %s: email не надіслано: %s', sale.order_number, e)


STATUS_LABELS = {
    'received':   'Отримано (нове)',
    'processing': 'В обробці',
    'shipped':    'Відправлено',
    'delivered':  'Доставлено',
    'cancelled':  'Скасовано',
}


def _get_ns():
    """Return NotificationSettings singleton or None."""
    try:
        from config.models import NotificationSettings
        return NotificationSettings.get()
    except Exception:
        return None


def _smtp_connection(ns):
    from django.core.mail import get_connection
    return get_connection(
        backend='core.smtp_utf8.EmailBackend',
        host=ns.email_host,
        port=ns.email_port,
        username=ns.email_host_user,
        password=ns.email_host_password,
        use_tls=ns.email_use_tls,
        use_ssl=ns.email_use_ssl,
        fail_silently=False,
    )


def _send_event_email(ns, subject, html_body):
    """Send a simple event email via SMTP (адреси — recipients: «Кому (email)» або вибрані в «Надіслати зараз»)."""
    from django.core.mail import EmailMultiAlternatives
    to = recipients(ns)
    if not to:
        return
    from_email = (ns.email_from or ns.email_host_user or 'noreply@minerva.local').strip()
    msg = EmailMultiAlternatives(
        subject=subject,
        body='',
        from_email=from_email,
        to=to,
        connection=_smtp_connection(ns),
    )
    msg.attach_alternative(outlook_safe(html_body), 'text/html')
    msg.send()


def _abs_url(url: str) -> str:
    """Make a relative /media/... URL absolute using the first HTTPS trusted origin."""
    if not url or url.startswith('http'):
        return url
    try:
        from django.conf import settings as _ds
        origins = getattr(_ds, 'CSRF_TRUSTED_ORIGINS', [])
        base = next((o for o in origins if o.startswith('https://')), '')
        if not base:
            base = next((o for o in origins if o.startswith('http://')), '')
        return base.rstrip('/') + url if base else url
    except Exception:
        return url


def _order_email_html(order, title, color, body_extra='', show_total: bool = True):
    """Compact HTML email block for a single order event (title, номер, клієнт, джерело — екрановані;
    body_extra — уже готовий HTML викликача, значення в ньому екранує викликач)."""
    now_str = timezone.localtime().strftime('%d.%m.%Y %H:%M')
    client  = order.client or order.email or '—'
    total   = ''
    if show_total:
        try:
            from django.db.models import Sum
            t = order.lines.aggregate(s=Sum('total_price'))['s']
            if t:
                total = f'<br><span style="color:#aaa">Сума: <b>{esc(t)} {esc(order.currency or "")}</b></span>'
        except Exception:
            pass
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
        '<body style="font-family:Arial,sans-serif;background:#f0f2f5;margin:0;padding:20px">'
        '<div style="max-width:580px;margin:0 auto;background:#fff;border-radius:8px;'
        'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.12)">'
        f'<div style="background:{color};color:#fff;padding:16px 24px">'
        f'<div style="font-size:17px;font-weight:700">{esc(title)}</div>'
        f'<div style="font-size:12px;opacity:.75">Minerva · {now_str}</div>'
        '</div>'
        '<div style="padding:16px 24px;font-size:14px;color:#333">'
        f'<b>Замовлення:</b> <code>{esc(order.order_number)}</code><br>'
        f'<b>Клієнт:</b> {esc(client)}<br>'
        f'<b>Джерело:</b> {esc(order.source)}'
        f'{total}'
        f'{body_extra}'
        '</div>'
        f'<div style="padding:10px 24px;background:#f5f5f5;font-size:12px;color:#999">'
        f'Minerva Business Intelligence — автоматичне сповіщення</div>'
        '</div></body></html>'
    )


@for_event('new_order')
def _payment_block(order) -> tuple[str, list[str]]:
    """Лист / Telegram «Нове замовлення»: 💳 оплата (спосіб · стан), 🧾 куди виставити рахунок (замовлення з сайту
    або з VAT ID), 📝 підсумок від сайту — sales/payment_info.py. → (HTML, рядки Telegram)."""
    try:
        from sales import payment_info as pi
        pay, inv, note = pi.payment(order), pi.invoice(order), pi.site_note(order)
    except Exception as e:  # noqa: BLE001 — лист про замовлення важливіший
        logger.warning('Нове замовлення %s: оплата / рахунок не прочитано: %s', order.order_number, e)
        return '', []
    html, tg = '', []
    if pay:
        html += (f'<br><b>💳 Оплата:</b> <b style="color:{pi.COLORS[pay["tone"]]}">{esc(pay["text"])}</b>'
                 + (f' · {esc(pay["reference"])}' if pay['reference'] else ''))
        tg.append(f'💳 <b>{esc(pay["text"])}</b>')
    if inv['from_site'] or inv['vat_id']:
        rate = inv['vat_rate']
        details = ' · '.join(x for x in (
            f'USt-IdNr: {inv["vat_id"]}' if inv['vat_id'] else '', inv['email'], inv['phone'],
            f'ПДВ {rate.normalize():f} %' if rate is not None else '') if x)
        html += ('<div style="margin-top:10px;padding:8px 10px;border:1px solid #e0e6ef;border-radius:6px;'
                 'background:#f7f9fc"><b>🧾 Рахунок на:</b><br>' + '<br>'.join(esc(x) for x in inv['lines'])
                 + (f'<br><span style="color:#555">{esc(details)}</span>' if details else '')
                 + (f'<br><b>🚚 Доставка на іншу адресу:</b> {esc(", ".join(pi.delivery_lines(order)))}'
                    if inv['separate'] else '')
                 + '</div>')
        tg.append('🧾 ' + esc(', '.join(inv['lines']))
                  + (f' · USt-IdNr {esc(inv["vat_id"])}' if inv['vat_id'] else ''))
    if note:
        html += f'<br><b>📝 Від сайту:</b> <span style="color:#555">{esc(note)}</span>'
    return html, tg


def notify_new_order(order, is_test: bool = False):
    """Send new-order notification via email and/or Telegram."""
    ns = _get_ns()
    if not ns:
        return

    send_email = ns.email_enabled and ns.new_order_email
    send_tg    = ns.telegram_enabled and ns.new_order_telegram
    if send_email and not is_test:
        from shop.bridge import webshop_duty
        if webshop_duty(order, 'team'):   # 🔁 лист команді про нове замовлення надсилає сайт; Telegram — як було
            send_email = False
    if not send_email and not send_tg:
        return

    client  = order.client or order.email or '—'
    subject = (
        f'🧪 ТЕСТ — Нове замовлення {order.order_number}'
        if is_test else
        f'🆕 Minerva: Нове замовлення {order.order_number}'
    )

    # ── Enriched data ───────────────────────────────────────────────────────
    lines_data = []
    _IT = _LP = None
    try:
        from inventory.models import InventoryTransaction as _IT, Product as _LP
    except Exception:
        pass
    try:
        order_lines = list(order.lines.select_related('product').all())
    except Exception:
        order_lines = []
    try:   # «є на складі»: доступно + те, що вже тримає це замовлення (своє списання — не нестача)
        from inventory.services.stock import order_lines_cover
        cover = order_lines_cover(order)
    except Exception:
        cover = {}
    for line in order_lines:
        try:
            product = getattr(line, 'product', None)
            if not product and _LP and getattr(line, 'sku_raw', None):
                product = _LP.objects.filter(sku=line.sku_raw).first()
            stock    = 0
            in_stock = None
            if line.pk in cover:
                stock    = int(cover[line.pk]['free'])
                in_stock = cover[line.pk]['free'] >= (line.qty or 0)
            img = ''
            if product:
                # Prefer external image_url (reachable by email clients + Telegram)
                ext_img = getattr(product, 'image_url', '') or ''
                if ext_img and ext_img.startswith('http'):
                    img = ext_img
                elif hasattr(product, 'image_display_url'):
                    try:
                        img = _abs_url(product.image_display_url() or '')
                    except Exception:
                        pass
            name_val = getattr(product, 'name', None) or ''
            if not name_val and product:
                name_val = getattr(product, 'description', None) or ''
            lines_data.append({
                'sku':        getattr(product, 'sku', None) or getattr(line, 'sku_raw', None) or '—',
                'name':       name_val or '—',
                'qty':        line.qty or 0,
                'stock':      stock,
                'in_stock':   in_stock,
                'datasheet':  getattr(product, 'datasheet_url', '') or '',
                'image':      img,
                'unit_price': float(line.unit_price or 0),
                'line_total': float(line.total_price or (
                    (line.unit_price or 0) * (line.qty or 0)
                )),
                'currency':   line.currency or getattr(order, 'currency', '') or '',
            })
        except Exception:
            pass

    # Deadline countdown
    deadline_str  = ''
    days_left_str = ''
    days_left     = None
    if order.shipping_deadline:
        deadline_str = order.shipping_deadline.strftime('%d.%m.%Y')
        days_left    = (order.shipping_deadline - timezone.now().date()).days
        if days_left > 1:
            days_left_str = f'{days_left} дн.'
        elif days_left == 1:
            days_left_str = 'Завтра ⚠️'
        elif days_left == 0:
            days_left_str = 'Сьогодні! ⚠️'
        else:
            days_left_str = f'Прострочено ({-days_left} дн.) 🔴'

    # Destination — full country name
    _COUNTRY_NAMES = {
        'AT':'Австрія','BE':'Бельгія','BG':'Болгарія','CH':'Швейцарія','CY':'Кіпр',
        'CZ':'Чехія','DE':'Німеччина','DK':'Данія','EE':'Естонія','ES':'Іспанія',
        'FI':'Фінляндія','FR':'Франція','GB':'Велика Британія','GR':'Греція',
        'HR':'Хорватія','HU':'Угорщина','IE':'Ірландія','IT':'Італія','LT':'Литва',
        'LU':'Люксембург','LV':'Латвія','MT':'Мальта','NL':'Нідерланди','NO':'Норвегія',
        'PL':'Польща','PT':'Португалія','RO':'Румунія','SE':'Швеція','SI':'Словенія',
        'SK':'Словаччина','UA':'Україна','US':'США','CA':'Канада','AU':'Австралія',
        'JP':'Японія','CN':'Китай','TR':'Туреччина',
    }
    _cc = (order.addr_country or '').strip().upper()
    destination = _COUNTRY_NAMES.get(_cc, _cc)

    # Total
    total_str = ''
    try:
        from django.db.models import Sum as _Sum
        t = order.lines.aggregate(s=_Sum('total_price'))['s']
        if t:
            currency  = getattr(order, 'currency', '') or ''
            total_str = f'{t:.2f} {currency}'.strip()
    except Exception:
        pass

    pay_html, pay_tg = _payment_block(order)

    # CRM: total orders from this customer
    crm_orders = None
    try:
        cust = order.crm_customer  # @property
        if not cust:
            from crm.models import Customer as _Cust
            _cn = (order.client or '').strip()
            if _cn:
                cust = (
                    _Cust.objects.filter(company__iexact=_cn).first()
                    or _Cust.objects.filter(name__iexact=_cn).first()
                    or _Cust.objects.filter(company__icontains=_cn).first()
                )
        if cust:
            crm_orders = cust.total_orders()
    except Exception:
        pass

    _inc_crm      = getattr(ns, 'notify_include_crm_count',  True)
    _inc_stock    = getattr(ns, 'notify_include_stock_info', True)
    _inc_deadline = getattr(ns, 'notify_include_deadline',   True)
    _inc_ds       = getattr(ns, 'notify_include_datasheet',  True)
    _inc_total    = getattr(ns, 'notify_include_total',      True)
    _inc_images   = getattr(ns, 'notify_include_images',     True)

    if send_email:
        try:
            # ── Products table ───────────────────────────────────────────────
            lines_html = ''
            if lines_data:
                rows = ''
                for ld in lines_data:
                    if _inc_stock and ld['in_stock'] is True:
                        stock_cell = f'<span style="color:#2e7d32;white-space:nowrap">✅ {ld["stock"]} шт</span>'
                    elif _inc_stock and ld['in_stock'] is False:
                        stock_cell = (
                            f'<span style="color:#c62828;white-space:nowrap">❌ {ld["stock"]} / {ld["qty"]} шт</span>'
                        )
                    else:
                        stock_cell = '—'
                    ds = esc(ld.get('datasheet', '')) if _inc_ds else ''
                    sku_cell = (
                        f'<a href="{ds}" style="color:#1565c0;font-family:monospace;font-size:12px;'
                        f'text-decoration:none" title="📄 Datasheet">{esc(ld["sku"])} 📄</a>'
                        if ds else
                        f'<span style="font-family:monospace;font-size:12px;color:#1565c0">{esc(ld["sku"])}</span>'
                    )
                    curr = esc(ld.get('currency', ''))
                    unit_str     = f'{ld["unit_price"]:.2f} {curr}'.strip() if ld.get('unit_price') else '—'
                    total_str_ld = f'{ld["line_total"]:.2f} {curr}'.strip() if ld.get('line_total') else '—'
                    qty_val_e = ld["qty"] or 0
                    qty_disp  = str(int(qty_val_e)) if float(qty_val_e) == int(float(qty_val_e)) else str(qty_val_e)
                    img_url = esc(_abs_url(ld.get('image', '')))
                    if img_url:
                        img_cell = (
                            f'<td style="padding:4px 8px;width:72px;vertical-align:middle">'
                            f'<span class="mv-img-wrap" style="position:relative;display:inline-block">'
                            f'<a href="{img_url}" target="_blank">'
                            f'<img src="{img_url}" width="60" height="60" class="mv-thumb"'
                            f' style="object-fit:cover;border-radius:6px;display:block;'
                            f'border:1px solid #e0e0e0;cursor:zoom-in"'
                            f' onerror="this.closest(\'td\').style.display=\'none\'">'
                            f'</a>'
                            f'<img src="{img_url}" class="mv-big" style="display:none">'
                            f'</span></td>'
                        )
                    else:
                        img_cell = '<td style="width:72px"></td>'
                    rows += (
                        f'<tr style="border-bottom:1px solid #eee">'
                        f'{img_cell}'
                        f'<td style="padding:6px 8px">{sku_cell}</td>'
                        f'<td style="padding:6px 8px;text-align:center;font-weight:600;color:#1565c0">{qty_disp} шт</td>'
                        f'<td style="padding:6px 8px;text-align:right;color:#555;white-space:nowrap">{unit_str}</td>'
                        f'<td style="padding:6px 8px;text-align:right;font-weight:600;white-space:nowrap">{total_str_ld}</td>'
                        f'<td style="padding:6px 8px;text-align:right;font-size:12px">{stock_cell}</td>'
                        f'</tr>'
                    )
                lines_html = (
                    '<style>'
                    '.mv-img-wrap:hover .mv-big{'
                    'display:block !important;'
                    'position:fixed !important;'
                    'top:50% !important;left:50% !important;'
                    'transform:translate(-50%,-50%) !important;'
                    'width:300px !important;height:300px !important;'
                    'object-fit:contain !important;background:#fff !important;'
                    'border-radius:12px !important;border:2px solid #ddd !important;'
                    'box-shadow:0 8px 40px rgba(0,0,0,.55) !important;'
                    'z-index:99999 !important;pointer-events:none !important}'
                    '.mv-thumb{transition:opacity .15s}'
                    '.mv-thumb:hover{opacity:.7}'
                    '</style>'
                    '<div style="margin-top:16px">'
                    '<b style="font-size:13px;color:#333">📋 Товари:</b>'
                    '<table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:6px;'
                    'border:1px solid #e8ecf0;border-radius:6px;overflow:hidden">'
                    '<tr style="background:#e8f0fe;color:#1565c0;font-size:11px;font-weight:600">'
                    '<th style="padding:6px 8px;width:72px"></th>'
                    '<th style="padding:6px 8px;text-align:left">SKU</th>'
                    '<th style="padding:6px 8px;text-align:center">К-сть</th>'
                    '<th style="padding:6px 8px;text-align:right">Ціна/шт</th>'
                    '<th style="padding:6px 8px;text-align:right">Сума</th>'
                    '<th style="padding:6px 8px;text-align:right">Склад</th>'
                    '</tr>'
                    + rows +
                    '</table></div>'
                )

            # ── Extra block ───────────────────────────────────────────────────
            meta = ''
            if _inc_total and total_str:
                meta += f'<br><b>💰 Сума:</b> <b style="color:#1565c0">{esc(total_str)}</b>'
            if _inc_crm and crm_orders is not None:
                meta += f'<br><b>📊 Замовлень від клієнта:</b> <b style="color:#1565c0">{crm_orders}</b>'
            if destination:
                meta += f'<br><b>📍 Куди:</b> {esc(destination)}'
            meta += pay_html          # 💳 оплата, 🧾 куди рахунок, 📝 від сайту (sales/payment_info.py)
            if _inc_deadline and deadline_str:
                dl_color = '#c62828' if days_left is not None and days_left <= 2 else '#2e7d32'
                meta += (
                    f'<br><b>📦 Дедлайн:</b> {deadline_str}'
                    + (f' <span style="color:{dl_color};font-weight:600">({days_left_str})</span>'
                       if days_left_str else '')
                )

            extra = meta + (f'<br>{lines_html}' if lines_html else '')

            title = '🆕 Нове замовлення'
            html = _order_email_html(order, title, '#1565c0', extra, show_total=False)
            _send_event_email(ns, subject, html)
        except Exception as e:
            logger.warning('Нове замовлення %s: email не надіслано: %s', order.order_number, e)

    if send_tg:
        try:
            _cname = _get_company_name()
            now_str = timezone.localtime().strftime('%d.%m.%Y %H:%M')
            tg = [f'🏛️ <b>{esc(_cname)}</b>']
            tg.append(f'🆕 <b>Нове замовлення</b> · <i>{now_str}</i>')
            tg.append('')

            # ── Order info ─────────────────────────────────────────────────
            tg.append(f'📋 <code>{esc(order.order_number)}</code> · {esc(order.source)}')
            tg.append(f'👤 <b>{esc(client)}</b>')
            if _inc_crm and crm_orders is not None:
                tg.append(f'   📊 Замовлень всього: <b>{crm_orders}</b>')
            if destination:
                tg.append(f'📍 {esc(destination)}')
            if _inc_deadline and deadline_str:
                dl_warn = ' ⚠️' if days_left is not None and days_left <= 2 else ''
                tg.append(f'📦 Дедлайн: <b>{deadline_str}</b> ({days_left_str}){dl_warn}')
            if _inc_total and total_str:
                tg.append(f'💰 <b>{esc(total_str)}</b>')
            tg.extend(pay_tg)

            # ── Products ───────────────────────────────────────────────────
            if lines_data:
                tg.append('')
                tg.append('📦 <b>Товари:</b>')
                for ld in lines_data:
                    icon = ('✅' if _inc_stock and ld['in_stock'] is True else
                            ('❌' if _inc_stock and ld['in_stock'] is False else '•'))
                    curr = esc(ld.get('currency', ''))
                    name_part = f' — {esc(ld["name"])}' if ld['name'] not in ('—', '', None) else ''
                    qty_val = ld["qty"] or 0
                    qty_str = str(int(qty_val)) if float(qty_val) == int(float(qty_val)) else str(qty_val)
                    lines = [f'{icon} <code>{esc(ld["sku"])}</code>{name_part}']
                    lines.append(f'   📦 × <b>{qty_str} шт</b>')
                    if ld.get('unit_price'):
                        lines.append(f'   💵 {ld["unit_price"]:.2f} {curr}/шт'.strip())
                    if _inc_stock and ld['in_stock'] is True:
                        lines.append(f'   🏪 склад: <b>{ld["stock"]} шт</b> ✅')
                    elif _inc_stock and ld['in_stock'] is False:
                        lines.append(f'   🏪 склад: <b>{ld["stock"]} шт</b> ❌')
                    if _inc_ds and ld.get('datasheet'):
                        lines.append(f'   📄 <a href="{esc(ld["datasheet"])}">Datasheet</a>')
                    tg.append('\n'.join(lines))

            _send_telegram(ns, '\n'.join(tg))
            if _inc_images:
                _send_tg_images(ns, lines_data)
        except Exception as e:
            logger.warning('Нове замовлення %s: Telegram не надіслано: %s', order.order_number, e)


@for_event('status_change')
def notify_status_change(order, old_status, new_status):
    """Send status-change notification via email and/or Telegram."""
    ns = _get_ns()
    if not ns:
        return

    # Check if this status transition is enabled
    status_notify_map = {
        'processing': ns.notify_on_processing,
        'shipped':    ns.notify_on_shipped,
        'delivered':  ns.notify_on_delivered,
        'cancelled':  ns.notify_on_cancelled,
    }
    if not status_notify_map.get(new_status, False):
        return

    send_email = ns.email_enabled and ns.status_change_email
    send_tg    = ns.telegram_enabled and ns.status_change_telegram
    if not send_email and not send_tg:
        return

    old_label = STATUS_LABELS.get(old_status, old_status)
    new_label = STATUS_LABELS.get(new_status, new_status)
    client    = order.client or order.email or '—'

    status_colors = {
        'processing': '#f57c00',
        'shipped':    '#1976d2',
        'delivered':  '#2e7d32',
        'cancelled':  '#c62828',
    }
    color   = status_colors.get(new_status, '#455a64')
    subject = f'🔄 Minerva: {order.order_number} → {new_label}'

    # Extra context: manual DigiKey confirm + product lines
    is_dk_manual = (
        new_status == 'processing'
        and 'digikey' in (getattr(order, 'source', '') or '').lower()
    )
    prod_lines_data = []
    if is_dk_manual:
        try:
            for line in order.lines.select_related('product').all():
                p = line.product
                prod_lines_data.append({
                    'sku':       (p.sku if p else line.sku_raw) or '—',
                    'name':      (p.name if p else '') or '—',
                    'qty':       line.qty,
                    'datasheet': (p.datasheet_url if p else '') or '',
                })
        except Exception:
            pass

    if send_email:
        try:
            extra = f'<br><b>Статус:</b> {esc(old_label)} → <b>{esc(new_label)}</b>'
            if is_dk_manual:
                extra += '<br><b>✋ Підтверджено:</b> вручну на DigiKey'
            if new_status == 'shipped' and order.tracking_number:
                extra += f'<br><b>Трекінг:</b> <code>{esc(order.tracking_number)}</code>'
            if prod_lines_data:
                rows = ''
                for ld in prod_lines_data:
                    ds = esc(ld.get('datasheet', ''))
                    sku_cell = (
                        f'<a href="{ds}" style="color:#1565c0;font-family:monospace;font-size:12px;'
                        f'text-decoration:none">{esc(ld["sku"])} 📄</a>'
                        if ds else
                        f'<span style="font-family:monospace;font-size:12px;color:#1565c0">{esc(ld["sku"])}</span>'
                    )
                    rows += (
                        f'<tr style="border-bottom:1px solid #eee">'
                        f'<td style="padding:5px 8px">{sku_cell}</td>'
                        f'<td style="padding:5px 8px;font-size:13px;color:#333">{esc(ld["name"])}</td>'
                        f'<td style="padding:5px 8px;text-align:center;color:#555">{esc(ld["qty"])}</td>'
                        f'</tr>'
                    )
                extra += (
                    '<div style="margin-top:12px"><b style="font-size:13px">📋 Товари:</b>'
                    '<table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:6px">'
                    '<tr style="background:#f0f4f8;color:#555;font-size:11px">'
                    '<th style="padding:5px 8px;text-align:left">SKU</th>'
                    '<th style="padding:5px 8px;text-align:left">Назва</th>'
                    '<th style="padding:5px 8px;text-align:center">К-сть</th>'
                    '</tr>' + rows + '</table></div>'
                )
            html = _order_email_html(order, f'🔄 {new_label}', color, extra)
            _send_event_email(ns, subject, html)
        except Exception as e:
            logger.warning('Статус %s: email не надіслано: %s', order.order_number, e)

    if send_tg:
        try:
            _cname = _get_company_name()
            lines = [
                f'🏛️ <b>{esc(_cname)}</b>',
                f'🔄 <b>Зміна статусу</b>',
                f'<code>{esc(order.order_number)}</code> · {esc(order.source)}',
                f'Клієнт: {esc(client)}',
                f'Статус: {esc(old_label)} → <b>{esc(new_label)}</b>',
            ]
            src = getattr(order, 'status_source', '') or ''
            if src:
                lines.append(f'🔌 Джерело: <i>{esc(src)}</i>')
            if is_dk_manual:
                lines.append('✋ Підтверджено вручну на DigiKey')
            if new_status == 'shipped' and order.tracking_number:
                lines.append(f'Трекінг: <code>{esc(order.tracking_number)}</code>')
            if prod_lines_data:
                lines.append('')
                lines.append('📋 <b>Товари:</b>')
                for ld in prod_lines_data:
                    line_txt = f'• <code>{esc(ld["sku"])}</code> {esc(ld["name"])} × {esc(ld["qty"])}'
                    if ld.get('datasheet'):
                        line_txt += f'\n  <a href="{esc(ld["datasheet"])}">📄 Datasheet</a>'
                    lines.append(line_txt)
            _send_telegram(ns, '\n'.join(lines))
        except Exception as e:
            logger.warning('Статус %s: Telegram не надіслано: %s', order.order_number, e)


# ── DigiKey listing published notification ────────────────────────────────────

def notify_dk_listings_published(promoted_listings: list):
    """Send Telegram/email when DigiKey approves staged listings.

    promoted_listings — list of DigiKeyListing instances just promoted to 'published'.
    Respects DigiKeyConfig.poll_notify_telegram / poll_notify_email flags.
    Email recipients: poll_notify_email_to (fallback: NotificationSettings.email_to).
    """
    if not promoted_listings:
        return

    try:
        from bots.models import DigiKeyConfig
        cfg = DigiKeyConfig.objects.filter(pk=1).first()
    except Exception:
        return

    if not cfg:
        return

    ns = _get_ns()

    send_tg    = cfg.poll_notify_telegram and ns and ns.telegram_enabled and bool(ns.telegram_bot_token) and bool(ns.telegram_chat_id)
    send_email = cfg.poll_notify_email    and ns and ns.email_enabled

    if not send_tg and not send_email:
        return

    now_str   = timezone.localtime().strftime('%d.%m.%Y %H:%M')
    _cname    = _get_company_name()
    count     = len(promoted_listings)

    # Build listing details
    sku_lines = []
    for lst in promoted_listings:
        sku = lst.product.sku if lst.product_id else f'pk={lst.pk}'
        name = (lst.product.name if lst.product_id else '') or ''
        offer = lst.dk_offer_id or '—'
        sku_lines.append({'sku': sku, 'name': name, 'offer': offer})

    if send_tg:
        try:
            tg = [
                f'🏛️ <b>{esc(_cname)}</b>',
                f'✅ <b>DigiKey: лістинг затверджено</b> · <i>{now_str}</i>',
                '',
                f'Затверджено: <b>{count}</b> лістинг{"ів" if count > 1 else ""}',
                '',
                '📋 <b>Товари:</b>',
            ]
            for item in sku_lines:
                name_part = f' — {esc(item["name"])}' if item['name'] else ''
                tg.append(f'• <code>{esc(item["sku"])}</code>{name_part}')
                tg.append(f'  Offer ID: <code>{esc(item["offer"])}</code>')
            tg.append('')
            tg.append(f'🔗 Статус: <b>⏳ Staged → ✅ Published</b>')
            _send_telegram(ns, '\n'.join(tg))
        except Exception as e:
            logger.warning('DigiKey лістинги: Telegram не надіслано: %s', e)

    if send_email:
        try:
            recipients_raw = cfg.poll_notify_email_to.strip() if cfg.poll_notify_email_to.strip() else (ns.email_to or '')
            recipients = [e.strip() for e in recipients_raw.split(',') if e.strip()]
            if not recipients:
                return

            subject = f'✅ DigiKey: затверджено {count} лістинг{"ів" if count > 1 else ""}'

            rows = ''
            for i, item in enumerate(sku_lines):
                bg = '#f9f9f9' if i % 2 == 0 else '#fff'
                rows += (
                    f'<tr style="background:{bg}">'
                    f'<td style="padding:8px 12px;font-family:monospace;font-weight:600;color:#1565c0">{esc(item["sku"])}</td>'
                    f'<td style="padding:8px 12px;color:#333">{esc(item["name"] or "—")}</td>'
                    f'<td style="padding:8px 12px;font-family:monospace;font-size:12px;color:#607d8b">{esc(item["offer"])}</td>'
                    f'</tr>'
                )

            html = (
                '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
                '<body style="font-family:Arial,sans-serif;background:#f0f2f5;margin:0;padding:20px">'
                '<div style="max-width:640px;margin:0 auto;background:#fff;border-radius:8px;'
                'overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.12)">'
                '<div style="background:#2e7d32;color:#fff;padding:16px 24px">'
                f'<div style="font-size:17px;font-weight:700">✅ DigiKey: лістинги затверджено</div>'
                f'<div style="font-size:12px;opacity:.75">{esc(_cname)} · {now_str}</div>'
                '</div>'
                '<div style="padding:16px 24px">'
                f'<p style="margin:0 0 12px;font-size:14px;color:#333">'
                f'DigiKey затвердив <b>{count}</b> лістинг{"ів" if count > 1 else ""} — статус змінено на <b style="color:#2e7d32">✅ Опубліковано</b>.</p>'
                '<table style="width:100%;border-collapse:collapse;font-size:13px">'
                '<tr style="background:#e8f5e9;color:#2e7d32;font-weight:600">'
                '<td style="padding:8px 12px;border-bottom:2px solid #a5d6a7">SKU</td>'
                '<td style="padding:8px 12px;border-bottom:2px solid #a5d6a7">Назва</td>'
                '<td style="padding:8px 12px;border-bottom:2px solid #a5d6a7">Offer ID</td>'
                '</tr>'
                + rows +
                '</table>'
                '</div>'
                '<div style="padding:12px 24px;border-top:1px solid #eee;font-size:12px;color:#999">'
                'Minerva Business Intelligence — DigiKey авто-перевірка статусу'
                '</div>'
                '</div></body></html>'
            )

            from django.core.mail import EmailMultiAlternatives
            from_email = (ns.email_from or ns.email_host_user or 'noreply@minerva.local').strip()
            msg = EmailMultiAlternatives(
                subject=subject,
                body=f'DigiKey затвердив {count} лістингів: ' + ', '.join(i["sku"] for i in sku_lines),
                from_email=from_email,
                to=recipients,
                connection=_smtp_connection(ns),
            )
            msg.attach_alternative(outlook_safe(html), 'text/html')
            msg.send()
        except Exception as e:
            logger.warning('DigiKey лістинги: email не надіслано: %s', e)


# ── Shipment status notifications ─────────────────────────────────────────────

_SHIPMENT_STATUS_LABELS = {
    'submitted':   'Передано перевізнику',
    'label_ready': 'Етикетка готова',
    'in_transit':  'В дорозі 🚚',
    'delivered':   'Доставлено ✅',
    'error':       'Помилка ❌',
    'cancelled':   'Скасовано',
}
_SHIPMENT_STATUS_COLORS = {
    'submitted':   '#1976d2',
    'label_ready': '#0288d1',
    'in_transit':  '#f57c00',
    'delivered':   '#2e7d32',
    'error':       '#c62828',
    'cancelled':   '#757575',
}


def incoming_message(shipment, out) -> dict:
    """«📥 Прийшла посилка PO-10 від Raynool …» — тема, рядки, позиції, підсумок дії й посилання (shipping/services/
    incoming.on_delivered)."""
    from inventory.models import InventorySettings
    po, mode, result, waiting = out.get("po"), out.get("mode"), out.get("result"), out.get("waiting") or []
    sender = (getattr(shipment, 'sender_company', '') or getattr(shipment, 'sender_name', '') or
              (str(po.supplier) if po is not None and po.supplier_id else '') or '—')
    when = shipment.delivered_at or timezone.now()
    head = f'📥 Прийшла посилка {po.code if po is not None else "#" + str(shipment.pk)} від {sender}'
    lines = [f'Доставлено: {timezone.localtime(when):%d.%m.%Y %H:%M}',
             f'Трекінг: {shipment.tracking_number or "—"} · {shipment.carrier or "—"}']
    items = []
    if po is not None:
        for line in po.lines.select_related('product'):
            sku = line.product.sku if line.product_id else (line.external_sku or line.description or '?')
            items.append(f'{sku} × {format(line.qty_ordered.normalize(), "f")}'
                         + (f' (отримано {format(line.qty_received.normalize(), "f")})' if line.qty_received else ''))
    if po is None:
        action = 'Посилка без закупівлі — перевірте, що прийшло.'
    elif out.get("error"):
        action = f'⚠️ Не оприбутковано: {out["error"]}'
    elif waiting:
        action = (f'⏳ До закупівлі ще {len(waiting)} посилок у дорозі — '
                  + ('оприбуткую, коли доставлять усі.' if mode == InventorySettings.INCOMING_RECEIVE
                     else 'позначу «прибуло», коли доставлять усі.'))
    elif result is not None and result.get("booked"):
        booked = ', '.join(f'{l.get("sku")} × {l.get("qty")}' for l in result.get("lines") or []) or 'нічого — уже отримано'
        action = f'✅ Оприбутковано на склад: {booked}. Перевірте кількість — недовкладення виправте на сторінці закупівлі.'
    elif result is not None:
        action = '📦 Закупівлю позначено «прибуло» — звірте кількість і оприбуткуйте на сторінці закупівлі.'
    elif po.status in ('received', 'cancelled'):
        action = f'Закупівля вже {po.get_status_display().lower()} — нічого не змінено.'
    else:
        action = '👉 Звірте кількість і оприбуткуйте на сторінці закупівлі.'
    path = (f'/admin/inventory/purchaseorder/{po.pk}/change/' if po is not None
            else f'/admin/shipping/shipment/{shipment.pk}/change/')
    try:
        from config.models import SystemSettings
        ss = SystemSettings.objects.filter(pk=1).first()
        link = (ss.site_url.rstrip('/') + path) if ss is not None and ss.site_domain else path
    except Exception:  # noqa: BLE001
        link = path
    return {'subject': head, 'head': head, 'lines': lines, 'items': items, 'action': action, 'link': link,
            'link_text': 'Відкрити закупівлю' if po is not None else 'Відкрити посилку'}


@for_event('incoming')
def notify_incoming_delivered(shipment, out, *, email=True, telegram=True):
    """📥 Вхідну посилку доставлено — лист і Telegram (адреси, SMTP і бот — «Налаштування → Сповіщення»)."""
    ns = _get_ns()
    if not ns:
        return
    send_email, send_tg = channels(ns, email and ns.email_enabled, telegram and ns.telegram_enabled)
    if not (send_email or send_tg):
        return
    m = incoming_message(shipment, out)
    if send_email:
        try:
            items = ''.join(f'<li>{esc(i)}</li>' for i in m['items'])
            html = (
                '<div style="font-family:sans-serif;max-width:560px;margin:0 auto;border:1px solid #e0e0e0;'
                'border-radius:8px;overflow:hidden"><div style="background:#2e7d32;padding:16px 20px">'
                f'<span style="color:#fff;font-size:18px;font-weight:700">{esc(m["head"])}</span></div>'
                '<div style="padding:20px;background:#fafafa;font-size:14px;line-height:1.7">'
                + '<br>'.join(esc(x) for x in m['lines'])
                + (f'<p style="margin:10px 0 4px"><b>Позиції закупівлі:</b></p><ul style="margin:0">{items}</ul>'
                   if items else '')
                + f'<p style="margin:12px 0"><b>{esc(m["action"])}</b></p>'
                f'<p><a href="{esc(m["link"])}">{esc(m["link_text"])} →</a></p></div></div>')
            _send_event_email(ns, m['subject'], html)
        except Exception as e:  # noqa: BLE001
            logger.warning('Вхідна посилка #%s: email не надіслано: %s', shipment.pk, e)
    if send_tg:
        try:
            text = (f'<b>{esc(m["head"])}</b>\n' + '\n'.join(esc(x) for x in m['lines'])
                    + ('\n\n' + '\n'.join(f'• {esc(i)}' for i in m['items'][:30]) if m['items'] else '')
                    + f'\n\n{esc(m["action"])}\n<a href="{esc(m["link"])}">{esc(m["link_text"])}</a>')
            _send_telegram(ns, tg_cut(text))
        except Exception as e:  # noqa: BLE001
            logger.warning('Вхідна посилка #%s: Telegram не надіслано: %s', shipment.pk, e)


def _site_base() -> str:
    """https://домен Minerva для посилань у листах ('' — домен не задано, посилання відносні)."""
    try:
        from config.models import SystemSettings
        ss = SystemSettings.objects.filter(pk=1).first()
        return ss.site_url.rstrip('/') if ss is not None and ss.site_domain else ''
    except Exception:  # noqa: BLE001
        return ''


def packaging_low_message(materials) -> dict:
    """Текст «📦 Мало коробок»: {subject, head, items: [{name, line, buy, link}], link} — для листа й Telegram."""
    base = _site_base()
    items = []
    for m in materials:
        line = f'на складі {m.stock_qty} шт · мінімум {m.effective_min} шт'
        if m.reorder_qty:
            line += f' · купити ≈ {m.reorder_qty} шт'
        items.append({'name': str(m), 'line': line, 'buy': m.buy_url or '',
                      'link': f'{base}/admin/shipping/packagingmaterial/{m.pk}/change/'})
    head = ('📦 Мало коробок — треба купити' if len(items) > 1
            else f'📦 Мало коробок: {items[0]["name"]} — треба купити' if items else '📦 Мало коробок')
    return {'subject': head, 'head': head, 'items': items,
            'link': f'{base}/admin/shipping/packagingmaterial/?stock=low'}


@for_event('packaging')
def notify_packaging_low(materials, *, email=True, telegram=True) -> list:
    """📦 Мало коробок (shipping/services/packaging_stock.py) — лист і Telegram (адреси й чати — «🗺 Хто що
    отримує», SMTP і бот — «Налаштування → Сповіщення»). → куди надіслано: ['лист', 'Telegram']."""
    ns = _get_ns()
    if not ns or not materials:
        return []
    send_email, send_tg = channels(ns, email and ns.email_enabled, telegram and ns.telegram_enabled)
    m = packaging_low_message(materials)
    sent = []
    if send_email:
        try:
            rows = ''.join(
                f'<tr><td style="padding:6px 8px;border-bottom:1px solid #eee"><a href="{esc(i["link"])}">'
                f'<b>{esc(i["name"])}</b></a><br><span style="color:#555">{esc(i["line"])}</span>'
                + (f'<br><a href="{esc(i["buy"])}">🛒 Де купувати</a>' if i['buy'] else '')
                + '</td></tr>' for i in m['items'])
            html = (
                '<div style="font-family:sans-serif;max-width:560px;margin:0 auto;border:1px solid #e0e0e0;'
                'border-radius:8px;overflow:hidden"><div style="background:#e65100;padding:16px 20px">'
                f'<span style="color:#fff;font-size:18px;font-weight:700">{esc(m["head"])}</span></div>'
                '<div style="padding:16px 20px;background:#fafafa;font-size:14px;line-height:1.6">'
                f'<table style="width:100%;border-collapse:collapse">{rows}</table>'
                f'<p style="margin:14px 0 0"><a href="{esc(m["link"])}">Усі коробки, яких мало →</a></p>'
                '</div></div>')
            _send_event_email(ns, m['subject'], html)
            if recipients(ns):
                sent.append('лист')
        except Exception as e:  # noqa: BLE001
            logger.warning('Мало коробок: email не надіслано: %s', e)
    if send_tg:
        try:
            text = (f'<b>{esc(m["head"])}</b>\n\n'
                    + '\n'.join(f'• <a href="{esc(i["link"])}">{esc(i["name"])}</a> — {esc(i["line"])}'
                                + (f' · <a href="{esc(i["buy"])}">де купувати</a>' if i['buy'] else '')
                                for i in m['items']))
            _send_telegram(ns, tg_cut(text))
            sent.append('Telegram')
        except Exception as e:  # noqa: BLE001
            logger.warning('Мало коробок: Telegram не надіслано: %s', e)
    return sent


PACKAGING_STATES = {   # стан коробки у звіті (shipping/services/packaging_stock.state_of): значок, текст, фон рядка
    'missing': ('⛔', 'Немає', '#ffebee', '#b71c1c'),
    'critical': ('⚠️', 'Мало', '#fff3e0', '#e65100'),
    'ok': ('✓', 'Є', '#ffffff', '#2e7d32'),
    'untracked': ('—', 'Без обліку', '#f5f5f5', '#616161'),
}


def packaging_report_message(rep) -> dict:
    """Звіт «📦 Залишки упаковки» (packaging_stock.report): {subject, head, summary, items, link} — лист і Telegram."""
    base = _site_base()
    c = rep['counts']
    items = []
    for r in rep['rows']:
        m, state = r['material'], r['state']
        icon, label, _bg, _fg = PACKAGING_STATES[state]
        todo = ''
        if state in ('missing', 'critical'):
            todo = f'купити ≈ {m.reorder_qty} шт' if m.reorder_qty else 'треба купити'
        items.append({
            'name': str(m), 'dims': m._dim_str(), 'state': state, 'icon': icon, 'label': label,
            'stock': f'{m.stock_qty} шт' if m.track_stock else '—',
            'min': (f'{m.effective_min} шт' + ('' if m.min_stock is not None else ' (загальний)'))
                   if m.track_stock and m.effective_min is not None else '—',
            'todo': todo, 'buy': m.buy_url or '', 'archived': not m.is_active,
            'link': f'{base}/admin/shipping/packagingmaterial/{m.pk}/change/'})
    parts = [f'⛔ немає {c["missing"]}' if c['missing'] else '', f'⚠️ мало {c["critical"]}' if c['critical'] else '']
    parts = [p for p in parts if p]
    head = '📦 Залишки упаковки: ' + (' · '.join(parts) if parts else 'усе є')
    summary = ' · '.join(p for p in (
        f'⛔ Немає: {c["missing"]}', f'⚠️ Мало: {c["critical"]}', f'✓ Є: {c["ok"]}',
        f'— Без обліку: {c["untracked"]}' if c['untracked'] else '') if p)
    when = timezone.localtime(rep['at']).strftime('%d.%m.%Y %H:%M')
    return {'subject': head, 'head': head, 'summary': summary, 'when': when, 'items': items,
            'link': f'{base}/admin/shipping/packagingmaterial/'}


def packaging_report_html(m) -> str:
    """HTML листа «📦 Залишки упаковки» (значення екрановано)."""
    cell = 'padding:6px 8px;border-bottom:1px solid #e0e0e0;color:#212121'
    rows = []
    for i in m['items']:
        _icon, _label, bg, fg = PACKAGING_STATES[i['state']]
        todo = esc(i['todo']) + (f'<br><a href="{esc(i["buy"])}">🛒 Де купувати</a>' if i['buy'] else '')
        rows.append(
            f'<tr style="background:{bg}"><td style="{cell}"><a href="{esc(i["link"])}" style="color:#0d47a1">'
            f'<b>{esc(i["name"])}</b></a>' + (' <span style="color:#757575">(в архіві)</span>' if i['archived'] else '')
            + f'<br><span style="color:#616161;font-size:12px">{esc(i["dims"])}</span></td>'
            f'<td style="{cell};text-align:right;white-space:nowrap"><b>{esc(i["stock"])}</b></td>'
            f'<td style="{cell};text-align:right;white-space:nowrap">{esc(i["min"])}</td>'
            f'<td style="{cell};white-space:nowrap;color:{fg}"><b>{esc(i["icon"])} {esc(i["label"])}</b></td>'
            f'<td style="{cell};font-size:12px">{todo}</td></tr>')
    th = 'padding:6px 8px;text-align:left;border-bottom:2px solid #bdbdbd;color:#424242;font-size:12px'
    color = '#b71c1c' if any(i['state'] == 'missing' for i in m['items']) else (
        '#e65100' if any(i['state'] == 'critical' for i in m['items']) else '#2e7d32')
    return (
        '<html><head></head><body style="font-family:Arial,sans-serif">'
        '<div style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto;border:1px solid #e0e0e0;'
        f'border-radius:8px;overflow:hidden"><div style="background:{color};padding:16px 20px">'
        f'<span style="color:#fff;font-size:18px;font-weight:700">{esc(m["head"])}</span><br>'
        f'<span style="color:#fff;font-size:12px">{esc(m["when"])}</span></div>'
        '<div style="padding:16px 20px;background:#fafafa;font-size:14px;line-height:1.5">'
        f'<p style="margin:0 0 12px;color:#212121"><b>{esc(m["summary"])}</b></p>'
        '<table style="width:100%;border-collapse:collapse">'
        f'<tr><th style="{th}">Коробка</th><th style="{th};text-align:right">На складі</th>'
        f'<th style="{th};text-align:right">Мінімум</th><th style="{th}">Стан</th><th style="{th}">Що робити</th></tr>'
        + ''.join(rows) + '</table>'
        f'<p style="margin:14px 0 0"><a href="{esc(m["link"])}" style="color:#0d47a1">Пакувальні матеріали в Minerva →</a>'
        '</p></div></div></body></html>')


@for_event('packaging')
def send_packaging_report(rep, *, email=True, telegram=True) -> list:
    """📦 Звіт про залишки упаковки (shipping/services/packaging_stock.report) — лист і Telegram; викликається з
    send_only_to (вибрані людиною адреси). → куди надіслано: ['лист', 'Telegram']."""
    ns = _get_ns()
    if not ns or not rep['rows']:
        return []
    send_email, send_tg = channels(ns, email and ns.email_enabled, telegram and ns.telegram_enabled)
    m = packaging_report_message(rep)
    sent = []
    if send_email and recipients(ns):
        try:
            _send_event_email(ns, m['subject'], packaging_report_html(m))
            sent.append('лист')
        except Exception as e:  # noqa: BLE001
            logger.warning('Звіт про залишки упаковки: email не надіслано: %s', e)
    if send_tg:
        try:
            lines = []
            for i in m['items']:
                line = f'{esc(i["icon"])} <a href="{esc(i["link"])}">{esc(i["name"])}</a> — {esc(i["stock"])}'
                if i['min'] != '—':
                    line += f' (мін. {esc(i["min"])})'
                if i['todo']:
                    line += f' · {esc(i["todo"])}'
                if i['buy']:
                    line += f' · <a href="{esc(i["buy"])}">де купувати</a>'
                lines.append(line)
            _send_telegram(ns, tg_cut(f'<b>{esc(m["head"])}</b>\n{esc(m["summary"])}\n\n' + '\n'.join(lines)))
            sent.append('Telegram')
        except Exception as e:  # noqa: BLE001
            logger.warning('Звіт про залишки упаковки: Telegram не надіслано: %s', e)
    return sent


@for_event(lambda shipment, *a, **kw: '' if getattr(shipment, 'jlc_order_id', None) else 'shipment')
def notify_shipment_status(shipment, old_status, new_status):
    """Send notification when Shipment status changes."""
    ns = _get_ns()
    if not ns:
        return

    is_jlc = bool(getattr(shipment, 'jlc_order_id', None))

    if is_jlc:
        # Use JLCConfig notification flags (настроюються в /admin/jlcpcb/jlcconfig/)
        try:
            from jlcpcb.models import JLCConfig
            jlc_cfg = JLCConfig.get()
        except Exception:
            jlc_cfg = None

        if jlc_cfg:
            if new_status == 'delivered' and not jlc_cfg.notify_on_delivered:
                return
            if new_status != 'delivered' and not jlc_cfg.notify_on_status_change:
                return
            send_email = ns.email_enabled and jlc_cfg.notify_email
            send_tg    = ns.telegram_enabled and jlc_cfg.notify_telegram
            jlc_tg_chat = jlc_cfg.telegram_personal_chat_id or None
        else:
            send_email = False
            send_tg    = ns.telegram_enabled
            jlc_tg_chat = None
    else:
        if new_status == 'delivered' and getattr(shipment, 'direction', 'out') == 'in':
            try:   # 📥 вхідна посилка — своє повідомлення з закупівлею (notify_incoming_delivered)
                from inventory.models import InventorySettings
                if InventorySettings.get().incoming_delivered != InventorySettings.INCOMING_OFF:
                    return
            except Exception:  # noqa: BLE001
                pass
        flag_map = {
            'submitted':   getattr(ns, 'shipment_on_submitted',   False),
            'label_ready': getattr(ns, 'shipment_on_label_ready', False),
            'in_transit':  getattr(ns, 'shipment_on_in_transit',  True),
            'delivered':   getattr(ns, 'shipment_on_delivered',   True),
            'error':       getattr(ns, 'shipment_on_error',       True),
            'cancelled':   getattr(ns, 'shipment_on_cancelled',   False),
        }
        if not flag_map.get(new_status, False):
            return
        send_email  = ns.email_enabled and getattr(ns, 'shipment_email', False)
        send_tg     = ns.telegram_enabled and getattr(ns, 'shipment_telegram', True)
        jlc_tg_chat = None

    if not send_email and not send_tg:
        return

    new_label = _SHIPMENT_STATUS_LABELS.get(new_status, new_status)
    old_label = _SHIPMENT_STATUS_LABELS.get(old_status, old_status)
    color     = _SHIPMENT_STATUS_COLORS.get(new_status, '#333')

    recipient = (getattr(shipment, 'recipient_name', '') or
                 getattr(shipment, 'recipient_company', '') or '—')
    carrier   = str(getattr(shipment, 'carrier', '') or '—')
    tracking  = getattr(shipment, 'tracking_number', '') or ''
    country   = getattr(shipment, 'recipient_country', '') or ''
    order_num = ''
    jlc_info  = ''
    try:
        if shipment.order:
            order_num = shipment.order.order_number or ''
    except Exception:
        pass
    try:
        if is_jlc:
            jlc = shipment.jlc_order
            jlc_info = jlc.jlc_order_number or jlc.jlc_order_id or ''
    except Exception:
        pass

    if send_email:
        try:
            _cname  = _get_company_name()
            from django.utils import timezone as _tz
            now_str = _tz.localtime().strftime('%d.%m.%Y %H:%M')
            subject = f'{"🏭 JLCPCB" if jlc_info else "📦"} Відправлення #{shipment.pk}: {new_label}'
            rows = f'<br><b>Статус:</b> {esc(old_label)} → <b style="color:{color}">{esc(new_label)}</b>'
            if jlc_info:
                rows += f'<br><b>🏭 JLCPCB замовлення:</b> <code>{esc(jlc_info)}</code>'
            if order_num:
                rows += f'<br><b>Замовлення:</b> {esc(order_num)}'
            rows += f'<br><b>Отримувач:</b> {esc(recipient)}'
            if country:
                rows += f'<br><b>Країна:</b> {esc(country)}'
            rows += f'<br><b>Перевізник:</b> {esc(carrier)}'
            if tracking:
                rows += (f'<br><b>Трекінг:</b> '
                         f'<code style="font-family:monospace">{esc(tracking)}</code>')
            clabel = getattr(shipment, 'carrier_status_label', '') or ''
            if clabel:
                rows += f'<br><b>Статус перевізника:</b> {esc(clabel)}'
            eta = getattr(shipment, 'carrier_eta', None)
            if eta:
                rows += f'<br><b>Очікувана доставка:</b> {eta.strftime("%d.%m.%Y")}'
            html = (
                f'<div style="font-family:sans-serif;max-width:560px;margin:0 auto;'
                f'border:1px solid #e0e0e0;border-radius:8px;overflow:hidden">'
                f'<div style="background:{color};padding:16px 20px">'
                f'<span style="color:#fff;font-size:18px;font-weight:700">📦 {esc(new_label)}</span>'
                f'</div>'
                f'<div style="padding:20px;background:#fafafa">'
                f'<p style="margin:0 0 4px;font-size:13px;color:#555">{esc(_cname)} · {now_str}</p>'
                f'<hr style="border:none;border-top:1px solid #e0e0e0;margin:10px 0">'
                f'<p style="font-size:14px;line-height:1.8;margin:0">{rows}</p>'
                f'</div></div>'
            )
            _send_event_email(ns, subject, html)
        except Exception as e:
            logger.warning('Відправлення #%s: email не надіслано: %s', shipment.pk, e)

    if send_tg:
        try:
            _cname  = _get_company_name()
            from django.utils import timezone as _tz
            now_str = _tz.localtime().strftime('%d.%m.%Y %H:%M')
            lines = [
                f'🏛️ <b>{esc(_cname)}</b>',
                f'📦 <b>Відправлення #{shipment.pk}</b> · <i>{now_str}</i>',
                '',
                f'Статус: {esc(old_label)} → <b>{esc(new_label)}</b>',
            ]
            if jlc_info:
                lines.append(f'🏭 JLCPCB: <code>{esc(jlc_info)}</code>')
            if order_num:
                lines.append(f'🛒 Замовлення: <code>{esc(order_num)}</code>')
            lines.append(f'👤 {esc(recipient)}')
            if country:
                lines.append(f'📍 {esc(country)}')
            lines.append(f'🚚 {esc(carrier)}')
            if tracking:
                lines.append(f'🔎 Трекінг: <code>{esc(tracking)}</code>')
            clabel = getattr(shipment, 'carrier_status_label', '') or ''
            if clabel:
                lines.append(f'ℹ️ {esc(clabel)}')
            eta = getattr(shipment, 'carrier_eta', None)
            if eta:
                lines.append(f'📅 ETA: <b>{eta.strftime("%d.%m.%Y")}</b>')
            if jlc_tg_chat:
                _send_telegram(ns, '\n'.join(lines), chat_id_override=jlc_tg_chat)
            else:
                _send_telegram(ns, '\n'.join(lines))
        except Exception as e:
            logger.warning('Відправлення #%s: Telegram не надіслано: %s', shipment.pk, e)


def send_order_confirm_notification(order):
    """Send order-received confirmation email to customer.
    Called on auto-send (import/create) or manually via notify_order_confirm_view.
    Respects order_confirm_notify_sources filter."""
    ns = _get_ns()
    if not ns:
        return False
    if not getattr(ns, 'order_confirm_notify_enabled', False):
        return False
    if not ns.email_enabled:
        return False

    allowed_srcs = [s.strip() for s in (getattr(ns, 'order_confirm_notify_sources', '') or '').split(',') if s.strip()]
    if allowed_srcs and (order.source not in allowed_srcs):
        return False
    from shop.bridge import webshop_duty
    if webshop_duty(order, 'OC'):   # 🔁 підтвердження цього замовлення надсилає сайт магазину
        return False

    from .notify_routes import blocked, order_address
    to_email = order_address(order)
    if not to_email:
        return False
    if blocked(ns, to_email):
        logger.info('Підтвердження замовлення %s: %s у списку «🚫 Не надсилати клієнтам»', order.order_number, to_email)
        return False

    customer_name = (getattr(order, 'ship_name', '') or getattr(order, 'client', '') or getattr(order, 'contact_name', '') or '').strip()
    order_date    = order.order_date.strftime('%d.%m.%Y') if order.order_date else ''

    try:
        lines_qs = order.lines.select_related('product').all()
    except Exception:
        lines_qs = []
    items_lines = []
    for line in lines_qs:
        sku = getattr(line, 'sku_raw', '') or (line.product.sku if line.product else '')
        qty = line.qty
        try:
            qty = int(qty) if qty == int(qty) else qty
        except Exception:
            pass
        items_lines.append(f'• {sku} — {qty} pcs.')
    items_str = '\n'.join(items_lines) if items_lines else '—'

    def _render(tmpl, e=lambda v: v):
        return (tmpl
                .replace('{order_number}', e(order.order_number or ''))
                .replace('{customer_name}', e(customer_name))
                .replace('{order_date}', e(order_date))
                .replace('{items}', e(items_str)))

    subject   = _render(getattr(ns, 'order_confirm_notify_subject', '') or '')
    body_text = _render(getattr(ns, 'order_confirm_notify_body', '') or '')
    body_html = _render(getattr(ns, 'order_confirm_notify_body', '') or '', esc)
    cc_str    = (getattr(ns, 'order_confirm_notify_cc', '') or '').strip()

    if not subject or not body_text:
        return False

    try:
        from . import customer_mail
        html_body = ('<html><body style="font-family:sans-serif;font-size:14px;line-height:1.7">'
                     + body_html.replace('\n', '<br>') + '</body></html>')
        # з адреси, вибраної в «👤 Клієнтам — з адреси» (SMTP сповіщень або скринька пошти Minerva)
        customer_mail.send(ns, 'confirm', [to_email], subject, body_text, outlook_safe(html_body),
                           cc=customer_mail.cc_list(cc_str))
        from django.utils import timezone as _tz
        from sales.models import SalesOrder
        SalesOrder.objects.filter(pk=order.pk).update(order_confirm_sent_at=_tz.now())
        return True
    except Exception as e:
        logger.warning('Підтвердження замовлення %s клієнту не надіслано: %s', order.order_number, e)
        return False


# ── Shipment notification to customer ─────────────────────────────────────────

_EU_COUNTRIES = {
    'AT','BE','BG','CY','CZ','DE','DK','EE','ES','FI',
    'FR','GR','HR','HU','IE','IT','LT','LU','LV','MT',
    'NL','PL','PT','RO','SE','SI','SK',
}


def ship_mail_context(order, shipment=None) -> tuple:
    """Змінні шаблону листа клієнту про відправку → (ctx, посилка або None, доповнення до теми).

    Замовлення, відправлене частинами (shipping/services/parcels.py), — лист про посилку: її трек-номер і
    перевізник, у {items} — лише її вміст і примітка «partial shipment n of m, still to follow …» (або «final
    parcel»), до теми — « — partial shipment 1/2». Без посилок — як завжди, про все замовлення."""
    tracking = (order.tracking_number or '').strip()
    carrier  = (order.shipping_courier or '').strip()
    lines = order.lines.select_related('product').all() if hasattr(order, 'lines') else []
    items_text = '\n'.join(
        '• {} — {} pcs.'.format(
            l.sku_raw or (l.product.sku if l.product else ''), int(l.qty)
        )
        for l in lines
    ) or '—'
    parcel, suffix = None, ''
    try:
        from shipping.services import parcels as _parcels
        parcel = _parcels.current_parcel(order, shipment)
        part = _parcels.mail_parts(order, parcel) if parcel is not None else None
    except Exception as e:  # noqa: BLE001 — без посилок лист як завжди
        logger.warning('Посилки для листа клієнту %s: %s', order.pk, e)
        part = None
    if part:
        items_text = part['items']
        tracking = part['tracking'] or tracking
        carrier = part['carrier'] or carrier
        suffix = part['subject_suffix']
    elif parcel is not None and (parcel.tracking_number or '').strip():
        tracking = parcel.tracking_number.strip()
    elif shipment is not None and getattr(shipment, 'order_id', None) == order.pk:
        # лист зі сторінки відправлення (усе замовлення однією посилкою) — її трек-номер і перевізник
        tracking = (shipment.tracking_number or '').strip() or tracking
        if shipment.carrier_id:
            carrier = shipment.carrier.get_carrier_type_display() or carrier
    shipped = order.shipped_at
    if not shipped and shipment is not None:
        shipped = getattr(shipment, 'submitted_at', None)
    country = (order.addr_country or '').strip().upper()
    addr_parts = filter(None, [
        getattr(order, 'ship_name', '') or order.client,
        getattr(order, 'addr_street', '') or getattr(order, 'shipping_address', ''),
        ('{} {}'.format(
            getattr(order, 'addr_zip', '') or '',
            getattr(order, 'addr_city', '') or ''
        )).strip(),
        country,
    ])
    ctx = {
        'order_number':    order.order_number or str(order.pk),
        'customer_name':   (getattr(order, 'ship_name', '') or order.client or
                            getattr(order, 'contact_name', '') or '').strip(),
        'tracking_number': tracking,
        'carrier':         carrier,
        'shipped_date':    shipped.strftime('%d.%m.%Y') if shipped else '',
        'items':           items_text,
        'ship_address':    '\n'.join(addr_parts),
    }
    return ctx, parcel, suffix


def mark_ship_mail_sent(order, parcel=None) -> None:
    """Лист клієнту про відправку надіслано: замовлення (ship_notify_sent_at) і посилка (customer_notified_at)."""
    from django.utils import timezone as _tz
    from sales.models import SalesOrder
    now = _tz.now()
    SalesOrder.objects.filter(pk=order.pk).update(ship_notify_sent_at=now)
    if parcel is not None:
        from shipping.models import Shipment
        Shipment.objects.filter(pk=parcel.pk).update(customer_notified_at=now)


def send_ship_notification(order, shipment=None) -> bool:
    """Send shipment notification email to customer.

    Uses EU or non-EU template based on order.addr_country.
    Order shipped in parts: the mail is about the parcel (shipment, or the newest one not yet mailed) — its
    tracking number, its contents and what still follows (ship_mail_context).
    Sets order.ship_notify_sent_at (and the parcel's customer_notified_at) on success.
    Returns True on success, False on failure.
    """
    try:
        from config.models import NotificationSettings as _NS
        ns = _NS.get()
    except Exception:
        return False

    if not ns.email_enabled:
        return False

    to_email = (getattr(order, 'ship_email', '') or order.email or '').strip()
    if not to_email:
        return False
    from .notify_routes import blocked
    if blocked(ns, to_email):
        logger.info('Лист про відправку %s: %s у списку «🚫 Не надсилати клієнтам»', order.order_number, to_email)
        return False

    country     = (order.addr_country or '').strip().upper()
    is_eu       = country in _EU_COUNTRIES
    ctx, parcel, subject_suffix = ship_mail_context(order, shipment)

    def _render(tpl, values=ctx):
        try:
            return (tpl or '').format(**values)
        except (KeyError, IndexError, ValueError):
            return tpl or ''

    body_tpl = ns.customer_notify_body if is_eu else (
        getattr(ns, 'customer_notify_body_noneu', '') or ns.customer_notify_body
    )
    subject   = _render(ns.customer_notify_subject) + subject_suffix
    body_text = _render(body_tpl)
    body_html = _render(body_tpl, {k: esc(v) for k, v in ctx.items()})
    cc_str    = (getattr(ns, 'customer_notify_cc', '') or '').strip()

    if not subject or not body_text:
        return False

    try:
        from . import customer_mail
        html_body = ('<html><body style="font-family:sans-serif;font-size:14px;line-height:1.7">'
                     + body_html.replace('\n', '<br>') + '</body></html>')
        # з адреси, вибраної в «👤 Клієнтам — з адреси» (SMTP сповіщень або скринька пошти Minerva)
        customer_mail.send(ns, 'ship', [to_email], subject, body_text, outlook_safe(html_body),
                           cc=customer_mail.cc_list(cc_str))

        mark_ship_mail_sent(order, parcel)
        return True
    except Exception as e:
        logger.warning('Лист клієнту про відправку %s не надіслано: %s', order.order_number, e)
        return False
