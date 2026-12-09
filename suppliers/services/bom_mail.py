"""✉️ Надіслати листом — BOM і розрахунок Mouser з оцінки BOM.

Лист — зі скриньки людини в Minerva (та сама, що відкриває «✏️ Написати»: `email_assistant.views._get_account`):
- `preview` — що буде в листі: від кого, тема й текст мовою листа (`LANGS`: de / en / uk — підсумок тиражів з
  `bom.plan`), підпис скриньки (як його допише SMTPClient), вкладення з назвами й розмірами;
- `files` — вкладення (`ATTACH`): «bom» — BOM як позиції оцінки (`bom_xlsx`), «estimate» — розрахунок
  (`bom_columns.estimate_xlsx` з колонками людини, назви колонок мовою листа), «upload» — файл для mouser.de на
  тираж (`mouser_cart.xlsx_bytes`, колонки людини); назви — `bom.file_name`;
- `draft` — чернетка (`EmailDraft`, файли — `attachments.store_file`) → «✏️ Написати» `/email/compose/?draft=`;
- `send` — одразу через SMTPClient (підпис скриньки допише він), копія в «Надіслані» й гілку — `rfq.store_sent`.
Адреси — `clean_addresses` (кожна — справжня адреса, інакше BomMailError).
"""
from __future__ import annotations

import html
import io
import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from suppliers.services import bom, bom_columns, mouser_cart

LANGS = ("de", "en", "uk")
LANG_NAMES = {"de": "Deutsch", "en": "English", "uk": "Українська"}
ATTACH = ("bom", "estimate", "upload")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_ADDRESSES = 20

TEXT = {
    "uk": {"subject": "BOM «{name}» — розрахунок Mouser",
           "hello": "Добрий день!",
           "intro": "Надсилаю BOM «{name}» і розрахунок за цінами Mouser ({date}, {cur}):",
           "intro_only": "Надсилаю BOM «{name}».",
           "run": "• {b} шт: {total} {cur} (за 1 шт {per} {cur})",
           "missing": " — без ціни позицій: {n}",
           "eta": " · постачання: {text}",
           "counts": "Позицій: {lines} · знайдено на Mouser: {found} · не знайдено: {none}",
           "obsolete": " · застарілих: {n}",
           "swaps": "Взято замість оригіналу з BOM ({n}):",
           "note": "Позиції без ціни в суми не входять.",
           "files": "У вкладенні:",
           "f_bom": "BOM — позиції, MPN, виробник, опис, позначення, кількість",
           "f_estimate": "розрахунок — ціни Mouser за ступенями для кожного тиражу",
           "f_upload": "файл для mouser.de (BOM Tool) на {b} шт",
           "bye": "З повагою"},
    "de": {"subject": "BOM „{name}“ – Kalkulation mit Mouser-Preisen",
           "hello": "Guten Tag,",
           "intro": "anbei die Stückliste (BOM) „{name}“ und die Kalkulation mit Mouser-Preisen (Stand {date}, {cur}):",
           "intro_only": "anbei die Stückliste (BOM) „{name}“.",
           "run": "• {b} Stk: {total} {cur} ({per} {cur} pro Stück)",
           "missing": " – ohne Preis: {n} Pos.",
           "eta": " · Verfügbarkeit: {text}",
           "counts": "Positionen: {lines} · bei Mouser gefunden: {found} · nicht gefunden: {none}",
           "obsolete": " · abgekündigt: {n}",
           "swaps": "Statt Original aus der Stückliste verwendet ({n}):",
           "note": "Positionen ohne Preis sind in den Summen nicht enthalten.",
           "files": "Im Anhang:",
           "f_bom": "BOM – Positionen, MPN, Hersteller, Beschreibung, Bezeichner, Menge",
           "f_estimate": "Kalkulation – Mouser-Staffelpreise für jede Auflage",
           "f_upload": "Datei für mouser.de (BOM Tool) für {b} Stk",
           "bye": "Mit freundlichen Grüßen"},
    "en": {"subject": "BOM “{name}” – Mouser price estimate",
           "hello": "Hello,",
           "intro": "please find attached the BOM “{name}” and the estimate with Mouser prices ({date}, {cur}):",
           "intro_only": "please find attached the BOM “{name}”.",
           "run": "• {b} pcs: {total} {cur} ({per} {cur} per unit)",
           "missing": " – without price: {n} lines",
           "eta": " · availability: {text}",
           "counts": "Lines: {lines} · found on Mouser: {found} · not found: {none}",
           "obsolete": " · obsolete: {n}",
           "swaps": "Used instead of the original in the BOM ({n}):",
           "note": "Lines without a price are not included in the totals.",
           "files": "Attached:",
           "f_bom": "BOM – lines, MPN, manufacturer, description, designators, quantity",
           "f_estimate": "estimate – Mouser price breaks for each run",
           "f_upload": "file for mouser.de (BOM Tool) for {b} pcs",
           "bye": "Best regards"},
}

