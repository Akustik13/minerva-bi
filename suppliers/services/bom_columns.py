"""⚙ Колонки Excel оцінки BOM — які колонки людина хоче бачити у файлах.

Два файли:
- «📗 Excel / CSV для mouser.de» (`mouser_cart.upload_table`): колонки `mouser_cart.UPLOAD_COLUMNS`;
  «Кількість» — завжди, хоча б одна з «Mouser №» / «MPN» — інакше Mouser не знатиме, що класти в кошик;
  без «MPN» позиції, не знайдені на Mouser, у файл не потрапляють (номера деталі в них немає);
- «⬇ Excel» усієї оцінки (`estimate_xlsx`): колонки `ESTIMATE`; «купити / ціна / сума / коли буде» — для кожного
  тиражу (⏱ — `bom_eta.text`); під таблицею — підсумки тиражів з «коли буде все» (`bom_eta.variant_text`).

Вибір — для кожної людини свій: `UserProfile.ui_prefs["bom_export"]` {upload: [ключі], estimate: [ключі]},
немає — усі колонки (як було). `save` перечитує рядок профілю під `select_for_update` і змінює лише цей ключ.
"""
from __future__ import annotations

import io

from suppliers.services import bom
from suppliers.services.mouser_cart import UPLOAD_COLUMNS

PREF_KEY = "bom_export"
UPLOAD_ALWAYS = ("qty",)
UPLOAD_PART = ("mouser_pn", "mpn")          # хоча б одна

# Назви для вікна «⚙ Колонки» (у файлі — назви, які розуміє Mouser, `UPLOAD_COLUMNS`)
UPLOAD_LABELS = {
    "mouser_pn": ("Mouser №", "Номер деталі на Mouser — знайдені позиції"),
    "qty": ("Кількість", "Скільки купити на цей тираж — завжди у файлі"),
    "customer_pn": ("Наш номер позиції",
                    "Артикул Minerva або номер оцінки й позиції (B12-3) — Mouser друкує його на пакетиках"),
    "mpn": ("MPN (артикул виробника)", "Без цієї колонки позиції, не знайдені на Mouser, у файл не потраплять"),
    "manufacturer": ("Виробник", ""),
    "description": ("Опис", ""),
    "refs": ("Позначення (R1, C3…)", ""),
}

# (ключ, назва колонки у файлі); v_… — для кожного тиражу «{b} шт: …»
ESTIMATE = (
    ("position", "№"),
    ("refs", "Позначення"),
    ("mpn", "MPN"),
    ("manufacturer", "Виробник"),
    ("description", "Опис"),
    ("alt", "Взято замість оригіналу"),
    ("qty_per", "На 1 плату"),
    ("mouser_pn", "Mouser №"),
    ("stock", "На складі Mouser"),
    ("min", "Min"),
    ("mult", "Mult"),
    ("lead", "Строк"),
    ("lifecycle", "Життєвий цикл"),
    ("have", "Наш склад"),
    ("v_qty", "{b} шт: купити"),
    ("v_unit", "{b} шт: ціна"),
    ("v_total", "{b} шт: сума"),
    ("v_eta", "{b} шт: коли буде"),
    ("url", "Посилання"),
)
VARIANT_KEYS = ("v_qty", "v_unit", "v_total", "v_eta")
ESTIMATE_LABELS = {"v_qty": "Купити, шт — для кожного тиражу", "v_unit": "Ціна за шт. — для кожного тиражу",
                   "v_total": "Сума — для кожного тиражу", "url": "Посилання на Mouser",
                   "v_eta": "⏱ Коли буде — для кожного тиражу (зі складу, дата поставки, заводський строк)",
                   "alt": "🔁 Взято замість оригіналу (аналог, інший варіант MPN)"}
# Колонки, яких ще не було, коли людина зберегла свій вибір, — вмикаються їй самі (prefs, estimate_seen)
ESTIMATE_LATER = ("alt", "v_eta")

