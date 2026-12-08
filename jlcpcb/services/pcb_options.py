"""
jlcpcb/services/pcb_options.py — параметри плати JLCPCB (pcbParam) однією таблицею: що показати людині (назва,
варіанти, підказка) і як перетворити вибір на тіло запиту `calculate` / `create`.

Коди — ті самі, що в «Нове PCB замовлення» (gerber_order.html), перевірені на робочому API: необов'язкові
параметри зі значенням за замовчуванням не надсилаються — JLCPCB на них відповідає помилками (2603 імпеданс,
2108 золоті контакти…).

  OPTIONS               — [{key, label, kind pills|number, choices [(значення, назва)], default, group, help}];
  defaults()            — pcbParam за замовчуванням;
  from_audit(audit)     — що JLCPCB сам прочитав з Gerber (шари, розмір) → pcbParam;
  clean(values)         — вибір людини (dict з рядками) → pcbParam для API (+ помилки);
  describe(pcb_param)   — коротко людською мовою: «2 шари · 100 × 80 мм · 1,6 мм · зелена · HASL без свинцю».
"""
from __future__ import annotations

GROUPS = (("main", "Основне"), ("look", "Вигляд і покриття"), ("high", "Підвищена точність"),
          ("more", "Додатково"))

OPTIONS = (
    {"key": "baseMaterial", "label": "Матеріал", "group": "main", "default": 0, "optional": True,
     "choices": ((0, "FR-4"), (1, "Алюміній"), (2, "Гнучка (Flex)"), (3, "Мідна основа"), (4, "Rogers"),
                 (5, "PTFE Teflon"))},
    {"key": "layer", "label": "Шарів", "group": "main", "default": 2,
     "choices": ((1, "1"), (2, "2"), (4, "4"), (6, "6"), (8, "8"), (10, "10"), (12, "12"))},
    {"key": "width", "label": "Ширина, мм", "group": "main", "kind": "number", "default": 100, "min": 3,
     "max": 600, "float": True},
    {"key": "length", "label": "Довжина, мм", "group": "main", "kind": "number", "default": 100, "min": 3,
     "max": 600, "float": True},
    {"key": "qty", "label": "Кількість плат", "group": "main", "kind": "number", "default": 5, "min": 1,
     "max": 1_000_000, "hint_choices": (5, 10, 15, 20, 25, 30, 50, 100, 200, 500, 1000)},
    {"key": "differentDesign", "label": "Різних дизайнів у файлі", "group": "main", "default": 1,
     "choices": ((1, "1"), (2, "2"), (3, "3"), (4, "4"))},
    {"key": "panelFlag", "label": "Панелізація", "group": "main", "default": 0,
     "choices": ((0, "Окремі плати"), (1, "Панель від нас"), (2, "Панель від JLCPCB"))},
    {"key": "thickness", "label": "Товщина, мм", "group": "main", "default": 1.6, "float": True,
     "choices": ((0.4, "0,4"), (0.6, "0,6"), (0.8, "0,8"), (1.0, "1,0"), (1.2, "1,2"), (1.6, "1,6"), (2.0, "2,0"))},
    {"key": "pcbColor", "label": "Колір маски", "group": "look", "default": 0,
     "choices": ((0, "🟩 Зелена"), (1, "🟥 Червона"), (2, "🟨 Жовта"), (3, "🟦 Синя"), (4, "⬜ Біла"),
                 (5, "⬛ Чорна"), (6, "🟪 Фіолетова"))},
    {"key": "silkscreenColor", "label": "Колір маркування", "group": "look", "default": 0, "optional": True,
     "choices": ((0, "Білий"), (1, "Чорний"))},
    {"key": "surfaceFinish", "label": "Покриття", "group": "look", "default": 1,
     "choices": ((1, "HASL без свинцю"), (0, "HASL зі свинцем"), (2, "ENIG (золото)"), (3, "OSP"))},
    {"key": "copperWeight", "label": "Мідь зовнішніх шарів", "group": "look", "default": 1,
     "choices": ((1, "1 oz"), (2, "2 oz"))},
    {"key": "innerCopperWeight", "label": "Мідь внутрішніх шарів", "group": "look", "default": 1,
     "multilayer": True, "choices": ((1, "0,5 oz"), (2, "1 oz"))},
    {"key": "viaCovering", "label": "Перехідні отвори", "group": "look", "default": 0, "optional": True,
     "choices": ((0, "Закриті маскою"), (1, "Відкриті"), (2, "Заглушені"), (3, "Заповнені епоксидом"),
                 (4, "Заповнені мідною пастою"))},
    {"key": "flyingProbeTest", "label": "Електротест", "group": "look", "default": 2,
     "choices": ((2, "Так"), (0, "Ні"))},
    {"key": "goldFinger", "label": "Золоті контакти (ламелі)", "group": "high", "default": 0, "optional": True,
     "choices": ((0, "Ні"), (1, "Так")), "help": "Ламелі на краю плати — тоді покриття ENIG."},
    {"key": "boardOutlineTolerance", "label": "Допуск контуру", "group": "high", "default": 0, "optional": True,
     "choices": ((0, "±0,2 мм"), (1, "±0,1 мм"))},
    {"key": "impedanceFlag", "label": "Контроль імпедансу", "group": "high", "default": 0, "optional": True,
     "choices": ((0, "Ні"), (1, "Так"))},
    {"key": "minViaHoleSizeAndDiameter", "label": "Мін. отвір / діаметр", "group": "high", "default": 0,
     "optional": True, "choices": ((0, "0,3 / 0,4 мм"), (1, "0,25 / 0,35 мм"), (2, "0,2 / 0,3 мм"),
                                   (3, "0,15 / 0,25 мм"))},
    {"key": "castellatedHoles", "label": "Напівотвори по краю", "group": "more", "default": 0, "optional": True,
     "choices": ((0, "Ні"), (1, "Так")), "help": "Мінімальний отвір 0,6 мм; край має бути металізований."},
    {"key": "autoConfirmProductionFile", "label": "Підтвердити виробничі файли", "group": "more", "default": 1,
     "order_only": True, "choices": ((1, "Автоматично"), (0, "Я перегляну сам на сайті"))},
    {"key": "remarks", "label": "Примітка для JLCPCB", "group": "more", "kind": "text", "default": "",
     "optional": True, "max": 500},
)
BY_KEY = {o["key"]: o for o in OPTIONS}