BOM_HEAD = {
    "uk": ("№", "Позначення", "На 1 плату", "MPN", "Виробник", "Опис", "Mouser №", "Примітка", "не купуємо"),
    "en": ("No.", "Designators", "Qty per board", "MPN", "Manufacturer", "Description", "Mouser No.", "Note",
           "not purchased"),
    "de": ("Pos.", "Bezeichner", "Menge pro Platine", "MPN", "Hersteller", "Beschreibung", "Mouser-Nr.", "Hinweis",
           "wird nicht gekauft"),
}


class BomMailError(Exception):
    """Лист не підготувати / не надіслати — текст для людини."""


def account_of(request):
    from email_assistant.views import _get_account
    return _get_account(request)


def clean_lang(lang) -> str:
    return lang if lang in LANGS else LANGS[0]


def clean_attach(values) -> list:
    got = {v for v in (values or ()) if isinstance(v, str)}
    return [a for a in ATTACH if a in got]


def clean_addresses(raw, required=False) -> list:
    out = []
    for part in re.split(r"[,;\s]+", raw or ""):
        part = part.strip().strip("<>")
        if not part:
            continue
        try:
            validate_email(part)
        except ValidationError:
            raise BomMailError(f"«{part[:80]}» — не адреса email.") from None
        if part.lower() not in (a.lower() for a in out):
            out.append(part)
    if required and not out:
        raise BomMailError("Кому надіслати? Впишіть адресу.")
    if len(out) > MAX_ADDRESSES:
        raise BomMailError(f"Забагато адрес — до {MAX_ADDRESSES}.")
    return out


# ── числа й дати мовою листа ──
def money(value, lang) -> str:
    s = f"{float(value or 0):,.2f}"
    if lang == "en":
        return s
    return s.replace(",", " " if lang == "uk" else " ").replace(".", ",").replace(" ", ".")


def _date(dt, lang) -> str:
    if not dt:
        return ""
    d = timezone.localtime(dt).date() if hasattr(dt, "tzinfo") and timezone.is_aware(dt) else dt
    return d.strftime("%Y-%m-%d") if lang == "en" else d.strftime("%d.%m.%Y")


SWAPS_MAX = 12          # рядків «оригінал → взято» в листі


def swap_lines(data, lang="uk") -> list:
    """«– 3. R5 LM358D → LM358DT (STMicroelectronics) — аналог, такі самі параметри» для кожної позиції, де купуємо
    не ту деталь, що в BOM (mouser_alt.substitute)."""
    from suppliers.services import mouser_alt
    out = []
    for r in data["rows"]:
        ln = r["line"]
        sw = mouser_alt.substitute(ln, r["part"])
        if sw:
            orig = ln.mpn or (ln.description or "")[:40]
            refs = f" {ln.refs[:20]}" if ln.refs else ""
            out.append(f"– {ln.position}.{refs} {orig} → {mouser_alt.swap_text(sw, lang)}")
    return out