# Назви колонок «⬇ Excel» іншими мовами — для файлу, що йде листом («✉️ Надіслати листом», bom_mail)
ESTIMATE_LANG = {
    "en": {"position": "No.", "refs": "Designators", "mpn": "MPN", "manufacturer": "Manufacturer",
           "description": "Description", "alt": "Used instead of the original", "qty_per": "Qty per board", "mouser_pn": "Mouser No.",
           "stock": "Mouser stock", "min": "Min", "mult": "Mult", "lead": "Lead time", "lifecycle": "Lifecycle",
           "have": "Our stock", "v_qty": "{b} pcs: buy", "v_unit": "{b} pcs: unit price", "v_total": "{b} pcs: total",
           "v_eta": "{b} pcs: availability", "url": "Link"},
    "de": {"position": "Pos.", "refs": "Bezeichner", "mpn": "MPN", "manufacturer": "Hersteller",
           "description": "Beschreibung", "alt": "Statt Original verwendet", "qty_per": "Menge pro Platine", "mouser_pn": "Mouser-Nr.",
           "stock": "Mouser-Lagerbestand", "min": "Min", "mult": "Mult", "lead": "Lieferzeit",
           "lifecycle": "Lebenszyklus", "have": "Eigenes Lager", "v_qty": "{b} Stk: kaufen",
           "v_unit": "{b} Stk: Stückpreis", "v_total": "{b} Stk: Summe", "v_eta": "{b} Stk: Verfügbarkeit",
           "url": "Link"},
}
TOTALS_HEAD = {"uk": ("Тираж", "Разом", "Валюта", "За 1 шт", "{b} шт", "Коли буде все"),
               "en": ("Run", "Total", "Currency", "Per unit", "{b} pcs", "Availability"),
               "de": ("Auflage", "Gesamt", "Währung", "Pro Stück", "{b} Stk", "Verfügbarkeit")}

UPLOAD_KEYS = tuple(k for k, *_ in UPLOAD_COLUMNS)
ESTIMATE_KEYS = tuple(k for k, _ in ESTIMATE)


class ColumnsError(Exception):
    """Вибір колонок, з яким файл не матиме сенсу — текст для людини."""


def clean_upload(keys) -> list:
    got = {k for k in (keys or ()) if isinstance(k, str)} | set(UPLOAD_ALWAYS)
    if not got & set(UPLOAD_PART):
        raise ColumnsError("Залиште хоча б одну колонку з номером деталі — «Mouser №» або «MPN»: "
                           "інакше Mouser не знатиме, що класти в кошик.")
    return [k for k in UPLOAD_KEYS if k in got]


def clean_estimate(keys) -> list:
    got = {k for k in (keys or ()) if isinstance(k, str)}
    out = [k for k in ESTIMATE_KEYS if k in got]
    if not out:
        raise ColumnsError("Виберіть хоча б одну колонку для «⬇ Excel» оцінки.")
    return out


def _profile(user):
    try:
        return user.profile
    except Exception:  # noqa: BLE001
        return None


def prefs(user) -> dict:
    """{upload: [...], estimate: [...], custom: {upload: bool, estimate: bool}} — збережене людиною або всі."""
    p = _profile(user)
    raw = (getattr(p, "ui_prefs", None) or {}).get(PREF_KEY) if p is not None else None
    raw = raw if isinstance(raw, dict) else {}
    out = {"upload": list(UPLOAD_KEYS), "estimate": list(ESTIMATE_KEYS), "custom": {"upload": False, "estimate": False}}
    for name, clean in (("upload", clean_upload), ("estimate", clean_estimate)):
        if isinstance(raw.get(name), list):
            try:
                got = list(raw[name])
                if name == "estimate":          # нові колонки, яких людина ще не бачила, — увімкнено
                    seen = raw.get("estimate_seen")
                    seen = set(seen) if isinstance(seen, list) else set(ESTIMATE_KEYS) - set(ESTIMATE_LATER)
                    tiers = any(k in VARIANT_KEYS for k in got)     # колонка тиражу — лише тим, хто їх бере
                    got += [k for k in ESTIMATE_KEYS if k not in seen and (tiers or k not in VARIANT_KEYS)]
                out[name] = clean(got)
                out["custom"][name] = True
            except ColumnsError:
                pass
    return out


def save(user, *, upload=None, estimate=None, reset=False) -> dict:
    """Записати вибір людини: `upload` / `estimate` — списки ключів (None — не змінювати), `reset` — усі колонки.
    Неможливий вибір — ColumnsError (нічого не записано)."""
    from django.db import transaction

    new_up = clean_upload(upload) if upload is not None and not reset else None
    new_est = clean_estimate(estimate) if estimate is not None and not reset else None
    p = _profile(user)
    if p is None:
        return prefs(user)
    with transaction.atomic():
        row = None
        if p.pk is not None:
            row = type(p)._default_manager.select_for_update().filter(pk=p.pk).first()
        if row is not None:
            p.ui_prefs = row.ui_prefs
        ui = dict(p.ui_prefs) if isinstance(p.ui_prefs, dict) else {}
        if reset:
            ui.pop(PREF_KEY, None)
        else:
            cur = dict(ui.get(PREF_KEY) or {}) if isinstance(ui.get(PREF_KEY), dict) else {}
            if new_up is not None:
                cur["upload"] = new_up
            if new_est is not None:
                cur["estimate"] = new_est
                cur["estimate_seen"] = list(ESTIMATE_KEYS)
            ui[PREF_KEY] = cur
        target = row if row is not None else p
        target.ui_prefs = ui
        target.save(update_fields=["ui_prefs"])
        p.ui_prefs = ui                                 # профіль, уже завантажений у user, — теж свіжий
    return prefs(user)


