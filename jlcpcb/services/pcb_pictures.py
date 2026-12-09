"""
jlcpcb/services/pcb_pictures.py — підказка до кожного варіанта форми «🟩 Нове замовлення плати»: коротке пояснення
й малюнок, що саме це означає (як на jlcpcb.com при наведенні). Малюнки — власні схеми Minerva (SVG без тексту
мовою), не картинки JLCPCB; пояснення — своїми словами. SVG-рядки — лише з подвійними лапками й без кирилиці:
збирач перекладів (core/ui_text/extract.py) їх не бере.

  TEXTS               — {ключ параметра: {значення: пояснення}} (значення — як у pcb_options.OPTIONS);
  picture(key, value) → SVG або "" (параметр без малюнка, напр. бренд матеріалу);
  row_picture(key)    → малюнок до самого параметра (поля без варіантів: розмір, плат у панелі, стекап);
  for_form()          → {ключ: {"pic": малюнок параметра, "choices": {str(значення): {"t": текст, "pic": svg}}}}
                        — у сторінку форми (json_script): JS показує картку при наведенні на варіант і в «?».
"""
from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from html import escape

from jlcpcb.services import pcb_options as po

# ── Кольори (фізичні кольори плати; фон — світла картка, видно в обох темах) ──
BG, EDGE, INK = "#f4f7fa", "#d6dee6", "#334155"
CU, FR, PREPREG, MASK, SILK = "#c8743a", "#d8c68c", "#e6d9aa", "#1f7a3a", "#ffffff"
HASL, GOLD, NICKEL, EPOXY = "#c3c9cf", "#d9b44a", "#9aa3a8", "#efe7c9"
ACCENT, WARN, OK, HOLE, METAL = "#2563eb", "#dc2626", "#16a34a", "#3a3f45", "#94a3b8"
MASK_COLORS = {0: ("#1f7a3a", SILK), 6: ("#5b2a86", SILK), 1: ("#b3261e", SILK), 2: ("#d6a514", SILK),
               3: ("#1f4fa3", SILK), 4: ("#f1f1ee", "#222222"), 5: ("#1d1d1f", SILK)}


# ── Примітиви SVG ─────────────────────────────────────────────────────────────

def _n(v) -> str:
    v = round(float(v), 1)
    return str(int(v)) if v == int(v) else str(v)


def _a(**kw) -> str:
    """Атрибути: stroke_width → stroke-width; None і "" — пропускаються; числа — коротко."""
    out = []
    for k, v in kw.items():
        if v is None or v == "":
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = _n(v)
        out.append(f'{k.replace("_", "-")}="{v}"')
    return " ".join(out)


def rect(x, y, w, h, fill, **kw) -> str:
    return f"<rect {_a(x=x, y=y, width=w, height=h, fill=fill, **kw)}/>"


def circle(cx, cy, r, fill, **kw) -> str:
    return f"<circle {_a(cx=cx, cy=cy, r=r, fill=fill, **kw)}/>"


def line(x1, y1, x2, y2, stroke=INK, width=1.2, **kw) -> str:
    return f"<line {_a(x1=x1, y1=y1, x2=x2, y2=y2, stroke=stroke, stroke_width=width, **kw)}/>"


def path(d, fill="none", **kw) -> str:
    return f"<path {_a(d=d, fill=fill, **kw)}/>"


def poly(points, fill, **kw) -> str:
    pts = " ".join(f"{_n(x)},{_n(y)}" for x, y in points)
    return f"<polygon {_a(points=pts, fill=fill, **kw)}/>"


def text(x, y, s, size=10, fill=INK, weight="") -> str:
    attrs = _a(x=x, y=y, fill=fill, font_size=size, text_anchor="middle", font_weight=weight,
               font_family="Arial, sans-serif")
    return f"<text {attrs}>{escape(str(s))}</text>"


def arrow(x1, y1, x2, y2, color=ACCENT, both=True) -> str:
    """Розмірна стрілка (з вістрями на обох кінцях)."""
    a = math.atan2(y2 - y1, x2 - x1)

    def head(x, y, ang):
        return poly([(x, y), (x - 6 * math.cos(ang) + 3 * math.sin(ang), y - 6 * math.sin(ang) - 3 * math.cos(ang)),
                     (x - 6 * math.cos(ang) - 3 * math.sin(ang), y - 6 * math.sin(ang) + 3 * math.cos(ang))], color)
    out = line(x1, y1, x2, y2, color, 1.2) + head(x2, y2, a)
    return out + head(x1, y1, a + math.pi) if both else out


def svg(*parts) -> str:
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 120" width="240" height="120" '
            'aria-hidden="true" focusable="false">'
            f'<rect x="0.5" y="0.5" width="239" height="119" rx="8" fill="{BG}" stroke="{EDGE}"/>'
            + "".join(parts) + "</svg>")


def stack(layers, x=30, w=180, top=None):
    """Розріз плати: [(висота, колір)] згори вниз → (svg, верх, низ); top=None — по центру картинки."""
    y = (120 - sum(h for h, _ in layers)) / 2 if top is None else top
    out, y0 = [], y
    for h, fill in layers:
        out.append(rect(x, y, w, h, fill))
        y += h
    return "".join(out), y0, y


def board(x, y, w, h, mask=MASK, silk=SILK, chip=True) -> str:
    """Маленька плата згори: маска, майданчики, мікросхема."""
    out = [rect(x, y, w, h, mask, rx=3)]
    if chip:
        cx, cy = x + w / 2, y + h / 2
        out.append(rect(cx - w * 0.18, cy - h * 0.16, w * 0.36, h * 0.32, "#2b2f36", rx=1.5))
        for i in range(3):
            px = cx - w * 0.14 + i * w * 0.14
            out += [rect(px - 1.5, cy - h * 0.3, 3, h * 0.1, HASL), rect(px - 1.5, cy + h * 0.2, 3, h * 0.1, HASL)]
        out.append(circle(x + 6, y + 6, 2.4, HASL))
    return "".join(out)