def defaults() -> dict:
    return {o["key"]: o["default"] for o in OPTIONS}


def _num(o, raw):
    if raw in (None, ""):
        return o["default"]
    try:
        v = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"«{o['label']}»: «{raw}» — не число.")
    if not o.get("float"):
        if v != int(v):
            raise ValueError(f"«{o['label']}»: потрібне ціле число.")
        v = int(v)
    if "min" in o and v < o["min"] or "max" in o and v > o["max"]:
        raise ValueError(f"«{o['label']}»: від {o.get('min')} до {o.get('max')}.")
    return v


def clean(values: dict, for_order: bool = False) -> tuple:
    """→ (pcbParam, помилки). Необов'язкові зі значенням за замовчуванням — не надсилаються; мідь внутрішніх шарів —
    лише для 4+ шарів; «Підтвердити виробничі файли» — лише в замовленні."""
    out, errors = {}, []
    for o in OPTIONS:
        raw = values.get(o["key"])
        kind = o.get("kind", "pills")
        try:
            if kind == "text":
                v = " ".join(str(raw or "").split())[: o.get("max", 500)]
            elif kind == "number":
                v = _num(o, raw)
            else:
                v = _num(o, raw)
                allowed = [c[0] for c in o["choices"]]
                if v not in allowed:
                    raise ValueError(f"«{o['label']}»: такого варіанта немає.")
        except ValueError as e:
            errors.append(str(e))
            continue
        out[o["key"]] = v
    layer = out.get("layer", 2)
    for o in OPTIONS:
        k = o["key"]
        if k not in out:
            continue
        if o.get("optional") and out[k] in (o["default"], "", None):
            out.pop(k)
        elif o.get("multilayer") and layer <= 2:
            out.pop(k)
        elif o.get("order_only") and not for_order:
            out.pop(k)
        elif k == "differentDesign" and out[k] <= 1:
            out.pop(k)
    if out.get("goldFinger") and out.get("surfaceFinish") != 2:
        errors.append("Золоті контакти — лише з покриттям ENIG.")
    return out, errors


def from_audit(audit: dict) -> dict:
    """Перевірка Gerber JLCPCB (audit/get) → що відомо про плату: шари, ширина, довжина. Назви полів у відповіді
    різняться — беремо перше відоме."""
    if not isinstance(audit, dict):
        return {}
    src = audit
    for k in ("data", "result", "auditResult", "pcbInfo"):
        if isinstance(src.get(k), dict):
            src = src[k]
    out = {}

    def first(*names):
        for n in names:
            v = src.get(n)
            if v not in (None, "", 0, "0"):
                return v
        return None

    layer = first("layer", "layers", "layerCount", "stencilLayer")
    w = first("width", "boardWidth", "pcbWidth", "x")
    h = first("length", "height", "boardLength", "pcbLength", "y")
    try:
        if layer is not None and int(float(layer)) in [c[0] for c in BY_KEY["layer"]["choices"]]:
            out["layer"] = int(float(layer))
    except (TypeError, ValueError):
        pass
    for key, v in (("width", w), ("length", h)):
        try:
            if v is not None and 3 <= float(v) <= 600:
                out[key] = round(float(v), 2)
        except (TypeError, ValueError):
            pass
    return out


def _label(key, value) -> str:
    o = BY_KEY.get(key)
    if not o or "choices" not in o:
        return str(value)
    for v, name in o["choices"]:
        if v == value:
            return name
    return str(value)


def describe(p: dict) -> str:
    if not p:
        return ""
    d = {**defaults(), **p}
    parts = [f"{d['layer']} шар{'и' if 2 <= d['layer'] <= 4 else 'ів' if d['layer'] > 4 else ''}",
             f"{d['width']:g} × {d['length']:g} мм".replace(".", ","), f"{d['thickness']:g} мм".replace(".", ","),
             _label("pcbColor", d["pcbColor"]).split(" ", 1)[-1].lower(), _label("surfaceFinish", d["surfaceFinish"]),
             f"{d['qty']} шт."]
    if d.get("baseMaterial"):
        parts.insert(0, _label("baseMaterial", d["baseMaterial"]))
    return " · ".join(parts)
