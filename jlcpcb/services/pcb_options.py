"""
jlcpcb/services/pcb_options.py — параметри плати JLCPCB однією таблицею: що показати людині (назва, варіанти,
підказка — як у формі jlcpcb.com) і як перетворити вибір на pcbParam для `calculate` / `create`.

Коди й типи — з офіційної документації JLCPCB Open API (локально API_marketplace/JLCAPI, коротко —
jlcpcb/JLCPCB_API.md): pcbColor 0–6, surfaceFinish 0–3, viaCovering 1–5, impedanceFlag "yes"/"no",
insideCuprumThickness — рядок, опції вищого рівня — serviceConfigVos [{serviceConfigCode, serviceConfigShow,
configOptionShow}]. Ними користуються форма «Нове PCB замовлення» і майстер «по кроках».

  OPTIONS             — [{key, label, group, kind pills|number|text, choices [(значення, назва)], default, help,
                          service (код, назва JLCPCB) — опція serviceConfigVos, when — коли показувати}];
  defaults()          — вибір за замовчуванням;
  clean(values, for_order) → (pcbParam, помилки) — правила JLCPCB перевіряються до запиту;
  service_vos(values) — serviceConfigVos (лише змінене проти типового);
  from_audit(audit)   — що JLCPCB прочитав з Gerber (шари, розмір);
  from_order(raw)     — параметри наявного замовлення (V2 або V1) → вибір людини — «Замовити зі змінами»;
  describe(values)    — коротко: «2 шари · 100 × 80 мм · 1,6 мм · зелена · HASL без свинцю · 5 шт.»;
  COST_LABELS, SERVICE_NAMES — назви статей вартості й опцій JLCPCB українською.
"""
from __future__ import annotations

import math

LEARN = "https://jlcpcb.com/capabilities/pcb-capabilities"
STACKUP_URL = "https://jlcpcb.com/impedance"
IMPEDANCE_CALC_URL = "https://jlcpcb.com/pcb-impedance-calculator"

# Кількості, які приймає JLCPCB (як у формі на сайті; свої — 3 шт., 8 шт. — не можна)
QTY_CHOICES = (5, 10, 15, 20, 25, 30, 50, 75, 100, 125, 150, 200, 250, 300, 350, 400, 450, 500, 600, 700, 800, 900,
               1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000, 6500, 7000, 7500, 8000, 8500, 9000,
               9500, 10000, 11000, 12000, 13000, 14000, 15000, 16000, 17000, 18000, 19000, 25000, 30000, 40000,
               50000, 60000, 70000)

GROUPS = (("base", "Основне"), ("spec", "Параметри плати"), ("high", "Підвищені вимоги"),
          ("more", "Додатково"))

FR4, ALUMINUM, COPPER_CORE, ROGERS, TEFLON, FLEX = 1, 2, 4, 5, 6, 7
HASL_LEAD, HASL_FREE, ENIG, OSP = 0, 1, 2, 3