def factory(x, y, s=1.0, color=METAL) -> str:
    """Значок виробництва (x, y — лівий верхній кут, s — масштаб)."""
    def p(px, py):
        return x + px * s, y + py * s
    out = [poly([p(0, 16), p(0, 0), p(20, 12), p(20, 0), p(40, 12), p(40, 0), p(60, 12), p(60, 16)], color),
           rect(*p(0, 16), 60 * s, 30 * s, color), rect(*p(48, -16), 9 * s, 22 * s, color)]
    out += [rect(*p(8 + i * 13, 24), 8 * s, 8 * s, "#e2e8f0") for i in range(4)]
    return "".join(out)


def document(x, y) -> str:
    return (poly([(x, y), (x + 20, y), (x + 28, y + 8), (x + 28, y + 36), (x, y + 36)], "#ffffff", stroke=INK,
                 stroke_width=1) + "".join(line(x + 5, y + 14 + i * 7, x + 23, y + 14 + i * 7, METAL, 1.5)
                                            for i in range(3)))


def multilayer(n, x=30, w=180, top=21, inner=78):
    """Розріз n-шарової плати → (svg, [(y, h) кожного шару міді])."""
    n = int(n)
    c = 4.0 if n <= 4 else (3.0 if n <= 8 else 2.2)
    gap = (inner - n * c) / (n - 1) if n > 1 else 0
    out, coppers, y = [rect(x, top, w, 4, MASK)], [], top + 4
    for i in range(n):
        out.append(rect(x, y, w, c, CU))
        coppers.append((y, c))
        y += c
        if i < n - 1:
            out.append(rect(x, y, w, gap, FR if i % 2 == 0 else PREPREG))
            y += gap
    out.append(rect(x, y, w, 4, MASK))
    return "".join(out), coppers


# ── Малюнки параметрів ────────────────────────────────────────────────────────

def _plate(kind):
    kind = int(kind)
    if kind == po.FLEX:
        d = "M34 88 C 92 88, 118 36, 206 36"
        return svg(path(d, stroke="#e0a43a", stroke_width=16, stroke_linecap="round"),
                   path(d, stroke=CU, stroke_width=3, stroke_linecap="round"),
                   rect(196, 26, 14, 20, GOLD, rx=2))
    if kind in (po.ALUMINUM, po.COPPER_CORE):
        base = "#aab4bf" if kind == po.ALUMINUM else "#b46a30"
        body, top, bottom = stack([(4, MASK), (5, CU), (4, "#eadfae"), (34, base)], top=40)
        led = (path("M108 40 V31 Q120 18 132 31 V40 Z", fill="#fff4b0", stroke="#d4b000", stroke_width=1)
               + "".join(line(120 + 16 * math.cos(a), 26 - 16 * math.sin(a), 120 + 24 * math.cos(a),
                              26 - 24 * math.sin(a), "#d4b000", 1.4) for a in (0.5, 1.57, 2.64)))
        waves = "".join(path(f"M{x} {bottom + 4} q 5 5 0 10 q -5 5 0 10", stroke=WARN, stroke_width=1.5)
                        for x in (70, 100, 130, 160))
        return svg(body, led, waves)
    if kind in (po.ROGERS, po.TEFLON):
        core = "#f3f1ea" if kind == po.ROGERS else "#fbfbf6"
        body, top, bottom = stack([(4, MASK), (5, CU), (30, core), (5, CU), (4, MASK)], top=54)
        if kind == po.ROGERS:
            texture = "".join(circle(x, y, 1.2, "#c9c3b0") for x in range(40, 206, 12) for y in (68, 76, 84))
        else:
            texture = "".join(line(x, 63, x + 8, 93, "#d8d4c4", 1) for x in range(36, 204, 10))
        wave = path("M30 34 q 15 -16 30 0 t 30 0 t 30 0 t 30 0 t 30 0 t 30 0", stroke=ACCENT, stroke_width=1.6)
        return svg(body, texture, wave)
    body, top, bottom = stack([(4, MASK), (5, CU), (30, FR), (5, CU), (4, MASK)])
    weave = "".join(line(x, top + 9, x + 10, bottom - 9, "#c4b077", 0.8) for x in range(36, 200, 12))
    chip = rect(95, top - 12, 50, 12, "#2b2f36", rx=2) + "".join(
        line(100 + i * 10, top - 1, 100 + i * 10, top + 2, METAL, 2) for i in range(5))
    return svg(body, weave, chip)


def _layers(n):
    n = int(n)
    if n <= 1:
        body, top, bottom = stack([(4, MASK), (6, CU), (36, FR)])
        return svg(body)
    body, _coppers = multilayer(n)
    return svg(body)


def _product(v):
    if v == "aero":
        return svg(rect(70, 56, 112, 8, ACCENT, rx=4),
                   poly([(115, 57), (140, 57), (124, 24), (114, 24)], ACCENT),
                   poly([(115, 63), (140, 63), (124, 96), (114, 96)], ACCENT),
                   poly([(73, 57), (88, 57), (80, 40), (72, 40)], ACCENT),
                   poly([(73, 63), (88, 63), (80, 80), (72, 80)], ACCENT))
    if v == "med":
        return svg(rect(90, 26, 60, 68, "#ffffff", rx=8, stroke=EDGE, stroke_width=1.5),
                   rect(112, 36, 16, 48, WARN, rx=2), rect(96, 52, 48, 16, WARN, rx=2))
    return svg(factory(90, 46), board(30, 30, 46, 36), board(170, 64, 42, 30))