def ui(user, platform="mouser") -> dict:
    """Для вікна «⚙ Колонки»: галочки обох файлів і скільки вибрано (назви — для платформи оцінки)."""
    from suppliers.services import mouser_cart, platforms
    pr = prefs(user)
    rl = (lambda t: platforms.relabel(t, platform))
    up = [{"key": k, "label": rl(UPLOAD_LABELS[k][0]), "hint": rl(UPLOAD_LABELS[k][1]), "header": h,
           "on": k in pr["upload"], "locked": k in UPLOAD_ALWAYS}
          for k, h, _ in mouser_cart.upload_columns(platform)]
    est = [{"key": k, "label": rl(ESTIMATE_LABELS.get(k, h)), "on": k in pr["estimate"]} for k, h in ESTIMATE]
    return {"upload": up, "estimate": est, "custom": pr["custom"],
            "upload_n": len(pr["upload"]), "upload_all": len(UPLOAD_KEYS),
            "estimate_n": len(pr["estimate"]), "estimate_all": len(ESTIMATE_KEYS)}


# ── ⬇ Excel усієї оцінки ──
def _num(v):
    return float(v) if v is not None else None


def _value(key, row, i, lang="uk"):
    ln, p = row["line"], row["part"]
    if key in VARIANT_KEYS:
        c = row["cells"][i]
        if key == "v_eta":
            from suppliers.services import bom_eta
            return bom_eta.text(c.get("eta"), lang) or None
        return c.get("qty") if key == "v_qty" else _num(c.get("unit" if key == "v_unit" else "total"))
    if key == "alt":
        from suppliers.services import mouser_alt
        return mouser_alt.swap_text(mouser_alt.substitute(ln, p), lang) or None
    return {
        "position": ln.position, "refs": ln.refs, "mpn": ln.mpn, "manufacturer": ln.manufacturer,
        "description": ln.description, "qty_per": _num(ln.qty_per), "mouser_pn": ln.mouser_pn,
        "stock": p.get("stock"), "min": p.get("min"), "mult": p.get("mult"), "lead": p.get("lead_time"),
        "lifecycle": p.get("lifecycle"), "have": _num(row["have"]), "url": p.get("url"),
    }[key]


def estimate_columns(keys, boards, lang="uk", platform="mouser") -> list:
    """[(назва у файлі, ключ, індекс тиражу | None)] — колонки тиражів ідуть групою на місці першої з них."""
    from suppliers.services import platforms
    heads = {k: platforms.relabel(v, platform) for k, v in {**dict(ESTIMATE), **ESTIMATE_LANG.get(lang, {})}.items()}
    vkeys = [k for k in keys if k in VARIANT_KEYS]
    out, placed = [], False
    for k in keys:
        if k in VARIANT_KEYS:
            if not placed:
                out += [(heads[vk].format(b=b), vk, i) for i, b in enumerate(boards) for vk in vkeys]
                placed = True
            continue
        out.append((heads[k], k, None))
    return out


def estimate_xlsx(estimate, keys=None, lang="uk") -> bytes:
    """«⬇ Excel» оцінки: вибрані колонки (None — усі), під таблицею — підсумки тиражів; lang — мова назв колонок."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    keys = clean_estimate(keys) if keys is not None else list(ESTIMATE_KEYS)
    data = bom.plan(estimate, save=False)
    cols = estimate_columns(keys, data["boards"], lang, estimate.platform)
    tot = TOTALS_HEAD.get(lang) or TOTALS_HEAD["uk"]
    wb = Workbook()
    ws = wb.active
    ws.title = "BOM"
    ws.append([h for h, _, _ in cols])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in data["rows"]:
        ws.append([_value(k, r, i, lang) for _, k, i in cols])
    ws.freeze_panes = "A2"
    ws.append([])
    from suppliers.services import bom_eta
    ws.append(list(tot[:4]) + [tot[5]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for v in data["variants"]:
        ws.append([tot[4].format(b=v["boards"]), _num(v["total"]), data["currency"], _num(v["per_board"]),
                   bom_eta.variant_text(v.get("eta"), lang) or None])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