OPTIONS = (
    # ── Основне ──────────────────────────────────────────────────────────────
    {"key": "plateType", "label": "Матеріал основи", "group": "base", "default": FR4,
     "choices": ((FR4, "FR-4"), (FLEX, "Flex (гнучка)"), (ALUMINUM, "Алюміній"), (COPPER_CORE, "Мідна основа"),
                 (ROGERS, "Rogers"), (TEFLON, "PTFE Teflon")),
     "help": "FR-4 — звичайна жорстка плата, підходить майже завжди. Flex — тонка гнучка плівка, легша й "
             "компактніша. Алюміній і мідна основа краще відводять тепло (світлодіоди, живлення), отвір від 1 мм. "
             "Rogers і Teflon — для високих частот і швидких сигналів.", "learn": LEARN},
    {"key": "layer", "label": "Шарів", "group": "base", "default": 2,
     "choices": ((1, "1"), (2, "2"), (4, "4"), (6, "6"), (8, "8"), (10, "10"), (12, "12"), (14, "14"), (16, "16")),
     "help": "Скільки шарів міді. Одношарова має маску лише з одного боку. Непарну кількість (3, 5) JLCPCB "
             "робить як наступну парну — вибирайте 4 або 6."},
    {"key": "width", "label": "Ширина, мм", "group": "base", "kind": "number", "default": 100, "min": 3,
     "max": 670, "float": True, "help": "Розмір однієї плати або панелі з файлу. JLCPCB сам читає його з Gerber."},
    {"key": "length", "label": "Довжина, мм", "group": "base", "kind": "number", "default": 100, "min": 3,
     "max": 670, "float": True},
    {"key": "qty", "label": "Кількість", "group": "base", "kind": "number", "default": 5, "min": 5,
     "max": 70000, "hint_choices": QTY_CHOICES, "list": QTY_CHOICES,
     "help": "Окремих плат або панелей (для панелі — кількість панелей). Лише кількості зі списку JLCPCB. "
             "Від 100 шт. краще спершу замовити кілька на пробу."},
    {"key": "productType", "label": "Тип продукції", "group": "base", "default": "ind", "ui_only": True,
     "choices": (("ind", "Промислова / побутова"), ("aero", "Авіація й космос"), ("med", "Медицина")),
     "help": "Для авіації й медицини JLCPCB вимагає 4-провідний тест Кельвіна, а для 4 і 6 шарів ще й FR-4 "
             "TG155 — Minerva ввімкне їх сама."},
    # ── Параметри плати ──────────────────────────────────────────────────────
    {"key": "differentDesign", "label": "Різних дизайнів", "group": "spec", "default": 1,
     "choices": ((1, "1"), (2, "2"), (3, "3"), (4, "4")),
     "help": "Скільки різних плат у файлі, розділених V-різом, перемичками або фрезеруванням."},
    {"key": "panelFlag", "label": "Формат поставки", "group": "spec", "default": 0,
     "choices": ((0, "Окремі плати"), (2, "Панель з вашого файлу"), (1, "Панель від JLCPCB")),
     "help": "Окремі плати — як у файлі. Панель з вашого файлу — ви самі склали панель. Панель від JLCPCB — "
             "JLCPCB складе панель з V-різом (лише прямокутні й круглі плати)."},
    {"key": "panelX", "label": "Плат у панелі по X", "group": "spec", "kind": "number", "default": 1, "min": 1,
     "max": 30, "when": "panel"},
    {"key": "panelY", "label": "Плат у панелі по Y", "group": "spec", "kind": "number", "default": 1, "min": 1,
     "max": 30, "when": "panel"},
    {"key": "needTechnics", "label": "Технологічні поля", "group": "spec", "default": 0, "when": "jlcpanel",
     "choices": ((0, "Без полів"), (3, "Зверху й знизу"), (4, "Зліва й справа"), (2, "З чотирьох боків")),
     "help": "Смуги по краях панелі для монтажного автомата."},
    {"key": "technicsSize", "label": "Ширина поля, мм", "group": "spec", "kind": "number", "default": 5, "min": 3,
     "max": 20, "when": "rails"},
    {"key": "thickness", "label": "Товщина, мм", "group": "spec", "default": 1.6, "float": True,
     "choices": ((0.4, "0,4"), (0.6, "0,6"), (0.8, "0,8"), (1.0, "1,0"), (1.2, "1,2"), (1.6, "1,6"), (2.0, "2,0")),
     "help": "Товщина готової плати, допуск ±10 %. 0,4 мм — лише з ENIG і без панелі; 0,6 мм — до 100 × 100 мм; "
             "0,8–1,0 мм — до 300 × 300 мм."},
    {"key": "pcbColor", "label": "Колір маски", "group": "spec", "default": 0,
     "choices": ((0, "Зелена"), (6, "Фіолетова"), (1, "Червона"), (2, "Жовта"), (3, "Синя"), (4, "Біла"),
                 (5, "Чорна")),
     "help": "Маска захищає доріжки й не пускає припій поза контакти. Зелена — найшвидша. Маркування біле, "
             "на білій масці — чорне."},
    {"key": "tg", "label": "Матеріал (TG)", "group": "spec", "default": "", "service": ("FT155", "Material Type"),
     "choices": (("", "FR-4 TG135 (стандарт)"), ("FR-4 TG155", "FR-4 TG155"), ("FR-4 TG170", "FR-4 TG170")),
     "when": "fr4", "free": True,
     "help": "TG — температура, до якої плата тримає форму й властивості. Вищий TG — для гарячих умов і "
             "безсвинцевої пайки в кілька проходів."},
    {"key": "brand", "label": "Бренд матеріалу", "group": "spec", "default": "",
     "service": ("OR_BR", "order_plate_brand"), "when": "fr4", "free": True,
     "choices": (("", "Без вимог"), ("KB", "KB"), ("Shengyi", "Shengyi"), ("Nan Ya (Taiwan, China)", "Nan Ya")),
     "help": "Без вимог — матеріал вибирає JLCPCB; з брендом — саме цей виробник."},
    {"key": "surfaceFinish", "label": "Покриття контактів", "group": "spec", "default": HASL_FREE,
     "choices": ((OSP, "OSP"), (HASL_LEAD, "HASL зі свинцем"), (HASL_FREE, "HASL без свинцю"), (ENIG, "ENIG")),
     "help": "HASL — дешево й добре паяється, поверхня трохи нерівна. ENIG — рівна золота поверхня для дрібних "
             "корпусів і BGA, довго зберігається. OSP — рівне й дешеве, але не для напівотворів, press-fit і ламелей."},
    {"key": "goldThickness", "label": "Товщина золота", "group": "spec", "default": 1, "when": "enig",
     "choices": ((1, "1 U″"), (2, "2 U″"))},
    # ── Підвищені вимоги ─────────────────────────────────────────────────────
    {"key": "copperWeight", "label": "Мідь зовнішніх шарів", "group": "high", "default": 1,
     "choices": ((1, "1 oz"), (2, "2 oz")),
     "help": "Товщина міді зверху й знизу. 2 oz — для великих струмів."},
    {"key": "innerCopper", "label": "Мідь внутрішніх шарів", "group": "high", "default": 0.5, "float": True,
     "when": "multilayer", "choices": ((0.5, "0,5 oz"), (1, "1 oz"), (2, "2 oz"))},
    {"key": "impedanceTemplateCode", "label": "Стекап JLCPCB", "group": "high", "kind": "text", "default": "",
     "when": "multilayer", "form_only": True, "max": 64,
     "help": "Порядок шарів міді й ізоляції. Потрібен, коли рахуєте імпеданс доріжок.", "learn": STACKUP_URL},
    {"key": "impedance", "label": "Контроль імпедансу", "group": "high", "default": "No requirement",
     "service": ("IM_TR", "Impedance Control"), "when": "multilayer", "form_only": True,
     "choices": (("No requirement", "Ні"), ("±10% (±5Ω if value≤50Ω)", "Так, ±10 %")),
     "help": "JLCPCB витримає імпеданс за вибраним стекапом. Ширину доріжок порахуйте калькулятором JLCPCB.",
     "learn": IMPEDANCE_CALC_URL},
    {"key": "viaCovering", "label": "Перехідні отвори", "group": "high", "default": 1,
     "choices": ((1, "Закриті маскою"), (2, "Відкриті"), (3, "Заглушені маскою"), (4, "Заповнені епоксидом"),
                 (5, "Заповнені мідною пастою")),
     "help": "Закриті маскою — без покриття, звичайний вибір для 1–2 шарів. Відкриті — покриті як контакти. "
             "Заглушені маскою — дешево, поверхня нерівна. Заповнені епоксидом або мідною пастою й закриті — "
             "рівно, можна перехід у контакті (BGA), дорожче."},
    {"key": "mvhc", "label": "Мін. отвір / діаметр", "group": "high", "default": "0.3mm/(0.4/0.45mm)",
     "service": ("MVHC", "Min via hole size/diameter"), "when": "multilayer",
     "choices": (("0.3mm/(0.4/0.45mm)", "0,3 мм / 0,4–0,45 мм"), ("0.25mm/(0.35/0.4mm)", "0,25 мм / 0,35–0,4 мм"),
                 ("0.2mm/(0.3/0.35mm)", "0,2 мм / 0,3–0,35 мм"), ("0.15mm/(0.25/0.3mm)", "0,15 мм / 0,25–0,3 мм"),
                 ("0.1mm/(0.2/0.25mm)", "0,1 мм / 0,2–0,25 мм")),
     "help": "Найменший отвір переходу й діаметр його майданчика (на 0,1–0,15 мм більший). Від 0,3 мм / 0,4 мм — "
             "без доплати."},
    {"key": "bot", "label": "Допуск контуру", "group": "high", "default": "±0.2mm(Regular)",
     "service": ("BOT", "Board Outline Tolerance"),
     "choices": (("±0.2mm(Regular)", "±0,2 мм (звичайний)"), ("±0.1mm(Precision)", "±0,1 мм (точний)")),
     "help": "Точне фрезерування — у два проходи з базуванням по отворах у платі."},
    {"key": "cpf", "label": "Підтвердити виробничий файл", "group": "high", "default": "No",
     "service": ("CPF", "Confirm Production file"),
     "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Інженери JLCPCB підготують виробничий файл і надішлють його вам листом на перевірку. До 300 $ — "
             "48 годин на відповідь, далі плата йде у виробництво; дорожчі — лише після вашого підтвердження."},
    {"key": "markOnPcb", "label": "Маркування на платі", "group": "high", "default": 1,
     "choices": ((1, "Без маркування"), (4, "2D-код (серійний номер)")),
     "help": "Без маркування — на платі нічого зайвого. 2D-код — серійний номер для простежуваності "
             "(розмір і місце — на сайті JLCPCB)."},
    {"key": "flyingProbeTest", "label": "Електротест", "group": "high", "default": 2,
     "choices": ((2, "Повний (літаючі щупи)"), (6, "Тест-стенд")),
     "help": "Кожну плату перевіряють на обриви й замикання. Тест-стенд — швидко, для великих серій, за "
             "окрему оснастку."},
    {"key": "goldFinger", "label": "Золоті ламелі", "group": "high", "default": 0,
     "choices": ((0, "Ні"), (1, "Так"), (2, "Так, зі скосом 45°")),
     "help": "Позолочені контакти по краю плати (роз'єм). Золото — лише з покриттям ENIG, з HASL ламелі будуть HASL."},
    {"key": "castellatedHoles", "label": "Напівотвори по краю", "group": "high", "default": 0,
     "choices": ((0, "Ні"), (1, "1 край"), (2, "2 краї"), (3, "3 краї"), (4, "4 краї")),
     "help": "Металізовані отвори, розрізані по краю плати (модулі, що паяються на іншу плату). Діаметр від 0,5 мм."},
    {"key": "pth", "label": "Press-fit отвори", "group": "high", "default": "No",
     "service": ("PTH", "Press-Fit Hole"),
     "choices": (("No", "Ні"), ("Yes (Tolerance +/-0.05mm)", "Так (±0,05 мм)")),
     "help": "Отвори з точним допуском під запресовування контактів без пайки."},
    {"key": "edgePlating", "label": "Металізація торців", "group": "high", "default": "No",
     "service": ("ME_TR", "Edge Plating"), "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Мідь по краю плати: міцніше, краще екранування й заземлення."},
    {"key": "backdrill", "label": "Зворотне свердління", "group": "high", "default": "No",
     "service": ("BKDG", "Backdrill"), "when": "multilayer4", "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Зайву частину металізованого отвору висвердлюють — для швидких сигналів. Які отвори — "
             "вкажіть у примітці."},
    {"key": "hic", "label": "Індикатор вологості", "group": "high", "default": "No",
     "service": ("HIC", "Humidity Indicator Card"), "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Картка в пакеті змінює колір, якщо плати набрали вологи й перед монтажем їх треба просушити."},
    # ── Додатково ────────────────────────────────────────────────────────────
    {"key": "kelvin", "label": "4-провідний тест Кельвіна", "group": "more", "default": "No",
     "service": ("4WKT", "4-Wire Kelvin Test"), "when": "not1", "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Точне вимірювання опору металізованих отворів. Обов'язковий для авіації й медицини."},
    {"key": "paper", "label": "Папір між платами", "group": "more", "default": "No",
     "service": ("PPBP", "Paper between PCBs"), "choices": (("No", "Ні"), ("Yes", "Так")),
     "help": "Прокладка між платами в пакеті, щоб не дряпались."},
    {"key": "remark", "label": "Примітка для JLCPCB", "group": "more", "kind": "text", "default": "", "max": 400,
     "help": "Англійською: що треба врахувати (глухі пази, зворотне свердління тощо)."},
)
BY_KEY = {o["key"]: o for o in OPTIONS}
SERVICE_OPTIONS = {o["service"][0]: o for o in OPTIONS if o.get("service")}