def default_text(estimate, lang, attach, boards=None, data=None) -> tuple:
    """(тема, текст) листа мовою lang — без підпису (його допише скринька)."""
    from suppliers.services import bom_eta, platforms
    lang = clean_lang(lang)
    t = {k: platforms.relabel(v, estimate.platform) for k, v in TEXT[lang].items()}
    data = data or bom.plan(estimate, save=False)
    name = estimate.name or f"BOM {estimate.pk}"
    cur = data["currency"] or ""
    priced = any(v.get("priced") for v in data["variants"])
    lines = [t["hello"], ""]
    if priced:
        lines.append(t["intro"].format(name=name, date=_date(estimate.priced_at, lang) or _date(timezone.now(), lang),
                                       cur=cur).replace(", )", ")"))
        for v in data["variants"]:
            row = t["run"].format(b=v["boards"], total=money(v["total"], lang), per=money(v["per_board"], lang),
                                  cur=cur)
            if v.get("missing"):
                row += t["missing"].format(n=v["missing"])
            if v.get("eta") and v.get("priced"):
                row += t["eta"].format(text=bom_eta.variant_text(v["eta"], lang))
            lines.append(" ".join(row.split()))
        c = data["counts"]
        row = t["counts"].format(lines=c["lines"] - c.get("skipped", 0), found=c["found"] + c["several"],
                                 none=c["none"])
        if c.get("obsolete"):
            row += t["obsolete"].format(n=c["obsolete"])
        lines += ["", row + "."]
        if any(v.get("missing") for v in data["variants"]):
            lines.append(t["note"])
        swaps = swap_lines(data, lang)
        if swaps:
            lines += ["", t["swaps"].format(n=len(swaps))] + swaps[:SWAPS_MAX]
            if len(swaps) > SWAPS_MAX:
                lines.append(f"– … +{len(swaps) - SWAPS_MAX}")
    else:
        lines.append(t["intro_only"].format(name=name))
    if attach:
        lines += ["", t["files"]]
        for a in attach:
            lines.append("– " + t["f_" + a].format(b=boards or ""))
    lines += ["", t["bye"]]
    return t["subject"].format(name=name), "\n".join(lines)


