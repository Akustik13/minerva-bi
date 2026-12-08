"""✉️ Звіт порівняння платформ листом (сторінка «⚖️ Порівняння платформ», bom_compare_many).

Як «✉️ Надіслати листом» оцінки (bom_mail): зі скриньки людини, перегляд → чернетка або одразу.
- `default_text(res, lang, attach, boards)` — тема й текст мовою листа (`bom_mail.LANGS`): для кожного тиражу — суми
  на кожній платформі у валюті порівняння, найдешевша «все на одній», «кожну там, де дешевше» (скільки позицій де,
  економія), курси, позиції без ціни;
- `files(res, attach, lang, boards, user)` — вкладення (`ATTACH`): «report» — Excel порівняння
  (bom_compare_many.xlsx мовою листа), «picks» — файли для сайтів платформ на тираж boards лише з позиціями, які там
  дешевші (mouser_cart.xlsx_bytes(only=…), колонки людини, як «📗 лише дешевші» на сторінці);
- `preview` / `draft` / `send` — те саме, що в bom_mail (bom_mail.draft_files / send_files).
Адреси «Кому» / «Копія» на сторінці — з підказками (👥 команда першою, email_assistant/address_suggest.py).
"""
from __future__ import annotations

import copy

from django.utils import timezone

from suppliers.services import bom, bom_columns, bom_compare_many, bom_mail, mouser_cart, platforms
from suppliers.services.bom_mail import XLSX, BomMailError, account_of, clean_lang, money, signature_text

ATTACH = ("report", "picks")

TEXT = {
    "uk": {"subject": "BOM «{name}» — порівняння цін: {plats}",
           "hello": "Добрий день!",
           "intro": "Порівняння цін на BOM «{name}» — {plats} (ціни від {date}, суми в {cur}):",
           "run": "• {b} шт: {sums}",
           "best": "   найдешевше все на одній платформі — {p}",
           "mix": "   кожну позицію там, де дешевше — {total} {cur} ({where}); економія {save} {cur}",
           "where": "{p}: {n} поз.",
           "missing": "   без ціни ніде: {n} поз.",
           "no_price": " (без ціни {n} поз.)",
           "rate": "Курс: 1 {src} = {rate} {cur}.",
           "note": "Позиції без ціни в суми не входять.",
           "files": "У вкладенні:",
           "f_report": "порівняння — суми тиражів і ціна кожної позиції на кожній платформі",
           "f_picks": "файли для сайтів платформ на {b} шт — лише позиції, які там дешевші",
           "bye": "З повагою"},
    "de": {"subject": "BOM „{name}“ – Preisvergleich: {plats}",
           "hello": "Guten Tag,",
           "intro": "anbei der Preisvergleich für die Stückliste (BOM) „{name}“ – {plats} (Stand {date}, Beträge in {cur}):",
           "run": "• {b} Stk: {sums}",
           "best": "   günstigster Anbieter für alles – {p}",
           "mix": "   jede Position beim günstigsten Anbieter – {total} {cur} ({where}); Ersparnis {save} {cur}",
           "where": "{p}: {n} Pos.",
           "missing": "   ohne Preis: {n} Pos.",
           "no_price": " (ohne Preis {n} Pos.)",
           "rate": "Kurs: 1 {src} = {rate} {cur}.",
           "note": "Positionen ohne Preis sind in den Summen nicht enthalten.",
           "files": "Im Anhang:",
           "f_report": "Vergleich – Summen je Auflage und Preis jeder Position bei jedem Anbieter",
           "f_picks": "Dateien für die Anbieter-Websites für {b} Stk – nur die dort günstigeren Positionen",
           "bye": "Mit freundlichen Grüßen"},
    "en": {"subject": "BOM “{name}” – price comparison: {plats}",
           "hello": "Hello,",
           "intro": "please find the price comparison for the BOM “{name}” – {plats} (prices as of {date}, amounts in {cur}):",
           "run": "• {b} pcs: {sums}",
           "best": "   cheapest for everything on one platform – {p}",
           "mix": "   each part where it is cheapest – {total} {cur} ({where}); saving {save} {cur}",
           "where": "{p}: {n} parts",
           "missing": "   no price anywhere: {n} parts",
           "no_price": " (no price for {n} parts)",
           "rate": "Rate: 1 {src} = {rate} {cur}.",
           "note": "Parts without a price are not included in the totals.",
           "files": "Attached:",
           "f_report": "comparison – totals per quantity and the price of every part on every platform",
           "f_picks": "files for the platforms' websites for {b} pcs – only the parts that are cheaper there",
           "bye": "Best regards"},
}


def clean_attach(values) -> list:
    got = {v for v in (values or ()) if isinstance(v, str)}
    return [a for a in ATTACH if a in got]


def _plats(res) -> str:
    return " / ".join(c["name"] for c in res["cols"])