COLOR_BY_NAME = {"green": 0, "red": 1, "yellow": 2, "blue": 3, "white": 4, "black": 5, "purple": 6}
FINISH_BY_NAME = {"hasl(with lead)": HASL_LEAD, "leadfree hasl-rohs": HASL_FREE, "leadfree hasl": HASL_FREE,
                  "hasl lead-free": HASL_FREE, "enig-rohs": ENIG, "enig": ENIG, "osp": OSP}
# adornPut для getAvailablePlateBrandAndTg
FINISH_ADORN = {HASL_LEAD: "HASL(with lead)", HASL_FREE: "LeadFree HASL-RoHS", ENIG: "ENIG-RoHS", OSP: "osp"}

# Старі ключі (до 12.2026: форма вгадувала коди) → нові
_OLD_PLATE = {0: FR4, 1: ALUMINUM, 2: FLEX, 3: COPPER_CORE, 4: ROGERS, 5: TEFLON}
_OLD_MVHC = {0: "0.3mm/(0.4/0.45mm)", 1: "0.25mm/(0.35/0.4mm)", 2: "0.2mm/(0.3/0.35mm)", 3: "0.15mm/(0.25/0.3mm)"}

# Статті вартості calculate (pcbCostInfo) — українською
COST_LABELS = {
    "stencilFee": "Плати", "projectFee": "Інженерна підготовка", "spellFee": "Панелізація",
    "adornPutFee": "Покриття", "testsFee": "Електротест", "fillFee": "Плівка / заповнення",
    "achieveFee": "Терміновість", "charFontColor": "Колір маски", "halfHoleFee": "Напівотвори",
    "bigBoardFee": "Велика плата", "cuprumThicknessFee": "Мідь зовнішніх шарів",
    "insideCuprumThicknessFee": "Мідь внутрішніх шарів", "rimCutFee": "V-різ / фрезерування",
    "specialProcessMoney": "Особливі процеси", "noCodeMoney": "Без номера на платі", "stackupMoney": "Стекап",
    "viaCoveringMoney": "Перехідні отвори", "goldThicknessMoney": "Товщина золота",
    "edgeGrindingMoney": "Шліфування краю", "largeAreaImmersionGoldMoney": "Велика площа ENIG",
    "multipleAchieveMoney": "Терміновість (кілька)", "spellAchieveMoney": "Терміновість панелі",
    "complexTechnicsSizeMoney": "Складний процес", "specialMoney": "Особлива ціна", "otherMoney": "Інше",
    "gradeMoney": "Рівень HDI", "buriedHoleMoney": "Приховані отвори", "pressMoney": "Пресування",
}

