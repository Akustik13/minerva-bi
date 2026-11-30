"""🖼 Діаграма плану проєкту картинкою на сервері (Pillow) — для експорту без браузера: агент через MCP / REST API
(projects/exchange.py), PDF із картинкою (export.pdf) і лист із файлами. На сторінці картинку й далі робить браузер
(projects/static/projects/pj_export.js) — там діаграма точно як на екрані; тут — та сама суть простіше: фази, кроки
смугами за станом (кольори — export.STATUS_FILL), ◆ віхи, критичний шлях червоним контуром, сьогодні й строк клієнту.

  render(project, plan, lang, names=None, today=None) -> bytes PNG (b'' — плану немає).
"""
import io
import os
from datetime import timedelta

from django.utils import timezone

from .models import ProjectStep

W = 1800                     # ширина картинки
LEFT = 560                   # колонка назв
RH = 24                      # висота рядка
HEAD = 64                    # шапка зі шкалою
ROWS_MAX = 160               # більше — «… ще N»
FONT_FILES = [("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
              ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
              (r"C:\Windows\Fonts\DejaVuSans.ttf", r"C:\Windows\Fonts\DejaVuSans-Bold.ttf"),
              (r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\arialbd.ttf")]
INK, MUTED, GRID, PHASE_BG = (31, 35, 40), (87, 96, 106), (216, 222, 228), (246, 248, 250)
RED, BLUE = (207, 34, 46), (9, 105, 218)


def _fonts():
    from PIL import ImageFont
    for regular, bold in FONT_FILES:
        if os.path.isfile(regular) and os.path.isfile(bold):
            return (ImageFont.truetype(regular, 13), ImageFont.truetype(bold, 13), ImageFont.truetype(regular, 11),
                    ImageFont.truetype(bold, 16))
    f = ImageFont.load_default()
    return f, f, f, f


def _text(s) -> str:
    """Без емодзі (у шрифті квадратики) і зайвих пробілів."""
    s = "".join(ch for ch in str(s or "") if ord(ch) < 0x2190 or 0x25A0 <= ord(ch) <= 0x25FF)
    return " ".join(s.split())


def _hex(h) -> tuple:
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _fit(draw, text, font, width) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…"


def render(project, plan, lang="de", names=None, today=None) -> bytes:
    from PIL import Image, ImageDraw

    from .export import L, STATUS_FILL, WHATS, _date_text, names_in
    today = today or timezone.localdate()
    if plan is None or not plan.has_plan:
        return b""
    t = L[lang]
    name = names_in(lang, names)
    rows = []
    for ph in plan.phases:
        rows.append(("phase", ph))
        rows += [("step", c) for c in ph.steps]
    more = max(len(rows) - ROWS_MAX, 0)
    rows = rows[:ROWS_MAX]
    days = [d for _k, x in rows for d in (x.start, x.end) if d] + [today]
    if project.due_date:
        days.append(project.due_date)
    start = min(days) - timedelta(days=min(days).weekday())
    end = max(days) + timedelta(days=7 - max(days).weekday())
    total = max((end - start).days, 7)
    x0, x1 = LEFT + 10, W - 20
    ppd = (x1 - x0) / total

    def x(d):
        return x0 + (d - start).days * ppd

    height = HEAD + 30 + len(rows) * RH + (RH if more else 0) + 16
    img = Image.new("RGB", (W, height), "white")
    draw = ImageDraw.Draw(img)
    font, bold, small, title = _fonts()
    draw.text((12, 8), _text(f"{project.code} · {name(project.name)}"), font=title, fill=INK)
    draw.text((12, 30), _text(f"{WHATS['plan'][lang]} · {t['asof']} {_date_text(today, lang)}"), font=small, fill=MUTED)
    top = HEAD
    # шкала: тижні (підпис — дата понеділка й номер тижня), місяць — над ними
    d = start
    step = 7 if total <= 7 * 40 else 14 if total <= 7 * 80 else 28
    while d <= end:
        xx = x(d)
        draw.line([(xx, top + 22), (xx, height - 10)], fill=GRID, width=1)
        draw.text((xx + 3, top + 6), d.strftime("%d.%m") if lang != "en" else d.strftime("%m-%d"), font=small,
                  fill=MUTED)
        d += timedelta(days=step)
    draw.text((12, top + 6), _text(f"{t['phase']} / {t['step']}"), font=bold, fill=INK)
    draw.line([(0, top + 24), (W, top + 24)], fill=GRID, width=1)
    y = top + 30
    for kind, item in rows:
        if kind == "phase":
            draw.rectangle([(0, y), (W, y + RH - 2)], fill=PHASE_BG)
            label = name(item.phase.name) if item.phase is not None else t["nophase"]
            draw.text((10, y + 4), _fit(draw, _text(label), bold, LEFT - 20), font=bold, fill=INK)
            if item.start and item.end:
                draw.rectangle([(x(item.start), y + 9), (x(item.end + timedelta(days=1)), y + 14)], fill=(110, 119, 129))
        else:
            s = item.step
            milestone = s.kind == ProjectStep.MILESTONE
            tx0 = 26
            if milestone:                       # ромбик фігурою — «◆» є не в кожному шрифті
                mx, my = 31, y + RH / 2 - 1
                draw.polygon([(mx, my - 5), (mx + 5, my), (mx, my + 5), (mx - 5, my)], fill=(130, 80, 223))
                tx0 = 42
            draw.text((tx0, y + 4), _fit(draw, _text(name(s.title)), font, LEFT - tx0 - 14), font=font, fill=INK)
            color = _hex(STATUS_FILL.get(item.status, "BFD7EA"))
            a, b = item.start, item.end
            if milestone and (b or a):
                cx, cy, r = x(b or a) + ppd / 2, y + RH / 2 - 1, 7
                draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=RED if item.critical else
                             (130, 80, 223))
            elif a and b:
                box = [(x(a), y + 5), (max(x(b + timedelta(days=1)), x(a) + 3), y + RH - 6)]
                draw.rectangle(box, fill=color, outline=RED if item.critical else None, width=2 if item.critical else 1)
        y += RH
    if more:
        draw.text((26, y + 4), f"… +{more}", font=font, fill=MUTED)
    tx = x(today)
    draw.line([(tx, top + 24), (tx, height - 10)], fill=RED, width=2)
    if project.due_date and start <= project.due_date <= end:
        dx = x(project.due_date + timedelta(days=1))
        for yy in range(top + 24, height - 10, 8):
            draw.line([(dx, yy), (dx, yy + 4)], fill=BLUE, width=2)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