def signature_text(account) -> str:
    """Підпис, який SMTPClient допише до тексту листа (так само: підпис скриньки, інакше профілю, {name})."""
    if account is None:
        return ""
    sig = (account.signature or "").strip()
    if not sig:
        try:
            sig = (account.user.profile.smtp_signature or "").strip()
        except Exception:  # noqa: BLE001
            sig = ""
    if not sig:
        return ""
    name = account.user.get_full_name() or account.display_name or account.user.username
    sig = sig.replace("{name}", name)
    sig = re.sub(r"<br\s*/?>", "\n", sig, flags=re.I)
    sig = re.sub(r"<p[^>]*>", "\n", sig, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", sig)).strip()


# ── вкладення ──
def bom_xlsx(estimate, lang) -> bytes:
    """BOM як позиції оцінки: №, позначення, кількість на 1, MPN, виробник, опис, Mouser №, примітка."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from suppliers.services import platforms
    h = [platforms.relabel(x, estimate.platform) for x in (BOM_HEAD.get(lang) or BOM_HEAD["uk"])]
    wb = Workbook()
    ws = wb.active
    ws.title = "BOM"
    ws.append(list(h[:8]))
    for c in ws[1]:
        c.font = Font(bold=True)
    for ln in estimate.lines.order_by("position", "pk"):
        ws.append([ln.position, ln.refs, float(ln.qty_per) if ln.qty_per is not None else None, ln.mpn,
                   ln.manufacturer, ln.description, ln.mouser_pn, h[8] if ln.skip else ""])
    for col, width in zip("ABCDEFGH", (6, 26, 12, 26, 22, 50, 24, 18)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def files(estimate, user, attach, lang, boards=None) -> list:
    """[{key, name, content, content_type}] — вибрані вкладення; колонки — як людина вибрала в «⚙ Колонки»."""
    from suppliers.services import platforms
    lang = clean_lang(lang)
    cols = bom_columns.prefs(user)
    tag = platforms.file_tag(estimate.platform)
    out = []
    for a in clean_attach(attach):
        if a == "bom":
            out.append({"key": a, "name": bom.file_name(estimate, "", "xlsx"), "content": bom_xlsx(estimate, lang)})
        elif a == "estimate":
            out.append({"key": a, "name": bom.file_name(estimate, f"{tag}_prices", "xlsx"),
                        "content": bom_columns.estimate_xlsx(estimate, cols["estimate"], lang)})
        elif a == "upload":
            try:
                content = mouser_cart.xlsx_bytes(estimate, int(boards or 0), cols["upload"])
            except (ValueError, bom.BomError) as e:
                raise BomMailError(f"Файл для {platforms.site(estimate.platform)}: {e}") from None
            out.append({"key": a, "name": bom.file_name(estimate, f"{tag}_{int(boards)}pcs", "xlsx"),
                        "content": content})
    for f in out:
        f["content_type"] = XLSX
    return out


def preview(estimate, request, *, lang, attach, boards=None) -> dict:
    """Для вікна «✉️ Надіслати листом»: від кого, тема, текст, підпис, вкладення (назва, розмір)."""
    account = account_of(request)
    lang = clean_lang(lang)
    attach = clean_attach(attach)
    subject, body = default_text(estimate, lang, attach, boards)
    items = files(estimate, request.user, attach, lang, boards)
    return {"lang": lang, "subject": subject, "body": body,
            "from": f"{account.display_name} <{account.email_address}>".strip() if account else "",
            "has_account": account is not None, "signature": signature_text(account),
            "files": [{"key": f["key"], "name": f["name"], "size": len(f["content"])} for f in items]}


def draft(estimate, request, *, to, cc, subject, body, lang, attach, boards=None):
    """📝 Чернетка в пошті Minerva — відкрити в «✏️ Написати», перевірити й надіслати звідти."""
    return draft_files(request, to=to, cc=cc, subject=subject, body=body,
                       items=files(estimate, request.user, attach, lang, boards))


def _addresses(to, cc, required=False) -> tuple:
    def text(v):
        return ", ".join(v) if isinstance(v, (list, tuple)) else (v or "")
    return clean_addresses(text(to), required=required), clean_addresses(text(cc))


def draft_files(request, *, to, cc, subject, body, items):
    """Чернетка з готовими вкладеннями [{name, content, content_type}] (і для звіту порівняння — bom_compare_mail)."""
    from email_assistant import attachments
    from email_assistant.models import EmailDraft
    account = account_of(request)
    if account is None:
        raise BomMailError("У вас немає скриньки в Minerva — додайте її в «Email → Акаунти».")
    to_list, cc_list = _addresses(to, cc)
    subject = (subject or "").strip()[:500]
    if not (subject or (body or "").strip()):
        raise BomMailError("Порожній лист — впишіть тему або текст.")
    stored = [attachments.store_file(f["name"], f["content"], f["content_type"]) for f in items]
    return EmailDraft.objects.create(account=account, subject=subject, to_emails=to_list, cc_emails=cc_list,
                                     body=body or "", attachments=stored, source=EmailDraft.SOURCE_MANUAL)


def send(estimate, request, *, to, cc, subject, body, lang, attach, boards=None) -> dict:
    """✉️ Надіслати зараз — зі скриньки людини; копія — у «Надіслані» й гілку (відповідь ляже поруч)."""
    return send_files(request, to=to, cc=cc, subject=subject, body=body,
                      items=files(estimate, request.user, attach, lang, boards))


def send_files(request, *, to, cc, subject, body, items) -> dict:
    """✉️ Одразу зі скриньки людини з готовими вкладеннями; копія — у «Надіслані» й гілку."""
    from email_assistant.smtp_client import SMTPClient
    from suppliers.services.rfq import store_sent
    account = account_of(request)
    if account is None:
        raise BomMailError("У вас немає скриньки в Minerva — додайте її в «Email → Акаунти».")
    to_list, cc_list = _addresses(to, cc, required=True)
    subject = (subject or "").strip()[:500]
    if not subject:
        raise BomMailError("Впишіть тему листа.")
    atts = [{"name": f["name"], "content": f["content"], "content_type": f["content_type"]} for f in items]
    try:
        result = SMTPClient(account).send(to_emails=to_list, subject=subject, body_text=body or "",
                                          cc_emails=cc_list, attachments=atts)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "error": str(e)}
    if not result.get("ok"):
        raise BomMailError("Не надіслано: " + str(result.get("error") or "помилка SMTP")[:400])
    try:
        store_sent(account, result, to_list, cc_list, subject, body or "", atts)
    except Exception:  # noqa: BLE001 — лист уже пішов
        import logging
        logging.getLogger(__name__).warning("BOM mail: copy to Sent failed", exc_info=True)
    return {"to": to_list, "cc": cc_list, "from": account.email_address, "files": [a["name"] for a in atts]}