# Опції JLCPCB (serviceConfigVos) — назва українською і розділ форми; решту показуємо назвою JLCPCB
SERVICE_NAMES = {
    "FT155": ("Матеріал (TG)", "spec"), "OR_BR": ("Бренд матеріалу", "spec"),
    "MVHC": ("Мін. отвір / діаметр", "high"), "BOT": ("Допуск контуру", "high"),
    "CPF": ("Підтвердити виробничий файл", "high"), "PTH": ("Press-fit отвори", "high"),
    "ME_TR": ("Металізація торців", "high"), "BVH": ("Глухі пази", "high"), "UL": ("Маркування UL", "high"),
    "BKDG": ("Зворотне свердління", "high"), "HIC": ("Індикатор вологості", "high"),
    "IM_TR": ("Контроль імпедансу", "high"), "CKHE": ("Зенковані отвори", "high"),
    "4WKT": ("4-провідний тест Кельвіна", "more"), "PPBP": ("Папір між платами", "more"),
    "AQ": ("Якість зовнішнього вигляду", "more"), "SI_TE": ("Технологія маркування", "more"),
    "PK_BOX": ("Коробка", "more"), "OU_BO": ("Брак у панелі (X-out)", "more"),
    "IR": ("Звіт про перевірку", "more"), "ITR": ("Звіт про імпеданс", "more"),
    "N2B": ("2D-код: місце", "more"), "2DBS": ("2D-код: розмір", "more"), "QRCPT": ("2D-код: що друкувати", "more"),
    "TH_CO": ("Теплопровідність", "spec"), "BR_VO": ("Пробивна напруга", "spec"),
    "CS": ("Будова мідної основи", "spec"), "HFMT": ("Модель матеріалу", "spec"),
}
# Ці опції потребують даних, яких API без сайту не передасть, — вмикати лише на jlcpcb.com
SITE_ONLY_SERVICES = {"BVH"}


def defaults() -> dict:
    return {o["key"]: o["default"] for o in OPTIONS}


def qty_at_least(n) -> int:
    """Найменша кількість JLCPCB, не менша за n (7 плат → 10)."""
    n = _int(n, 5)
    return next((q for q in QTY_CHOICES if q >= n), QTY_CHOICES[-1])


def _int(x, default=0):
    try:
        return int(float(x))
    except (TypeError, ValueError, OverflowError):
        return default


def _float(x, default):
    """Число з відповіді JLCPCB ("1.6", 1.6, "1,6"); не число, 0 або порожньо — default."""
    try:
        v = float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return default
    return v if v and math.isfinite(v) else default


def _num(o, raw):
    if raw in (None, ""):
        return o["default"]
    if isinstance(raw, bool):
        raw = int(raw)
    try:
        v = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"«{o['label']}»: «{raw}» — не число.")
    if not o.get("float"):
        if v != int(v):
            raise ValueError(f"«{o['label']}»: потрібне ціле число.")
        v = int(v)
    if ("min" in o and v < o["min"]) or ("max" in o and v > o["max"]):
        raise ValueError(f"«{o['label']}»: від {o.get('min')} до {o.get('max')}.")
    return v