def default_text(res, lang, attach, boards=None) -> tuple:
    """(тема, текст) мовою lang — без підпису (його допише скринька)."""
    lang = clean_lang(lang)
    t = TEXT[lang]
    cols, cur = res["cols"], res["currency"]
    dates = [c["priced_at"] for c in cols if c["priced_at"]]
    when = bom_mail._date(min(dates), lang) if dates else bom_mail._date(timezone.now(), lang)
    lines = [t["hello"], "", t["intro"].format(name=res["name"], plats=_plats(res), date=when, cur=cur)]
    any_missing = False
    for tot in res["totals"]:
        sums = []
        for c, s, m, g in zip(cols, tot["sums"], tot["missing"], tot["gaps"]):
            sums.append(f"{c['name']} {money(s, lang) if s is not None else '—'}"
                        + (t["no_price"].format(n=max(m, g)) if (m or g) else ""))
            any_missing = any_missing or bool(m or g)
        lines.append(t["run"].format(b=tot["boards"], sums=" · ".join(sums)))
        if tot["cheapest"] is not None:
            lines.append(t["best"].format(p=cols[tot["cheapest"]]["name"]))
        mx = tot["mix"]
        if sum(1 for k in mx["picks"] if k) > 1:
            where = ", ".join(t["where"].format(p=c["name"], n=k) for c, k in zip(cols, mx["picks"]) if k)
            best_single = tot["sums"][tot["cheapest"]] if tot["cheapest"] is not None else None
            save = (best_single - mx["total"]) if best_single is not None else None
            mix = t["mix"] if save is not None and save > 0 else t["mix"].split(";")[0]   # без повної — без економії
            lines.append(mix.format(total=money(mx["total"], lang), cur=cur, where=where,
                                    save=money(save, lang) if save is not None else ""))
        if mx["missing"]:
            lines.append(t["missing"].format(n=mx["missing"]))
    rates = [t["rate"].format(src=c["currency"], rate=f"{c['rate']:.4f}" if lang == "en"
                              else f"{c['rate']:.4f}".replace(".", ","), cur=cur)
             for c in cols if c["rate"] is not None and c["currency"] and c["currency"] != cur]
    if rates or any_missing:
        lines.append("")
        lines += sorted(set(rates))
        if any_missing:
            lines.append(t["note"])
    if attach:
        lines += ["", t["files"]]
        for a in attach:
            lines.append("– " + t["f_" + a].format(b=boards or ""))
    lines += ["", t["bye"]]
    return t["subject"].format(name=res["name"], plats=_plats(res)), "\n".join(lines)


def pick_file(res, col, boards, user) -> dict | None:
    """📗 Файл для сайту платформи col на тираж boards — лише позиції, які там дешевші (None — таких немає)."""
    only = set(bom_compare_many.pick_lines(res, col, boards))
    if not only:
        return None
    est = res["cols"][col]["est"]
    e = copy.copy(est)
    e.boards = str(boards)
    content = mouser_cart.xlsx_bytes(e, boards, bom_columns.prefs(user)["upload"], only=only)
    return {"name": bom.file_name(est, f"{platforms.file_tag(est.platform)}_{boards}pcs_cheaper", "xlsx"),
            "content": content, "content_type": XLSX, "col": col}


def files(res, attach, lang, boards, user) -> list:
    """[{key, name, content, content_type}] вибраних вкладень."""
    out = []
    for a in clean_attach(attach):
        if a == "report":
            out.append({"key": a, "name": bom_compare_many.file_name(res), "content": bom_compare_many.xlsx(res, lang),
                        "content_type": XLSX})
        elif a == "picks":
            try:
                n = int(boards or 0)
            except ValueError:
                raise BomMailError("Тираж для файлів — число.") from None
            if n not in res["boards"]:
                raise BomMailError(f"Тиражу {n} немає в порівнянні.")
            for j in range(len(res["cols"])):
                f = pick_file(res, j, n, user)
                if f:
                    out.append({"key": f"pick{j}", **f})
    return out


def preview(res, request, *, lang, attach, boards=None) -> dict:
    account = account_of(request)
    lang = clean_lang(lang)
    attach = clean_attach(attach)
    subject, body = default_text(res, lang, attach, boards)
    items = files(res, attach, lang, boards, request.user)
    return {"lang": lang, "subject": subject, "body": body,
            "from": f"{account.display_name} <{account.email_address}>".strip() if account else "",
            "has_account": account is not None, "signature": signature_text(account),
            "files": [{"key": f["key"], "name": f["name"], "size": len(f["content"]), "col": f.get("col")}
                      for f in items]}


def draft(res, request, *, to, cc, subject, body, lang, attach, boards=None):
    return bom_mail.draft_files(request, to=to, cc=cc, subject=subject, body=body,
                                items=files(res, clean_attach(attach), clean_lang(lang), boards, request.user))


def send(res, request, *, to, cc, subject, body, lang, attach, boards=None) -> dict:
    return bom_mail.send_files(request, to=to, cc=cc, subject=subject, body=body,
                               items=files(res, clean_attach(attach), clean_lang(lang), boards, request.user))