def _designs(n):
    n = max(1, min(4, int(n)))
    x0, y0, w, h = 36, 24, 168, 72
    parts = [rect(x0, y0, w, h, MASK, rx=3)]
    cw = w / n
    for i in range(n):
        cx = x0 + i * cw
        if i:
            parts.append(line(cx, y0 - 5, cx, y0 + h + 5, WARN, 1.5, stroke_dasharray="4 3"))
        mx, my = cx + cw / 2, y0 + h / 2 - 6
        if i == 0:
            parts.append(rect(mx - 12, my - 10, 24, 20, "#2b2f36", rx=1.5))
        elif i == 1:
            parts += [rect(mx - 10, my - 10, 8, 4, HASL), rect(mx + 2, my - 10, 8, 4, HASL), circle(mx, my + 8, 5, HASL)]
        elif i == 2:
            parts += [rect(mx - 12 + k * 6, my - 4, 4, 10, GOLD) for k in range(5)]
        else:
            parts += [circle(mx - 8 + 8 * (k % 3), my - 6 + 8 * (k // 3), 2.6, HASL) for k in range(6)]
        parts.append(text(mx, y0 + h - 8, "ABCD"[i], 10, SILK, weight="bold"))
    return svg(*parts)


def _panel(v):
    v = int(v)
    if v == 0:
        return svg(*(board(x, 38, 46, 44) for x in (34, 97, 160)))
    if v == 2:
        parts = [rect(28, 18, 184, 84, "#3d9156", rx=3)]
        for bx in (40, 128):
            parts += [rect(bx - 4, 26, 80, 68, BG), board(bx, 30, 72, 60)]
            parts += [rect(tx, ty, tw, th, "#3d9156") for tx, ty, tw, th in
                      ((bx - 4, 56, 4, 8), (bx + 72, 56, 4, 8), (bx + 32, 26, 8, 4), (bx + 32, 90, 8, 4))]
        return svg(*parts)
    rail = "#3d9156"
    parts = [rect(30, 16, 180, 14, rail), rect(30, 90, 180, 14, rail)]
    for bx in (30, 90, 150):
        for by in (30, 60):
            parts.append(board(bx, by, 60, 30))
    parts += [line(90, 26, 90, 94, WARN, 1.4, stroke_dasharray="4 3"),
              line(150, 26, 150, 94, WARN, 1.4, stroke_dasharray="4 3"),
              line(26, 60, 214, 60, WARN, 1.4, stroke_dasharray="4 3")]
    for y in (23, 97):
        parts += [circle(44, y, 3.5, BG), circle(196, y, 3.5, BG), circle(120, y, 2.5, HASL)]
    return svg(*parts)


def _rails(v):
    v = int(v)
    tb, lr = v in (3, 2), v in (4, 2)
    rail = "#3d9156"
    parts = []
    if tb:
        parts += [rect(38 if lr else 50, 16, 164 if lr else 140, 12, rail),
                  rect(38 if lr else 50, 92, 164 if lr else 140, 12, rail)]
    if lr:
        parts += [rect(38, 28, 12, 64, rail), rect(190, 28, 12, 64, rail)]
    for bx in (50, 120):
        for by in (28, 60):
            parts.append(board(bx, by, 70, 32))
    parts += [line(120, 24, 120, 96, WARN, 1.4, stroke_dasharray="4 3"),
              line(46, 60, 194, 60, WARN, 1.4, stroke_dasharray="4 3")]
    if tb:
        parts += [circle(x, y, 3, BG) for x in (60, 180) for y in (22, 98)]
    if lr:
        parts += [circle(x, y, 3, BG) for x in (44, 196) for y in (40, 80)]
    return svg(*parts)


def _thickness(t):
    t = float(t)
    px = t * 20
    y = 60 - px / 2
    parts = []
    if abs(t - 1.6) > 0.01:
        parts.append(rect(40, 60 - 16, 150, 32, "none", stroke=METAL, stroke_width=1, stroke_dasharray="4 3"))
    parts += [rect(40, y, 150, px, FR), rect(40, y, 150, min(2, px / 4), MASK),
              rect(40, y + px - min(2, px / 4), 150, min(2, px / 4), MASK)]
    parts.append(arrow(206, y - 6, 206, y, both=False) + arrow(206, y + px + 6, 206, y + px, both=False)
                 + line(198, y, 214, y, ACCENT, 1) + line(198, y + px, 214, y + px, ACCENT, 1))
    return svg(*parts)


def _color(c):
    mask, silk = MASK_COLORS.get(int(c), MASK_COLORS[0])
    light = int(c) == 4
    trace = "#000000" if light else "#ffffff"
    parts = [rect(44, 18, 152, 84, mask, rx=6, stroke="#c9ced4" if light else None, stroke_width=1 if light else None)]
    for d in ("M58 40 H108 L118 50 H130", "M58 84 H96 L106 74 H176", "M172 30 V48"):
        parts.append(path(d, stroke=trace, stroke_width=3, stroke_opacity=0.18, stroke_linecap="round"))
    parts += [rect(114 + i * 9, 50, 4, 7, HASL) for i in range(5)]
    parts += [rect(114 + i * 9, 63, 4, 7, HASL) for i in range(5)]
    parts.append(rect(108, 46, 52, 28, "none", stroke=silk, stroke_width=1))
    parts += [text(134, 90, "U1", 9, silk, weight="bold"), text(72, 66, "R1", 8, silk),
              rect(64, 70, 6, 4, HASL), rect(76, 70, 6, 4, HASL)]
    for x, y in ((54, 28), (186, 28), (54, 92), (186, 92)):
        parts += [circle(x, y, 4.5, HASL), circle(x, y, 2.2, BG)]
    return svg(*parts)


TG_LEVELS = {"": 135, "FR-4 TG155": 155, "FR-4 TG170": 170}


def _tg(v):
    level = TG_LEVELS.get(v)
    if level is None:
        return ""
    body, top, bottom = stack([(3, MASK), (4, CU), (22, FR), (4, CU), (3, MASK)], x=26, w=124, top=58)
    frac = (level - 100) / 90
    fill_h = 56 * frac
    waves = "".join(path(f"M{x} 48 q 5 -5 0 -10 q -5 -5 0 -10", stroke=WARN, stroke_width=1.4) for x in (54, 88, 122))
    therm = (rect(176, 18, 14, 70, "#ffffff", rx=7, stroke=INK, stroke_width=1)
             + rect(180, 84 - fill_h, 6, fill_h + 4, WARN, rx=3) + circle(183, 96, 10, WARN))
    return svg(body, waves, therm, text(88, 108, f"TG {level}", 11, INK, weight="bold"))


def _finish(v):
    v = int(v)
    parts = [rect(30, 74, 180, 30, FR), rect(30, 68, 50, 6, MASK), rect(160, 68, 50, 6, MASK),
             rect(80, 66, 80, 8, CU)]
    if v == po.OSP:
        parts.append(rect(80, 64, 80, 2, "#f0c79a"))
        dot = CU
    elif v == po.ENIG:
        parts += [rect(80, 62, 80, 4, NICKEL), rect(80, 58, 80, 4, GOLD)]
        dot = GOLD
    else:
        color = "#b8bfc6" if v == po.HASL_LEAD else "#cfd5da"
        parts.append(path("M80 66 C 84 48, 100 44, 112 46 C 124 43, 138 49, 146 47 C 154 49, 158 56, 160 66 Z",
                          fill=color, stroke="#9aa2aa", stroke_width=0.8))
        dot = color
    parts += [circle(206, 28, 14, MASK), circle(206, 28, 9, dot, stroke="#9aa2aa", stroke_width=0.6)]
    return svg(*parts)


def _gold(v):
    h = 3 if int(v) == 1 else 7
    parts = [rect(30, 74, 180, 30, FR), rect(30, 68, 50, 6, MASK), rect(160, 68, 50, 6, MASK),
             rect(80, 66, 80, 8, CU), rect(80, 62, 80, 4, NICKEL), rect(80, 62 - h, 80, h, GOLD)]
    parts.append(line(164, 62 - h, 186, 62 - h, ACCENT, 1) + line(164, 62, 186, 62, ACCENT, 1)
                 + arrow(180, 62 - h - 10, 180, 62 - h, both=False) + arrow(180, 72, 180, 62, both=False))
    return svg(*parts)


def _copper(oz):
    h = 7 if float(oz) <= 1 else 14
    parts = [rect(30, 74, 180, 28, FR), rect(90, 74 - h, 60, h, CU)]
    parts.append(path(f"M30 74 V70 H86 V{74 - h - 4} H154 V70 H210 V74 H150 V{74 - h} H90 V74 Z",
                      fill=MASK, opacity=0.85))
    parts += [line(158, 74 - h, 182, 74 - h, ACCENT, 1), line(158, 74, 182, 74, ACCENT, 1),
              arrow(176, 74 - h - 11, 176, 74 - h, both=False), arrow(176, 85, 176, 74, both=False)]
    bolt = 1.0 if h == 7 else 1.5
    parts.append(poly([(120 + x * bolt, 20 + y * bolt) for x, y in
                       ((2, 0), (-8, 16), (0, 16), (-4, 30), (10, 11), (2, 11), (6, 0))], "#f5b301",
                      stroke="#b88600", stroke_width=0.8))
    return svg(*parts)


def _inner(oz):
    t = {0.5: 2.0, 1.0: 4.0, 2.0: 8.0}.get(float(oz), 2.0)
    layers = [(4, MASK), (4, CU), (16, PREPREG), (t, CU), (20, FR), (t, CU), (16, PREPREG), (4, CU), (4, MASK)]
    body, top, bottom = stack(layers)
    y1 = top + 4 + 4 + 16
    y2 = y1 + t + 20
    marks = "".join(rect(26, y - 2, 188, t + 4, "none", stroke=ACCENT, stroke_width=1.2, rx=2, stroke_dasharray="3 2")
                    for y in (y1, y2))
    return svg(body, marks)


def _impedance(v):
    yes = v != "No requirement"
    parts = [rect(30, 92, 180, 6, CU), rect(30, 66, 180, 26, FR), rect(104, 58, 32, 8, CU)]
    if yes:
        for d in ("M104 62 Q 78 66 66 92", "M106 66 Q 96 80 92 92", "M136 62 Q 162 66 174 92",
                  "M134 66 Q 144 80 148 92"):
            parts.append(path(d, stroke=ACCENT, stroke_width=1.2, stroke_dasharray="3 2"))
        parts += [text(188, 30, "50 Ω", 13, ACCENT, weight="bold"), text(188, 46, "±10%", 11, ACCENT)]
    return svg(*parts)


VIA_TOP, VIA_BOTTOM = 34, 86


def _via_body(trace=True):
    """Розріз переходу: ядро, мідь, металізація стінок; маска — окремо."""
    parts = [rect(30, 43, 180, 34, FR),
             rect(96, 38, 48, 5, CU), rect(96, 77, 48, 5, CU),
             rect(108, 38, 4, 44, CU), rect(128, 38, 4, 44, CU)]
    if trace:
        parts += [rect(30, 38, 66, 5, CU), rect(144, 77, 66, 5, CU)]
    return parts


def _via(v):
    v = int(v)
    parts = _via_body()
    hole = rect(112, 38, 16, 44, BG)
    full_mask = [rect(30, 34, 180, 4, MASK), rect(30, 82, 180, 4, MASK)]
    if v == 2:
        parts += [hole, rect(30, 34, 62, 4, MASK), rect(148, 34, 62, 4, MASK),
                  rect(30, 82, 62, 4, MASK), rect(148, 82, 62, 4, MASK),
                  rect(96, 35, 12, 3, HASL), rect(132, 35, 12, 3, HASL),
                  rect(96, 82, 12, 3, HASL), rect(132, 82, 12, 3, HASL)]
    elif v == 3:
        parts += [rect(112, 38, 16, 44, MASK, opacity=0.9),
                  path("M30 34 H108 Q120 41 132 34 H210 V38 H30 Z", fill=MASK),
                  path("M30 86 H108 Q120 79 132 86 H210 V82 H30 Z", fill=MASK)]
    elif v in (4, 5):
        parts += [rect(112, 43, 16, 34, EPOXY if v == 4 else "#a85f2a"),
                  rect(108, 38, 24, 5, CU), rect(108, 77, 24, 5, CU)] + full_mask
    else:
        parts += [hole] + full_mask
    return svg(*parts)


MVHC_SIZES = {"0.3mm/(0.4/0.45mm)": (0.3, 0.45), "0.25mm/(0.35/0.4mm)": (0.25, 0.4),
              "0.2mm/(0.3/0.35mm)": (0.2, 0.35), "0.15mm/(0.25/0.3mm)": (0.15, 0.3),
              "0.1mm/(0.2/0.25mm)": (0.1, 0.25)}


def _mvhc(v):
    if v not in MVHC_SIZES:
        return ""
    hole, pad = MVHC_SIZES[v]
    parts = [rect(40, 12, 160, 96, MASK, rx=4),
             path("M120 60 H196", stroke=CU, stroke_width=8, stroke_opacity=0.35)]
    if pad < 0.45:
        parts.append(circle(120, 60, 22.5, "none", stroke=SILK, stroke_width=1, stroke_dasharray="3 2"))
    parts += [circle(120, 60, pad * 50, HASL), circle(120, 60, hole * 50, HOLE)]
    return svg(*parts)


def _outline(v):
    band = 10 if "0.2" in str(v) else 5
    return svg(rect(52, 26, 136, 68, MASK, rx=2),
               rect(52, 26, 136, 68, "none", stroke=WARN, stroke_width=band, stroke_opacity=0.3, rx=2),
               rect(52, 26, 136, 68, "none", stroke=INK, stroke_width=0.8, stroke_dasharray="3 2", rx=2),
               board(86, 42, 68, 36))


def _flow(*items):
    """Кроки зліва направо зі стрілками між ними: items — [(ширина, svg-функція(x))]."""
    gap = 18
    total = sum(w for w, _ in items) + gap * (len(items) - 1)
    x, out = (240 - total) / 2, []
    for i, (w, draw) in enumerate(items):
        out.append(draw(x))
        x += w
        if i < len(items) - 1:
            out.append(arrow(x + 3, 60, x + gap - 3, 60, both=False))
            x += gap
    return out


def _mail(x):
    return (rect(x, 48, 34, 24, "#ffffff", stroke=INK, stroke_width=1, rx=2)
            + path(f"M{_n(x)} 48 L{_n(x + 17)} 62 L{_n(x + 34)} 48", stroke=INK, stroke_width=1))


def _check(x):
    return circle(x + 14, 60, 14, OK) + path(f"M{_n(x + 7)} 60 l5 5 l10 -11", stroke="#ffffff", stroke_width=3,
                                             stroke_linecap="round", stroke_linejoin="round")


def _cpf(v):
    doc = (lambda x: document(x, 42))
    fab = (lambda x: factory(x, 50, 0.75))
    if v == "Yes":
        return svg(*_flow((28, doc), (34, _mail), (28, _check), (45, fab)))
    return svg(*_flow((28, doc), (45, fab)))


DATAMATRIX = ("10101010", "10011011", "11100010", "10110101", "11011100", "10001011", "11101001", "11111111")


def _mark(v):
    parts = [rect(50, 20, 140, 80, MASK, rx=5), rect(70, 40, 40, 28, "#2b2f36", rx=1.5)]
    parts += [rect(70 + i * 8, 70, 4, 6, HASL) for i in range(5)]
    if int(v) == 4:
        s = 3.4
        for r, row in enumerate(DATAMATRIX):
            for c, bit in enumerate(row):
                if bit == "1":
                    parts.append(rect(140 + c * s, 34 + r * s, s, s, SILK))
    return svg(*parts)


def _probe(v):
    if int(v) == 6:
        parts = [rect(40, 26, 160, 10, METAL, rx=2), arrow(120, 38, 120, 46, both=False),
                 rect(40, 48, 160, 8, MASK), rect(40, 96, 160, 12, "#64748b", rx=2)]
        for x in range(50, 196, 10):
            parts += [line(x, 96, x, 58, METAL, 1.6), circle(x, 58, 1.6, INK)]
        return svg(*parts)
    parts = [rect(30, 88, 180, 8, MASK), rect(78, 85, 12, 3, HASL), rect(150, 85, 12, 3, HASL)]
    parts += [line(48, 16, 76, 68, "#64748b", 6, stroke_linecap="round"), line(76, 68, 84, 85, INK, 1.6),
              line(192, 16, 164, 68, "#64748b", 6, stroke_linecap="round"), line(164, 68, 156, 85, INK, 1.6)]
    return svg(*parts)


def _fingers(v):
    v = int(v)
    parts = [rect(40, 14, 160, 66, MASK, rx=3), rect(70, 26, 40, 22, "#2b2f36", rx=1.5)]
    if v:
        parts += [rect(52 + i * 18, 62, 10, 18, GOLD) for i in range(8)]
    if v == 2:
        parts += [poly([(40, 90), (186, 90), (200, 98), (186, 106), (40, 106)], FR),
                  line(150, 90, 186, 90, GOLD, 2), line(150, 106, 186, 106, GOLD, 2)]
    else:
        parts.append(rect(40, 90, 160, 16, FR))
        if v:
            parts += [line(164, 90, 200, 90, GOLD, 2), line(164, 106, 200, 106, GOLD, 2)]
    return svg(*parts)


def _castellated(n):
    n = int(n)
    x0, y0, x1, y1 = 56, 22, 184, 98
    parts = [rect(x0, y0, x1 - x0, y1 - y0, MASK), rect(92, 46, 56, 28, "#2b2f36", rx=1.5)]
    edges = ("bottom", "top", "left", "right")[:max(0, min(4, n))]
    for e in edges:
        horizontal = e in ("bottom", "top")
        for k in (range(72, 176, 16) if horizontal else range(36, 92, 16)):
            if e == "bottom":
                parts += [rect(k - 5, y1 - 10, 10, 10, HASL), path(f"M{k - 3.5} {y1} A3.5 3.5 0 0 1 {k + 3.5} {y1} Z", BG)]
            elif e == "top":
                parts += [rect(k - 5, y0, 10, 10, HASL), path(f"M{k - 3.5} {y0} A3.5 3.5 0 0 0 {k + 3.5} {y0} Z", BG)]
            elif e == "left":
                parts += [rect(x0, k - 5, 10, 10, HASL), path(f"M{x0} {k - 3.5} A3.5 3.5 0 0 1 {x0} {k + 3.5} Z", BG)]
            else:
                parts += [rect(x1 - 10, k - 5, 10, 10, HASL), path(f"M{x1} {k - 3.5} A3.5 3.5 0 0 0 {x1} {k + 3.5} Z", BG)]
    return svg(*parts)


def _pressfit(v):
    parts = _via_body(trace=False) + [rect(112, 38, 16, 44, BG), rect(30, 34, 180, 4, MASK), rect(30, 82, 180, 4, MASK)]
    parts = [p for p in parts]
    if v == "No":
        parts += [rect(117, 14, 6, 92, METAL),
                  path("M104 34 Q 116 28 117 18 V34 Z", fill="#cfd5da"), path("M136 34 Q 124 28 123 18 V34 Z", fill="#cfd5da"),
                  path("M104 86 Q 116 92 117 102 V86 Z", fill="#cfd5da"), path("M136 86 Q 124 92 123 102 V86 Z", fill="#cfd5da")]
        return svg(*parts)
    parts += [rect(116, 8, 8, 34, METAL), rect(116, 78, 8, 30, METAL),
              path("M120 40 C 134 48, 134 72, 120 80 C 106 72, 106 48, 120 40 Z", fill=METAL, stroke="#64748b",
                   stroke_width=1),
              path("M120 50 C 125 54, 125 66, 120 70 C 115 66, 115 54, 120 50 Z", fill=BG),
              arrow(150, 10, 150, 30, both=False)]
    return svg(*parts)


def _edge(v):
    body, top, bottom = stack([(4, MASK), (5, CU), (30, FR), (5, CU), (4, MASK)], x=30, w=150)
    parts = [body]
    if v == "Yes":
        parts += [rect(180, top - 2, 7, bottom - top + 4, CU), rect(166, top - 2, 21, 3, CU),
                  rect(166, bottom - 1, 21, 3, CU)]
    else:
        parts.append(line(180, top, 180, bottom, INK, 1))
    return svg(*parts)


def _backdrill(v):
    body, coppers = multilayer(6)
    l2y, l2h = coppers[1]
    parts = [body, rect(114, 21, 12, 86, BG), rect(110, 25, 4, 78, CU), rect(126, 25, 4, 78, CU),
             rect(30, l2y, 80, l2h + 1, CU)]
    stub_top = l2y + l2h + 3
    if v == "Yes":
        parts += [rect(106, stub_top, 28, 107 - stub_top, BG),
                  rect(106, stub_top, 28, 107 - stub_top, "none", stroke=INK, stroke_width=0.8, stroke_dasharray="3 2")]
    else:
        parts.append(rect(106, stub_top, 28, 103 - stub_top, "none", stroke=WARN, stroke_width=1.5,
                          stroke_dasharray="4 2"))
    return svg(*parts)


def _hic(v):
    parts = [rect(46, 12, 148, 98, "#e2e8f0", rx=6, stroke=METAL, stroke_width=1),
             line(46, 24, 194, 24, METAL, 2, stroke_dasharray="3 2"),
             board(62, 36, 74, 50), board(68, 44, 74, 50)]
    if v == "Yes":
        parts += [rect(150, 34, 34, 60, "#ffffff", stroke=METAL, stroke_width=1, rx=2),
                  circle(167, 48, 6, "#3b82f6"), circle(167, 64, 6, "#3b82f6"), circle(167, 80, 6, "#ec4899")]
    return svg(*parts)


def _kelvin(v):
    parts = _via_body(trace=False) + [rect(112, 38, 16, 44, BG), rect(30, 34, 62, 4, MASK), rect(148, 34, 62, 4, MASK),
                                      rect(30, 82, 62, 4, MASK), rect(148, 82, 62, 4, MASK)]
    probes = ((100, 34, 70, 8), (140, 86, 170, 112)) if v != "Yes" else (
        (100, 34, 70, 8), (138, 34, 168, 8), (100, 86, 70, 112), (138, 86, 168, 112))
    colors = (WARN, INK, WARN, INK)
    for i, (x1, y1, x2, y2) in enumerate(probes):
        parts.append(line(x2, y2, x1, y1, colors[i % 4] if v == "Yes" else WARN, 2.2, stroke_linecap="round"))
    return svg(*parts)


def _paper(v):
    yes = v == "Yes"
    n = 4
    total = n * 9 + (n - 1) * (5 if yes else 2)
    y = (120 - total) / 2
    parts = []
    for i in range(n):
        parts.append(rect(58 + i * 3, y, 120, 9, MASK, rx=2))
        y += 9
        if i < n - 1:
            if yes:
                parts.append(rect(52 + i * 3, y + 1, 132, 3, "#ffffff", stroke="#cbd5e1", stroke_width=0.6))
                y += 5
            else:
                y += 2
    return svg(*parts)


def _size():
    return svg(rect(56, 22, 128, 66, MASK, rx=3), board(96, 36, 48, 36, chip=True),
               arrow(56, 100, 184, 100), arrow(198, 22, 198, 88))


def _panel_xy():
    parts = [rect(36, 18, 168, 76, "#3d9156", rx=2)]
    for i in range(3):
        for j in range(2):
            parts.append(board(42 + i * 54, 22 + j * 36, 48, 32))
    parts += [arrow(36, 104, 204, 104), text(120, 116, "X", 10, ACCENT, weight="bold"),
              arrow(214, 18, 214, 94), text(226, 60, "Y", 10, ACCENT, weight="bold")]
    return svg(*parts)


def _stackup():
    body, top, bottom = stack([(4, MASK), (4, CU), (16, PREPREG), (4, CU), (24, FR), (4, CU), (16, PREPREG),
                               (4, CU), (4, MASK)], x=30, w=150)
    y = top + 4
    labels = []
    for i, (gap, name) in enumerate(((16, "Prepreg"), (24, "Core"), (16, "Prepreg"))):
        labels.append(text(205, y + 6, f"L{i + 1}", 8, INK, weight="bold"))
        labels.append(text(105, y + 4 + gap / 2 + 3, name, 8, INK))
        y += 4 + gap
    labels.append(text(205, y + 6, "L4", 8, INK, weight="bold"))
    return svg(body, *labels)


# ── Пояснення до варіантів (своїми словами) ───────────────────────────────────

TEXTS = {
    "plateType": {
        po.FR4: "Звичайна жорстка плата зі склотекстоліту — підходить майже для всього.",
        po.FLEX: "Тонка гнучка плівка (поліімід): гнеться, легка й займає мало місця.",
        po.ALUMINUM: "Алюмінієва основа під тонкою ізоляцією швидко відводить тепло — світлодіоди, блоки живлення.",
        po.COPPER_CORE: "Мідна основа відводить тепло ще краще за алюміній — потужні світлодіоди й силові схеми.",
        po.ROGERS: "Матеріал Rogers зі стабільними властивостями на високих частотах — антени й радіочастотні тракти.",
        po.TEFLON: "PTFE (тефлон) — найменші втрати на високих частотах; дорожчий за Rogers.",
    },
    "layer": {
        1: "Мідь лише з одного боку — найпростіша й найдешевша плата.",
        2: "Мідь зверху й знизу, з'єднана перехідними отворами — найпоширеніший варіант.",
        4: "Два зовнішні й два внутрішні шари: зазвичай один внутрішній — суцільна земля, другий — живлення.",
    },
    "productType": {
        "ind": "Звичайні вимоги — для більшості електроніки.",
        "aero": "Для авіації й космосу JLCPCB робить суворіші перевірки (тест Кельвіна, для 4–6 шарів — TG155).",
        "med": "Для медичних приладів — ті самі суворіші перевірки, що й для авіації.",
    },
    "differentDesign": {
        1: "У файлі одна плата.",
        2: "У файлі дві різні плати, розділені V-різом, перемичками або фрезеруванням.",
        3: "У файлі три різні плати — JLCPCB рахує кожну окремо.",
        4: "У файлі чотири різні плати — JLCPCB рахує кожну окремо.",
    },
    "panelFlag": {
        0: "Кожна плата приходить окремо, як у файлі.",
        2: "Ви самі склали панель у файлі (з перемичками чи V-різом) — JLCPCB виготовить її як є.",
        1: "JLCPCB сам складе плати в панель з V-різом — зручно для монтажу; лише прямокутні й круглі плати.",
    },
    "needTechnics": {
        0: "Панель без технологічних полів.",
        3: "Поля зверху й знизу панелі — за них монтажний автомат тримає панель.",
        4: "Поля зліва й справа панелі.",
        2: "Поля з усіх чотирьох боків панелі.",
    },
    "thickness": {
        0.4: "0,4 мм — дуже тонка: лише з покриттям ENIG і без панелі.",
        0.6: "0,6 мм — тонка, для плат до 100 × 100 мм.",
        0.8: "0,8 мм — тонка, для плат до 300 × 300 мм.",
        1.0: "1,0 мм — для плат до 300 × 300 мм.",
        1.2: "1,2 мм — трохи тонша за стандарт.",
        1.6: "1,6 мм — стандартна товщина, підходить для більшості роз'ємів.",
        2.0: "2,0 мм — товста й жорстка плата.",
    },
    "pcbColor": {
        0: "Зелена — класика: найшвидше виготовлення, доріжки під маскою добре видно.",
        6: "Фіолетова маска, біле маркування.",
        1: "Червона маска, біле маркування.",
        2: "Жовта маска, біле маркування.",
        3: "Синя маска, біле маркування.",
        4: "Біла маска з чорним маркуванням — добре відбиває світло (світлодіодні плати).",
        5: "Чорна маска з білим маркуванням; доріжок під маскою майже не видно.",
    },
    "tg": {
        "": "Звичайний FR-4 (TG 135–140) — для звичайних умов.",
        "FR-4 TG155": "Тримає форму до 155 °C — для кількох проходів безсвинцевої пайки й теплих умов.",
        "FR-4 TG170": "Тримає форму до 170 °C — для гарячих умов і багатошарових плат.",
    },
    "brand": {
        "": "Ламінат вибирає JLCPCB з того, що є.",
        "KB": "Ламінат саме цього виробника — коли важлива однаковість партій.",
        "Shengyi": "Ламінат саме цього виробника — коли важлива однаковість партій.",
        "Nan Ya (Taiwan, China)": "Ламінат саме цього виробника — коли важлива однаковість партій.",
    },
    "surfaceFinish": {
        po.OSP: "Тонка органічна плівка на міді: рівно й дешево, але недовго зберігається; не для напівотворів, "
                "press-fit і ламелей.",
        po.HASL_LEAD: "Олов'яно-свинцевий припій, вирівняний гарячим повітрям: легко паяти вручну, поверхня трохи "
                      "опукла; не відповідає RoHS.",
        po.HASL_FREE: "Безсвинцевий припій (RoHS): дешево й надійно, поверхня трохи опукла — гірше для дрібних "
                      "корпусів.",
        po.ENIG: "Тонкий шар золота на нікелі: ідеально рівно — для дрібних корпусів, BGA й ламелей; довго "
                 "зберігається.",
    },
    "goldThickness": {
        1: "1 мікродюйм золота — звичайне ENIG.",
        2: "2 мікродюйми — товстіше золото, витримує більше вставлянь; дорожче.",
    },
    "copperWeight": {
        1: "1 oz ≈ 35 мкм міді — стандарт.",
        2: "2 oz ≈ 70 мкм — доріжки витримують більший струм і краще відводять тепло.",
    },
    "innerCopper": {
        0.5: "0,5 oz ≈ 17 мкм міді на внутрішніх шарах — стандарт.",
        1: "1 oz ≈ 35 мкм міді на внутрішніх шарах.",
        2: "2 oz ≈ 70 мкм міді на внутрішніх шарах — для великих струмів.",
    },
    "impedance": {
        "No requirement": "Хвильовий опір доріжок не контролюється — для більшості плат.",
        "±10% (±5Ω if value≤50Ω)": "JLCPCB витримає хвильовий опір доріжок (напр. 50 Ом) з допуском ±10 % за "
                                   "вибраним стекапом.",
    },
    "viaCovering": {
        1: "Отвір закритий маскою зверху й знизу — звичайний вибір, без покриття.",
        2: "Отвір і кільце навколо відкриті й покриті, як контакти — до них можна торкнутися щупом.",
        3: "Отвір заглушений фарбою маски — недорого, але поверхня над ним трохи нерівна.",
        4: "Отвір заповнений епоксидом і закритий міддю — рівна поверхня, перехід можна ставити в контакт (BGA).",
        5: "Отвір заповнений мідною пастою й закритий — рівно, краще проводить тепло й струм; найдорожче.",
    },
    "mvhc": {
        "0.3mm/(0.4/0.45mm)": "Отвір 0,3 мм, майданчик 0,4–0,45 мм — стандарт, без доплати.",
        "0.25mm/(0.35/0.4mm)": "Отвір 0,25 мм, майданчик 0,35–0,4 мм — трохи щільніше, з доплатою.",
        "0.2mm/(0.3/0.35mm)": "Отвір 0,2 мм, майданчик 0,3–0,35 мм — для щільного монтажу, з доплатою.",
        "0.15mm/(0.25/0.3mm)": "Отвір 0,15 мм, майданчик 0,25–0,3 мм — дуже щільно, дорожче.",
        "0.1mm/(0.2/0.25mm)": "Отвір 0,1 мм, майданчик 0,2–0,25 мм — найменший і найдорожчий.",
    },
    "bot": {
        "±0.2mm(Regular)": "Контур плати з точністю ±0,2 мм — звичайне фрезерування.",
        "±0.1mm(Precision)": "Контур з точністю ±0,1 мм — фрезерування у два проходи; для щільних корпусів і "
                             "роз'ємів по краю.",
    },
    "cpf": {
        "No": "Плата йде у виробництво одразу після перевірки JLCPCB.",
        "Yes": "JLCPCB надішле виробничий файл листом — ви перевіряєте й підтверджуєте до виробництва.",
    },
    "markOnPcb": {
        1: "На платі нічого зайвого — без номера й коду.",
        4: "На кожній платі 2D-код із серійним номером — для простежуваності партій.",
    },
    "flyingProbeTest": {
        2: "Кожну плату перевіряють рухомі щупи — без оснастки, для будь-якої партії.",
        6: "Плату притискають до стенда з голками — швидко для великих серій, але потрібна оснастка.",
    },
    "goldFinger": {
        0: "Без ламелей.",
        1: "Позолочені контакти по краю плати — щоб вставляти її в роз'єм.",
        2: "Ламелі зі скошеним під 45° краєм — плата легше входить у роз'єм.",
    },
    "castellatedHoles": {
        0: "Без напівотворів.",
        1: "Металізовані напівотвори по одному краю — модуль паяється прямо на іншу плату.",
        2: "Напівотвори по двох краях плати.",
        3: "Напівотвори по трьох краях плати.",
        4: "Напівотвори по всіх чотирьох краях плати.",
    },
    "pth": {
        "No": "Звичайні отвори — виводи паяються.",
        "Yes (Tolerance +/-0.05mm)": "Отвори з точністю ±0,05 мм — контакти запресовуються без пайки.",
    },
    "edgePlating": {
        "No": "Край плати без міді.",
        "Yes": "Мідь заходить на торці плати — краще екранування й заземлення по краю.",
    },
    "backdrill": {
        "No": "Металізація на всю глибину отвору; нижня частина — зайвий «хвіст».",
        "Yes": "Зайвий «хвіст» металізації висвердлюють — менше відбиттів на швидких сигналах.",
    },
    "hic": {
        "No": "Плати в пакеті без індикатора.",
        "Yes": "У пакеті картка-індикатор: змінила колір — плати набрали вологи, перед монтажем їх треба просушити.",
    },
    "kelvin": {
        "No": "Звичайний електротест.",
        "Yes": "Опір кожного металізованого отвору міряють чотирма щупами — видно навіть тонку тріщину.",
    },
    "paper": {
        "No": "Плати лежать стосом без прокладок.",
        "Yes": "Між платами — аркуш паперу, щоб не дряпалися.",
    },
}
MANY_LAYERS = "{n} шарів міді: щільний монтаж, швидкі сигнали й окремі шари землі та живлення."

DRAW = {
    "plateType": _plate, "layer": _layers, "productType": _product, "differentDesign": _designs,
    "panelFlag": _panel, "needTechnics": _rails, "thickness": _thickness, "pcbColor": _color, "tg": _tg,
    "surfaceFinish": _finish, "goldThickness": _gold, "copperWeight": _copper, "innerCopper": _inner,
    "impedance": _impedance, "viaCovering": _via, "mvhc": _mvhc, "bot": _outline, "cpf": _cpf, "markOnPcb": _mark,
    "flyingProbeTest": _probe, "goldFinger": _fingers, "castellatedHoles": _castellated, "pth": _pressfit,
    "edgePlating": _edge, "backdrill": _backdrill, "hic": _hic, "kelvin": _kelvin, "paper": _paper,
}
ROW_DRAW = {"width": _size, "length": _size, "panelX": _panel_xy, "panelY": _panel_xy,
            "technicsSize": lambda: _rails(3), "impedanceTemplateCode": _stackup}


def picture(key: str, value) -> str:
    draw = DRAW.get(key)
    if draw is None:
        return ""
    try:
        return draw(value) or ""
    except (TypeError, ValueError):
        return ""


def row_picture(key: str) -> str:
    draw = ROW_DRAW.get(key)
    return draw() if draw else ""


def tip_text(key: str, value) -> str:
    texts = TEXTS.get(key) or {}
    if value in texts:
        return texts[value]
    if key == "layer" and str(value).isdigit() and int(value) > 4:
        return MANY_LAYERS.format(n=int(value))
    return ""


@lru_cache(maxsize=1)
def for_form() -> dict:
    """Підказки форми: {ключ: {"pic": малюнок параметра, "choices": {str(значення): {"t", "pic"}}}} — незмінні,
    рахуються раз на процес."""
    out = {}
    for o in po.OPTIONS:
        key = o["key"]
        choices = {}
        for value, _label in o.get("choices") or ():
            t, pic = tip_text(key, value), picture(key, value)
            if t or pic:
                choices[str(value)] = {"t": t, "pic": pic}
        row = row_picture(key)
        if choices or row:
            out[key] = {"pic": row, "choices": choices}
    return out


@lru_cache(maxsize=1)
def version() -> str:
    """Коротка версія підказок (у адресі gerber/tips/?v=) — браузер бере нові після зміни малюнків чи текстів."""
    return hashlib.sha1(json.dumps(for_form(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