def _legacy(values: dict) -> dict:
    """Чернетки й замовлення, збережені старою формою, — новими ключами (не змінює переданий dict)."""
    v = dict(values or {})
    old = any(k in v for k in ("baseMaterial", "innerCopperWeight", "silkscreenColor", "boardOutlineTolerance",
                               "minViaHoleSizeAndDiameter", "autoConfirmProductionFile", "remarks"))
    if old and _int(v.get("viaCovering"), -1) in (0, 1, 2, 3, 4):   # стара форма: 0–4 замість 1–5
        v["viaCovering"] = _int(v["viaCovering"]) + 1
    if old and _int(v.get("flyingProbeTest"), 2) == 0:              # «Ні» — тепер лише повний тест
        v["flyingProbeTest"] = 2
    if "baseMaterial" in v and "plateType" not in v:
        v["plateType"] = _OLD_PLATE.get(_int(v["baseMaterial"]), FR4)
    if "innerCopperWeight" in v and "innerCopper" not in v:
        v["innerCopper"] = {1: 0.5, 2: 1}.get(_int(v["innerCopperWeight"]), 0.5)
    if "minViaHoleSizeAndDiameter" in v and "mvhc" not in v:
        v["mvhc"] = _OLD_MVHC.get(_int(v["minViaHoleSizeAndDiameter"]), BY_KEY["mvhc"]["default"])
    if "boardOutlineTolerance" in v and "bot" not in v:
        v["bot"] = "±0.1mm(Precision)" if _int(v["boardOutlineTolerance"]) == 1 else "±0.2mm(Regular)"
    if "remarks" in v and "remark" not in v:
        v["remark"] = v["remarks"]
    if "autoConfirmProductionFile" in v and "cpf" not in v:
        v["cpf"] = "No" if _int(v["autoConfirmProductionFile"], 1) else "Yes"
    for old in ("baseMaterial", "innerCopperWeight", "minViaHoleSizeAndDiameter", "boardOutlineTolerance",
                "remarks", "autoConfirmProductionFile", "silkscreenColor", "impedanceFlag"):
        v.pop(old, None)
    return v


def shown(o: dict, v: dict) -> bool:
    """Чи діє параметр за поточним вибором (те саме правило — у JS форми, data-when)."""
    when = o.get("when")
    layer, plate = _int(v.get("layer"), 2), _int(v.get("plateType"), FR4)
    panel = _int(v.get("panelFlag"), 0)
    return {
        "panel": panel in (1, 2),
        "jlcpanel": panel == 1,
        "rails": panel == 1 and _int(v.get("needTechnics"), 0) > 0,
        "enig": _int(v.get("surfaceFinish"), HASL_FREE) == ENIG,
        "multilayer": layer >= 4,
        "multilayer4": layer >= 4,
        "fr4": plate == FR4,
        "not1": layer >= 2,
    }.get(when, True)


def parse(values: dict) -> tuple:
    """Вибір людини (рядки форми / збережений dict) → (значення, помилки) — без правил між параметрами."""
    given = _legacy(values)
    out, errors = {}, []
    for o in OPTIONS:
        raw = given.get(o["key"])
        kind = o.get("kind", "pills")
        try:
            if kind == "text":
                v = " ".join(str(raw or "").split())[: o.get("max", 400)]
            elif kind == "number":
                v = _num(o, raw)
            elif isinstance(o["default"], str):
                v = o["default"] if raw is None else " ".join(str(raw).split())
                if o.get("free") or (o.get("service") and v):
                    # матеріал / бренд (getAvailablePlateBrandAndTg) і опції JLCPCB (serviceConfigInfoList
                    # розрахунку) — текстом, як віддав JLCPCB; перевіряє сам JLCPCB
                    v = v[:80]
                elif v not in [c[0] for c in o["choices"]]:
                    raise ValueError(f"«{o['label']}»: такого варіанта немає.")
            else:
                v = _num(o, raw)
                if v not in [c[0] for c in o["choices"]]:
                    raise ValueError(f"«{o['label']}»: такого варіанта немає.")
        except ValueError as e:
            errors.append(str(e))
            v = o["default"]
        out[o["key"]] = v
    if given.get("viaCovering") in (None, "") and out["layer"] >= 4:
        out["viaCovering"] = 3                    # як на сайті: багатошарові — заглушені маскою
    services = given.get("services")
    if isinstance(services, str) and services.strip().startswith("{"):
        import json
        try:
            services = json.loads(services)
        except ValueError:
            services = None
    if isinstance(services, dict):
        out["services"] = {str(k)[:20]: s for k, s in services.items() if isinstance(s, dict)}
    return out, errors


def rules(v: dict) -> list:
    """Правила JLCPCB між параметрами (документація: коди 2099, 2123, 2128, 2803–2808) — до запиту."""
    errors = []
    layer, thick, finish = v["layer"], v["thickness"], v["surfaceFinish"]
    w, h, plate, panel = v["width"], v["length"], v["plateType"], v["panelFlag"]
    if v["qty"] not in QTY_CHOICES:
        near = min(QTY_CHOICES, key=lambda q: abs(q - v["qty"]))
        errors.append(f"Кількість — лише зі списку JLCPCB (найближча — {near} шт.).")
    if thick == 0.4:
        if finish != ENIG:
            errors.append("Товщина 0,4 мм — лише з покриттям ENIG.")
        if panel:
            errors.append("Товщина 0,4 мм — без панелі.")
        if layer == 1:
            errors.append("Товщина 0,4 мм — не для одношарових плат.")
    if thick == 0.6:
        if layer in (1, 4, 6):
            errors.append("Товщина 0,6 мм — не для 1, 4 і 6 шарів.")
        if max(w, h) > 100:
            errors.append("Товщина 0,6 мм — плата до 100 × 100 мм.")
    if thick in (0.8, 1.0) and max(w, h) > 300:
        errors.append("Товщина 0,8–1,0 мм — плата до 300 × 300 мм.")
    if layer == 1 and plate == FR4 and thick == 0.8 and finish == HASL_LEAD:
        errors.append("Одношарова FR-4 0,8 мм — без HASL зі свинцем.")
    if layer == 1 and v["castellatedHoles"]:
        errors.append("Напівотвори — не для одношарових плат.")
    if finish == OSP and (v["castellatedHoles"] or v["goldFinger"] or v["pth"] != "No"):
        errors.append("Покриття OSP — не з напівотворами, press-fit отворами й ламелями.")
    if plate == ALUMINUM:
        if thick not in (1.0, 1.2, 1.6):
            errors.append("Алюміній — товщина 1,0, 1,2 або 1,6 мм.")
        if v["copperWeight"] != 1:
            errors.append("Алюміній — мідь лише 1 oz.")
        if finish not in (HASL_LEAD, HASL_FREE):
            errors.append("Алюміній — лише покриття HASL.")
        if panel:
            errors.append("Алюміній — лише окремі плати, без панелі.")
        if v["goldFinger"] == 2:
            errors.append("Алюміній — ламелі без скосу.")
    if v.get("impedance") != "No requirement" and layer >= 4 and not v.get("impedanceTemplateCode"):
        errors.append("Контроль імпедансу — спершу виберіть стекап.")
    return errors


def apply_product_type(v: dict) -> dict:
    """Авіація / медицина — обов'язкові опції, як вимагає JLCPCB."""
    if v.get("productType") in ("aero", "med"):
        if v["layer"] >= 2:
            v["kelvin"] = "Yes"
        if v["layer"] in (4, 6) and v["plateType"] == FR4 and not v.get("tg"):
            v["tg"] = "FR-4 TG155"
    return v


def _standard(code: str, value) -> bool:
    """Значення, що означає «як за замовчуванням»: стандартний FR-4 (TG135–140), бренд «NO» (без вимог)."""
    s = str(value or "").strip().lower()
    if code == "FT155":
        return not s or "standard" in s or s in ("fr-4 tg135", "fr4 tg135", "fr-4 tg130", "fr4 tg130")
    if code == "OR_BR":
        return s in ("", "no", "none")
    return False


def service_vos(v: dict) -> list:
    """serviceConfigVos: опції з таблиці, змінені проти типового, — лише ті, що діють; потім динамічні з форми
    (список serviceConfigInfoList, який віддав calculate: {код: {show, value, default}})."""
    out, seen = [], set()
    for code, o in SERVICE_OPTIONS.items():
        value = v.get(o["key"], o["default"])
        if value in (o["default"], "", None) or not shown(o, v) or _standard(code, value):
            continue
        out.append({"serviceConfigCode": code, "serviceConfigShow": o["service"][1], "configOptionShow": value})
        seen.add(code)
    for code, s in (v.get("services") or {}).items():
        if code in seen or code in SERVICE_OPTIONS or code in SITE_ONLY_SERVICES:
            continue
        value, default, show = s.get("value"), s.get("default"), s.get("show") or code
        if value in (None, "") or value == default:
            continue
        out.append({"serviceConfigCode": code, "serviceConfigShow": str(show)[:80],
                    "configOptionShow": str(value)[:120]})
    return out


def _oz(x) -> str:
    return f"{float(x):g}"


def clean(values: dict, for_order: bool = False) -> tuple:
    """Вибір людини → (pcbParam для calculate / create, помилки). Поля й типи — за документацією JLCPCB;
    необов'язкові зі значенням за замовчуванням не надсилаються (як у прикладах JLCPCB)."""
    v, errors = parse(values)
    v = apply_product_type(v)
    errors += rules(v)
    layer, panel = v["layer"], v["panelFlag"]
    p = {
        "layer": layer,
        "width": v["width"],
        "length": v["length"],
        "qty": v["qty"],
        "thickness": v["thickness"],
        "pcbColor": v["pcbColor"],
        "surfaceFinish": v["surfaceFinish"],
        "copperWeight": v["copperWeight"],
        "goldFinger": v["goldFinger"],
        "materialDetails": 0,
        "panelFlag": panel,
        "panelByJLCPCB_X": v["panelX"] if panel else 0,
        "panelByJLCPCB_Y": v["panelY"] if panel else 0,
        "differentDesign": v["differentDesign"],
        "flyingProbeTest": v["flyingProbeTest"],
        "viaCovering": v["viaCovering"],
        "isAddCustomerCode": "nocode" if v["markOnPcb"] == 1 else "no",
        "impedanceFlag": "yes" if v.get("impedance") not in ("No requirement", None, "") and layer >= 4 else "no",
        "serviceConfigVos": service_vos(v),
    }
    if v["plateType"] != FR4:                    # у прикладах JLCPCB для FR-4 поле не надсилається
        p["plateType"] = v["plateType"]
    if layer >= 4:
        p["insideCuprumThickness"] = _oz(v["innerCopper"])
        if v.get("impedanceTemplateCode"):
            p["impedanceTemplateCode"] = v["impedanceTemplateCode"]
    if v["surfaceFinish"] == ENIG:
        p["goldThickness"] = v["goldThickness"]
    if v["castellatedHoles"]:
        p["castellatedHoles"] = v["castellatedHoles"]
    if v["markOnPcb"] != 1:
        p["markOnPcb"] = v["markOnPcb"]
        p["serialQrCodeConfigData"] = {"qrCodeFormat": 1, "qrLocation": 1}
    if panel == 1:
        p["needTechnics"] = v["needTechnics"]
        if v["needTechnics"]:
            p["technicsSize"] = v["technicsSize"]
    if v["remark"]:
        p["orderDetailsRemark"] = v["remark"]
    if for_order:
        p["autoConfirmProductionFile"] = v.get("cpf") != "Yes"
    return p, errors


# Помилка формату параметра, що має типове значення, — повтор без нього (поле необов'язкове на боці JLCPCB)
RETRY_WITHOUT = {2108: ("goldFinger", 0), 2120: ("castellatedHoles", 0), 2121: ("flyingProbeTest", 2),
                 2605: ("cascadeStructure", None)}


def without_default(p: dict, code) -> dict | None:
    """pcbParam без поля, на яке JLCPCB поскаржився (RETRY_WITHOUT), якщо воно типове; інакше None."""
    rule = RETRY_WITHOUT.get(code)
    if not rule or rule[0] not in p:
        return None
    key, default = rule
    if default is not None and p.get(key) != default:
        return None
    return {k: val for k, val in p.items() if k != key}


def plate_brand_args(values: dict) -> dict:
    """Аргументи JLCAPIClient.get_plate_brands для поточного вибору."""
    v, _ = parse(values)
    return {"layer": v["layer"], "thickness": v["thickness"], "copper": v["copperWeight"],
            "inner_copper": v["innerCopper"] if v["layer"] > 2 else None, "plate_type": v["plateType"],
            "castellated": bool(v["castellatedHoles"]), "finish": FINISH_ADORN.get(v["surfaceFinish"])}


def stackup_args(values: dict) -> dict:
    """Аргументи JLCAPIClient.get_impedance_templates для поточного вибору."""
    v, _ = parse(values)
    return {"layer": v["layer"], "thickness": v["thickness"], "copper": v["copperWeight"],
            "inner_copper": v["innerCopper"], "plate_type": v["plateType"]}


def from_audit(audit: dict) -> dict:
    """Перевірка Gerber JLCPCB (audit/get) → що відомо про плату: шари (stencilLayer), ширина / довжина
    (setWidth / setLength). Непарні шари — до наступних парних, як робить JLCPCB."""
    if not isinstance(audit, dict):
        return {}
    src = audit
    for k in ("data", "result", "auditResult", "pcbInfo"):
        if isinstance(src.get(k), dict):
            src = src[k]
    out = {}

    def first(*names):
        for n in names:
            val = src.get(n)
            if val not in (None, "", 0, "0"):
                return val
        return None

    layer = first("stencilLayer", "layer", "layers", "layerCount")
    w = first("setWidth", "width", "boardWidth", "pcbWidth")
    h = first("setLength", "length", "height", "boardLength", "pcbLength")
    allowed = [c[0] for c in BY_KEY["layer"]["choices"]]
    try:
        if layer is not None:
            n = int(float(layer))
            n = n + 1 if n > 2 and n % 2 else n
            if n in allowed:
                out["layer"] = n
    except (TypeError, ValueError):
        pass
    for key, val in (("width", w), ("length", h)):
        try:
            if val is not None and 3 <= float(val) <= 670:
                out[key] = round(float(val), 2)
        except (TypeError, ValueError):
            pass
    return out


def audit_notes(audit: dict) -> dict:
    """Зауваги перевірки Gerber (technologyDiscernRecordResult): {red, yellow, blue, green} — списки рядків."""
    res = (audit or {}).get("technologyDiscernRecordResult") if isinstance(audit, dict) else None
    out = {}
    if isinstance(res, dict):
        for color in ("red", "yellow", "blue", "green"):
            items = res.get(color) or []
            if isinstance(items, list) and items:
                out[color] = [str(x)[:300] for x in items[:80]]
    return out


def _svc_values(vos) -> dict:
    out = {}
    for s in vos or []:
        if isinstance(s, dict) and s.get("serviceConfigCode"):
            out[str(s["serviceConfigCode"]).upper()] = s.get("configOptionShow")
    return out


def _first_pcb(raw: dict) -> dict:
    for item in raw.get("orderItem") or []:
        pcb = item.get("pcbItem") if isinstance(item, dict) else None
        if pcb:
            return pcb
    return {}


def _from_v2(v2: dict) -> dict:
    out = defaults()
    plate = _int(v2.get("plateType"), FR4)
    bestrow = _int(v2.get("adornBestrow"), 0)
    out.update({
        "layer": _int(v2.get("stencilLayer"), 2) or 2,
        "width": _float(v2.get("stencilWidth"), out["width"]),
        "length": _float(v2.get("stencilLength"), out["length"]),
        "qty": _int(v2.get("stencilCounts"), 5) or 5,
        "thickness": _float(v2.get("stencilPly"), 1.6),
        "pcbColor": COLOR_BY_NAME.get(str(v2.get("adornColor") or "").lower(), 0),
        "surfaceFinish": FINISH_BY_NAME.get(str(v2.get("adornPut") or "").lower(), HASL_FREE),
        "flyingProbeTest": 6 if str(v2.get("testProduct")) == "6" else 2,
        "copperWeight": 2 if _float(v2.get("cuprumThickness"), 1) >= 2 else 1,
        "goldFinger": {"0": 0, "1": 1, "2": 1, "3": 2}.get(str(v2.get("goldFingerBevel") or "0"), 0),
        "castellatedHoles": min(max(_int(v2.get("halfHoleNumber"), 1), 1), 4)
        if str(v2.get("halfHole")).lower() == "yes" else 0,
        "plateType": plate if plate in (FR4, ALUMINUM, COPPER_CORE, ROGERS, TEFLON, FLEX) else FR4,
        "remark": str(v2.get("orderRemark") or "")[:400],
        "impedanceTemplateCode": str(v2.get("impedanceTemplateCode") or ""),
        "panelFlag": {1: 0, 2: 2, 3: 1}.get(_int(v2.get("customerSestencilType"), 1), 0),
        "panelX": _int(v2.get("stencilCountX"), 1) or 1,
        "panelY": _int(v2.get("stencilCountY"), 1) or 1,
    })
    if bestrow in (1, 2, 3, 4, 5):
        out["viaCovering"] = bestrow
    elif out["layer"] >= 4:
        out["viaCovering"] = 3
    inner = _float(v2.get("insideCuprumThickness"), None)
    if inner:
        out["innerCopper"] = inner
    if str(v2.get("goldThickness")) in ("1", "2"):
        out["goldThickness"] = int(v2["goldThickness"])
    mark = v2.get("markOnPcb") if isinstance(v2.get("markOnPcb"), dict) else {}
    out["markOnPcb"] = 4 if _int(mark.get("markOnPcbType"), 1) == 4 else 1
    svc, extra = _svc_values(v2.get("serviceConfigVos")), {}
    for code, value in svc.items():
        o = SERVICE_OPTIONS.get(code)
        if value is None:
            continue
        if not o:
            extra[code] = {"value": value}
        elif value in [c[0] for c in o["choices"]]:
            out[o["key"]] = value
        elif code == "FT155":
            out["tg"] = "FR-4 TG170" if "170" in str(value) else ("FR-4 TG155" if "155" in str(value) else "")
        elif code == "IM_TR" and value != "No requirement":
            out["impedance"] = BY_KEY["impedance"]["choices"][1][0]
    if extra:
        out["services"] = extra
    return out


def _from_v1(p: dict) -> dict:
    out = defaults()
    out.update({
        "layer": _int(p.get("layer"), 2) or 2,
        "width": _float(p.get("width"), out["width"]),
        "length": _float(p.get("length"), out["length"]),
        "qty": _int(p.get("count"), 5) or 5,
        "thickness": _float(p.get("thickness"), 1.6),
        "pcbColor": COLOR_BY_NAME.get(str(p.get("pcbColor") or "").lower(), 0),
        "surfaceFinish": FINISH_BY_NAME.get(str(p.get("surfaceFinish") or "").lower(), HASL_FREE),
        "copperWeight": 2 if _float(p.get("copperWeight"), 1) >= 2 else 1,
        "goldFinger": {"2": 2, "1": 1}.get(str(p.get("goldFinger")), 0),
        "panelFlag": _int(p.get("panelFlag"), 0) if _int(p.get("panelFlag"), 0) in (0, 1, 2) else 0,
        "panelX": _int(p.get("panelByJLCPCB_X"), 1) or 1,
        "panelY": _int(p.get("panelByJLCPCB_Y"), 1) or 1,
        "differentDesign": min(max(_int(p.get("differentDesign"), 1), 1), 4),
        "flyingProbeTest": 6 if str(p.get("testProduct")) == "6" else 2,
        "castellatedHoles": min(max(_int(p.get("halfHoleNumber"), 1), 1), 4)
        if str(p.get("halfHole")).lower() == "yes" else 0,
    })
    if out["layer"] >= 4:
        out["viaCovering"] = 3
    return out


def from_order(raw: dict, pcb: dict | None = None) -> dict:
    """Параметри наявного замовлення → вибір людини (для «Замовити зі змінами»).
    Порядок: збережений вибір Minerva (pcb_values) → V2 (raw['v2'], повні параметри й опції) → V1 pcbItem."""
    raw = raw if isinstance(raw, dict) else {}
    if not pcb and isinstance(raw.get("pcb_values"), dict):
        return {**defaults(), **raw["pcb_values"]}
    v2_list = (raw.get("v2") or {}).get("pcbOrderInfoDataList") if isinstance(raw.get("v2"), dict) else None
    v2_list = [x for x in (v2_list or []) if isinstance(x, dict)]
    v2 = None
    if pcb and pcb.get("produceCode"):
        v2 = next((x for x in v2_list if x.get("orderCode") == pcb.get("produceCode")), None)
    elif v2_list:
        v2 = next((x for x in v2_list if str(x.get("orderStatus")) != "0"), v2_list[0])
    if v2:
        return _from_v2(v2)
    if not pcb and isinstance(raw.get("pcb_param"), dict):        # старі замовлення з Minerva: pcbParam
        p = _legacy(raw["pcb_param"])
        known = {k: p[k] for k in p if k in BY_KEY}
        if p.get("panelByJLCPCB_X"):
            known["panelX"], known["panelY"] = p.get("panelByJLCPCB_X") or 1, p.get("panelByJLCPCB_Y") or 1
        if p.get("insideCuprumThickness"):
            known["innerCopper"] = p["insideCuprumThickness"]
        if p.get("orderDetailsRemark"):
            known["remark"] = p["orderDetailsRemark"]
        return {**defaults(), **known}
    p = pcb if pcb is not None else _first_pcb(raw)
    return _from_v1(p) if p else defaults()


def _label(key, value) -> str:
    o = BY_KEY.get(key)
    if not o or "choices" not in o:
        return str(value)
    for val, name in o["choices"]:
        if val == value:
            return name
    return str(value)


def describe(p: dict) -> str:
    if not p:
        return ""
    d, _ = parse(p)
    n = d["layer"]
    parts = [f"{n} шар{'и' if 2 <= n <= 4 else 'ів' if n > 4 else ''}",
             f"{d['width']:g} × {d['length']:g} мм".replace(".", ","), f"{d['thickness']:g} мм".replace(".", ","),
             _label("pcbColor", d["pcbColor"]).lower(), _label("surfaceFinish", d["surfaceFinish"]),
             f"{d['qty']} шт."]
    if d["plateType"] != FR4:
        parts.insert(0, _label("plateType", d["plateType"]))
    return " · ".join(parts)
