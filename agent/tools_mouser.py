"""🧮 Mouser і оцінка BOM для агента (MCP `/api/v1/mcp/`, REST `/api/v1/agent/tools/<назва>/`, agent/toolsets.py).

Читання (запити до Mouser Search / Order API — ліміт Mouser 30 на хвилину й 1000 на день):
  mouser_search      — деталі за номерами (Mouser № або MPN, до 10) або словами: ціни за ступенями, склад, min / mult,
                       строк, життєвий цикл, заміна, посилання;
  mouser_alternatives — 🔁 заміна / аналоги для деталі, якої немає на Mouser (застарілої, якої мало): параметри з опису
                       → пошук → вердикт same / close / differs з поясненням (suppliers/services/mouser_alt.py);
  estimate_bom       — оцінити BOM без збереження (до ESTIMATE_MAX позицій): для кожного тиражу — що купити, за скільки,
                       чого бракує на Mouser, наш склад (suppliers/services/bom.py, у транзакції, що відкочується);
  find_bom_estimates / get_bom_estimate — збережені оцінки «🧮 Оцінка BOM» (без мережі);
  compare_bom_estimates — ⚖️ дві оцінки «було → стало»: що додано / прибрано / замінено, суми тиражів і різниця
                       (suppliers/services/bom_compare.py, без мережі);
  mouser_orders / get_mouser_order      — історія замовлень Mouser і закупівлі Minerva, у які вони вже перейшли.
Пропозиції (людина ✓ у «🧩 Завдання агенту»):
  propose_bom_estimate  — зберегти BOM як оцінку (пошук цін Mouser почнеться сам);
  propose_bom_choice    — для позиції оцінки: інша деталь Mouser або «не купувати»;
  propose_mouser_cart   — кошик Mouser для тиражу (+ чернетка закупівлі PO);
  propose_mouser_import — замовлення Mouser → закупівлі Minerva.
Права: перегляд оцінок — suppliers.view_bomestimate; замовлення — ще й inventory.view_purchaseorder; нова оцінка —
suppliers.add_bomestimate; вибір / кошик — suppliers.change_bomestimate; імпорт — inventory.add_purchaseorder.
Замовлення на Mouser агент не оформлює й не оплачує — це робить людина на сайті Mouser.
"""
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction

from agent.models import AgentProposal
from agent.toolsets import clamp, one_line, propose, require

VIEW = 'suppliers.view_bomestimate'
ADD = 'suppliers.add_bomestimate'
CHANGE = 'suppliers.change_bomestimate'
PO_VIEW = 'inventory.view_purchaseorder'
PO_ADD = 'inventory.add_purchaseorder'
ESTIMATE_MAX = 80
OUT_MAX = 9000
FALLBACK_AGENT = 8

_LINE = {'type': 'object', 'properties': {
    'mpn': {'type': 'string', 'description': 'Артикул виробника (Manufacturer Part Number)'},
    'manufacturer': {'type': 'string'}, 'qty': {'type': 'number', 'description': 'Кількість на 1 плату / виріб'},
    'refs': {'type': 'string', 'description': 'Позначення: R1, R2…'}, 'description': {'type': 'string'},
    'mouser_pn': {'type': 'string', 'description': 'Mouser №, якщо відомий'},
    'jlcpcb_pn': {'type': 'string', 'description': 'JLCPCB / LCSC C-номер (C25804), якщо відомий'},
    'sku': {'type': 'string', 'description': 'Артикул Minerva, якщо позиція — наш товар'},
    'dnp': {'type': 'boolean', 'description': 'Не ставиться / не купувати'}}}
_BOARDS = {'type': 'array', 'items': {'type': 'integer', 'minimum': 1}, 'description': 'Тиражі, напр. [1, 10, 100]'}
_EVIDENCE = {'type': 'string', 'description': 'Чому: звідки BOM, що просила людина, цифри'}
_EST = {'type': 'integer', 'description': '#id оцінки BOM (find_bom_estimates)'}
_PLATFORM = {'type': 'string', 'enum': ['mouser', 'digikey', 'jlcpcb'],
             'description': 'Де шукати: mouser (за замовчуванням), digikey або jlcpcb (деталі для монтажу на JLCPCB, '
                            'USD; C-номер; Basic / Preferred — без доплати, Extended — ще плата за котушку)'}
_PLATFORMS = {'type': 'array', 'items': {'type': 'string', 'enum': ['mouser', 'digikey', 'jlcpcb']}, 'maxItems': 3,
              'description': 'Де шукати деталі: ["mouser"] (за замовчуванням), ["digikey"], ["jlcpcb"] або кілька — '
                             'тоді окрема оцінка на кожній і порівняння «де дешевше» першої з кожною іншою. JLCPCB: '
                             'після пошуку Minerva сама підставляє «✓ такі самі» аналоги для позицій без деталі, без '
                             'MPN і тих, яких JLCPCB не продає; ⏳ передзамовлення — JLCPCB докупить'}

SEARCH = {'name': 'mouser_search',
          'description': 'Пошук на Mouser або DigiKey (platform; наживо): part_numbers — до 10 номерів (номер деталі '
                         'платформи або MPN; exact=false — номери, що починаються так), або query — слова («10k 0603 '
                         '1%»). Для кожної деталі: номер деталі, MPN, виробник, опис, ціни за ступенями (валюта — з '
                         'налаштувань платформи), на складі, min / кратність, строк, життєвий цикл, пакування DigiKey, '
                         'посилання й даташит.',
          'input_schema': {'type': 'object', 'properties': {
              'part_numbers': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 10},
              'exact': {'type': 'boolean'}, 'query': {'type': 'string'}, 'platform': _PLATFORM,
              'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20}}}}
ESTIMATE = {'name': 'estimate_bom',
            'description': f'Оцінити BOM на Mouser без збереження (до {ESTIMATE_MAX} позицій; ~2 с на кожні 10 номерів): '
                           'деталь для кожної позиції (точний MPN і виробник → у наявності, не котушка, дешевше), для '
                           'кожного тиражу — скільки купити (запас %, min і кратність Mouser, вигідніший ступінь ціни, '
                           'наш склад для товарів Minerva), ціна, сума, чого немає / мало на складі Mouser, строк, '
                           'застарілі. platforms ["mouser", "digikey"] — на обох і порівняння: де дешевше кожна '
                           'позиція й «кожну там, де дешевше» для тиражу. estimate замість lines — позиції наявної '
                           'оцінки (напр. уже порахованої на Mouser): за замовчуванням шукає на іншій платформі й '
                           'порівнює з нею. Зберегти як оцінку в Minerva — propose_bom_estimate.',
            'input_schema': {'type': 'object', 'properties': {
                'lines': {'type': 'array', 'items': _LINE, 'maxItems': ESTIMATE_MAX}, 'boards': _BOARDS,
                'estimate': {'type': 'integer', 'description': 'Замість lines — позиції оцінки BOM #id '
                                                               '(find_bom_estimates); тиражі й запас — як у ній'},
                'platforms': _PLATFORMS,
                'spare_pct': {'type': 'integer', 'minimum': 0, 'maximum': 200},
                'use_stock': {'type': 'boolean', 'description': 'Враховувати склад Minerva (за замовчуванням так)'}}}}
ALT = {'name': 'mouser_alternatives',
       'description': 'Заміна / аналоги на Mouser (наживо) для деталі, якої немає на Mouser, застарілої або якої мало: '
                      'Minerva бере параметри з опису (вид, номінал, допуск, напруга, потужність, струм, корпус, '
                      'діелектрик, контактів, рядів, крок, монтаж, штирі / гнізда), шукає на Mouser і для кожного '
                      'кандидата дає вердикт: same — усі ці параметри підтверджено в описі Mouser, close — нічого не '
                      'суперечить, але чогось Mouser не вказав, differs — чим саме відрізняється; склад, min / кратність, '
                      'строк і ціну для потрібної кількості. estimate + position — позиція збереженої оцінки BOM '
                      '(людина побачить той самий результат у вікні 🔁 позиції); або вільно mpn / manufacturer / '
                      'description / refs. ai=true — ще й 🧠 AI розшифрує MPN і назве відомі аналоги інших виробників '
                      '(кожен перевіряється на Mouser; витрати — з бюджету AI власника). До 4 запитів Search API. '
                      'Поставити деталь у позицію — propose_bom_choice.',
       'input_schema': {'type': 'object', 'properties': {
           'estimate': _EST, 'position': {'type': 'integer', 'description': '№ позиції в оцінці'},
           'mpn': {'type': 'string'}, 'manufacturer': {'type': 'string'},
           'description': {'type': 'string', 'description': 'Опис з параметрами: «Resistor 4,7k 1% 0402», '
                                                           '«Pin header 1x4 2.54mm THT»'},
           'refs': {'type': 'string', 'description': 'Позначення (R1, C3, X2) — підказка виду деталі'},
           'qty': {'type': 'integer', 'minimum': 1, 'description': 'Скільки штук потрібно (наявність і ціна)'},
           'ai': {'type': 'boolean'}, 'refresh': {'type': 'boolean', 'description': 'Шукати знову (інакше — '
                                                                                    'збережений результат за добу)'},
           'platform': {**_PLATFORM, 'description': 'Для вільного mpn / description: mouser (за замовчуванням) або '
                                                    'digikey; для estimate — платформа оцінки'},
           'limit': {'type': 'integer', 'minimum': 1, 'maximum': 15}}}}
FIND = {'name': 'find_bom_estimates',
        'description': 'Збережені оцінки BOM («🧮 Оцінка BOM»): #id, назва, платформа (Mouser / DigiKey), той самий '
                       'BOM на іншій платформі, звідки, позицій, суми за тиражами, кошик Mouser, закупівля. query — '
                       'назва, файл, MPN або номер деталі в позиціях.',
        'input_schema': {'type': 'object', 'properties': {'query': {'type': 'string'},
                                                          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}}}}
GET = {'name': 'get_bom_estimate',
       'description': 'Оцінка BOM повністю (без запитів до Mouser, з останніх знайдених цін): позиції — що, на плату, '
                      'деталь Mouser і стан підбору (✓ / ✋ / ❔ кілька варіантів з іншими варіантами / ✗), склад, '
                      'строк, для кожного тиражу купити × ціна = сума, наш склад, що з цього вже купували (закупівлі); '
                      'підсумки тиражів, кошик Mouser і закупівля.',
       'input_schema': {'type': 'object', 'properties': {'estimate': _EST}, 'required': ['estimate']}}
COMPARE = {'name': 'compare_bom_estimates',
           'description': 'Порівняти дві збережені оцінки BOM (без запитів до Mouser / DigiKey): a — «було», b — '
                          '«стало». Позиції парами (той самий MPN; інакше ті самі позначення R1, C2… — «замінено»): '
                          'додано, прибрано, замінено, інша кількість на плату, інша деталь, лише ціна; для кожного '
                          'тиражу сума A і B, різниця й звідки вона. Оцінки різних платформ (той самий BOM на Mouser і '
                          'DigiKey) — де дешевше кожна позиція й «кожну там, де дешевше». Обидві оцінки рахуються на '
                          'тих самих тиражах (boards; за замовчуванням — тиражі обох оцінок), кожна зі своїми '
                          'налаштуваннями.',
           'input_schema': {'type': 'object', 'properties': {
               'a': {'type': 'integer', 'description': '#id оцінки «було»'},
               'b': {'type': 'integer', 'description': '#id оцінки «стало»'}, 'boards': _BOARDS},
               'required': ['a', 'b']}}
ORDERS = {'name': 'mouser_orders',
          'description': 'Історія замовлень Mouser (наживо, Order API): дата, Web №, Sales Order №, PO Number, хто, стан '
                         'у Mouser і закупівля Minerva (PO), якщо замовлення вже імпортовано.',
          'input_schema': {'type': 'object', 'properties': {'days': {'type': 'integer', 'minimum': 1, 'maximum': 730}}}}
ORDER = {'name': 'get_mouser_order',
         'description': 'Одне замовлення Mouser (наживо): позиції (Mouser №, MPN, виробник, Customer PN, к-сть, ціна, '
                        'сума), трек-номери, доставка, сума, стан і закупівля Minerva.',
         'input_schema': {'type': 'object', 'properties': {
             'order': {'type': 'string', 'description': 'Web № або Sales Order №'}}, 'required': ['order']}}
P_EST = {'name': 'propose_bom_estimate',
         'description': 'Запропонувати зберегти BOM як оцінку в Minerva (людина підтвердить ✓; тоді Minerva сама '
                        'знайде деталі у фоні — на кожній вибраній платформі окрема оцінка). Позиції — як в '
                        'estimate_bom; estimate — той самий BOM, що в наявній оцінці, ще на іншій платформі (потім '
                        '«⚖️ Порівняти платформи» / compare_bom_estimates).',
         'input_schema': {'type': 'object', 'properties': {
             'name': {'type': 'string'}, 'lines': {'type': 'array', 'items': _LINE, 'maxItems': 500}, 'boards': _BOARDS,
             'estimate': {'type': 'integer', 'description': 'Замість lines — оцінка BOM #id: та сама на кожній з '
                                                            'platforms, де її ще немає (за замовчуванням — на іншій '
                                                            'платформі)'},
             'platforms': _PLATFORMS,
             'project': {'type': 'string', 'description': 'Код проєкту P-… або #id'},
             'product_sku': {'type': 'string', 'description': 'Замість lines — BOM цього товару Minerva'},
             'evidence': _EVIDENCE}, 'required': ['evidence']}}
P_CHOICE = {'name': 'propose_bom_choice',
            'description': 'Запропонувати для позиції оцінки BOM (людина ✓): mouser_pn — купувати цю деталь Mouser '
                           '(запам\'ятовується для цього MPN), або skip=true — не купувати (DNP / є своє), skip=false — '
                           'знову купувати.',
            'input_schema': {'type': 'object', 'properties': {
                'estimate': _EST, 'position': {'type': 'integer', 'description': '№ позиції в оцінці'},
                'mouser_pn': {'type': 'string'}, 'skip': {'type': 'boolean'}, 'evidence': _EVIDENCE},
                'required': ['estimate', 'position', 'evidence']}}
P_CART = {'name': 'propose_mouser_cart',
          'description': 'Запропонувати кошик Mouser для тиражу оцінки BOM (людина ✓): Minerva створить / оновить '
                         'кошик через Cart API з кількостями, як у get_bom_estimate, і (draft_po, за замовчуванням так) '
                         'чернетку закупівлі. Оформлює й оплачує замовлення людина на сайті Mouser.',
          'input_schema': {'type': 'object', 'properties': {
              'estimate': _EST, 'boards': {'type': 'integer', 'minimum': 1}, 'draft_po': {'type': 'boolean'},
              'evidence': _EVIDENCE}, 'required': ['estimate', 'boards', 'evidence']}}
P_IMPORT = {'name': 'propose_mouser_import',
            'description': 'Запропонувати перенести замовлення Mouser у закупівлі Minerva (людина ✓): orders — Web / Sales '
                           'Order № (або all=true — усі за days днів). Повтор не дублює — оновлює ту саму закупівлю.',
            'input_schema': {'type': 'object', 'properties': {
                'orders': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 50}, 'all': {'type': 'boolean'},
                'days': {'type': 'integer', 'minimum': 1, 'maximum': 730}, 'evidence': _EVIDENCE},
                'required': ['evidence']}}

TOOLS = [SEARCH, ALT, ESTIMATE, FIND, GET, COMPARE, ORDERS, ORDER, P_EST, P_CHOICE, P_CART, P_IMPORT]
KINDS = {AgentProposal.MOUSER: '🧮 BOM і компоненти'}
APPLY_PERMS = (ADD, CHANGE, PO_ADD)


def tools_for(user) -> list:
    if user is None or not user.has_perm(VIEW):
        return []
    out = [SEARCH, ALT, ESTIMATE, FIND, GET, COMPARE]
    if user.has_perm(PO_VIEW):
        out += [ORDERS, ORDER]
    if user.has_perm(ADD):
        out.append(P_EST)
    if user.has_perm(CHANGE):
        out += [P_CHOICE, P_CART]
    if user.has_perm(PO_ADD) and user.has_perm(PO_VIEW):
        out.append(P_IMPORT)
    return out


def _err(e):
    from agent.tools import ToolError
    return ToolError(str(e))


def _cut(text) -> str:
    return text if len(text) <= OUT_MAX else text[:OUT_MAX].rstrip() + '\n… (скорочено)'


def _part_text(p) -> str:
    breaks = ', '.join(f'{q}+ {pr}' for q, pr in (p.get('breaks') or [])[:6])
    bits = [f"{p['mouser_pn']} · MPN {p['mpn']} · {p['manufacturer']}", one_line(p.get('description'), 120),
            f"на складі {p.get('stock', 0)}" + (f", очікується {p['on_order'][0]['qty']} ({p['on_order'][0]['date']})"
                                               if p.get('on_order') else ''),
            f"min {p.get('min')} · кратно {p.get('mult')}" + (f" · строк {p['lead_time']}" if p.get('lead_time') else ''),
            f"ціни ({p.get('currency') or '—'}): {breaks or 'немає'}"]
    if p.get('lifecycle'):
        bits.append(('⛔ ' if p.get('obsolete') else '') + p['lifecycle'] +
                    (f" · заміна {p['replacement']}" if p.get('replacement') else ''))
    if p.get('reel'):
        bits.append('котушка (reel)')
    if p.get('package'):
        bits.append(f"пакування {p['package']}" + (f" · Marketplace {p.get('seller') or ''}".rstrip()
                                                    if p.get('marketplace') else ''))
    if p.get('url'):
        bits.append(p['url'])
    return '\n   '.join(bits)


def mouser_search(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from suppliers.services import platforms
    from suppliers.services.mouser import MouserError
    plat = _platform(args.get('platform'))
    numbers = [str(x).strip() for x in (args.get('part_numbers') or []) if str(x).strip()][:10]
    query = ' '.join(str(args.get('query') or '').split())
    limit = clamp(args.get('limit'), 10, 1, 20)
    if not numbers and not query:
        from agent.tools import ToolError
        raise ToolError('потрібні part_numbers або query')
    try:
        c = platforms.client(plat)
        parts = c.search_numbers(numbers, exact=args.get('exact', True) is not False) if numbers \
            else c.search_keyword(query, limit)
    except MouserError as e:
        raise _err(e)
    if not parts:
        return f'{platforms.name(plat)} нічого не знайшов.'
    return _cut(f'{platforms.name(plat)} — знайдено {len(parts)}:\n'
                + '\n'.join(f'• {_part_text(p)}' for p in parts[:limit]))


def mouser_alternatives(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from types import SimpleNamespace

    from agent.tools import ToolError
    from suppliers.services import bom, mouser_alt
    from suppliers.services.mouser import MouserError
    qty = clamp(args.get('qty'), 0, 0, 10_000_000)
    if args.get('estimate') not in (None, ''):
        est = _estimate(ctx, args.get('estimate'))
        line = est.lines.filter(position=clamp(args.get('position'), 0, 0, 100000)).first()
        if line is None:
            raise ToolError(f'у оцінці #{est.pk} немає позиції {args.get("position")}')
        boards = bom.parse_boards(est.boards)
        where = f'оцінка #{est.pk}, позиція {line.position}'
    else:
        line = SimpleNamespace(pk=None, position=None, part={}, qty_per=1,
                               mpn=one_line(args.get('mpn'), 120), manufacturer=one_line(args.get('manufacturer'), 120),
                               description=one_line(args.get('description'), 300), refs=one_line(args.get('refs'), 200))
        if not (line.mpn or line.description):
            raise ToolError('потрібні estimate + position або mpn / description')
        boards, where = [1], ''
    client = None
    if args.get('estimate') in (None, ''):
        from suppliers.services import platforms
        line.estimate = SimpleNamespace(platform=_platform(args.get('platform')))
        client = platforms.client(line.estimate.platform)
    try:
        res = mouser_alt.find(line, ai=bool(args.get('ai')), user=ctx.task.owner, boards=boards,
                              refresh=bool(args.get('refresh')), need=qty or None, client=client)
    except MouserError as e:
        raise _err(e)
    limit = clamp(args.get('limit'), 10, 1, 15)
    head = ' · '.join(x for x in (line.mpn, line.manufacturer, mouser_alt.line_text(line)[:120]) if x)
    want = ', '.join(w['text'] + (' (AI)' if w['ai'] else '') for w in res['want']) or 'параметрів в описі не знайдено'
    c = res['counts']
    out = [f'🔁 Аналоги для: {head}' + (f' ({where})' if where else '') + f' — потрібно {res["need"]} шт',
           f'Що шукали: {want}',
           f'Запити до {res.get("where") or "Mouser"}: {res["calls"]} · ' + '; '.join(res['queries'])
           + (f' · номери: {", ".join(res["numbers"])}' if res['numbers'] else ''),
           f'✓ такі самі: {c.get("same", 0)} · ≈ схожі: {c.get("close", 0)} · ✗ відрізняються: {c.get("differs", 0)}'
           f' · у наявності на {res["need"]} шт: {c.get("in_stock", 0)}']
    ai = res.get('ai') or {}
    if ai.get('used'):
        out.append('🧠 AI: ' + (ai.get('note') or '') + (f' · ${ai["cost"]}' if ai.get('cost') else ''))
        if ai.get('equivalents'):
            out.append('🧠 AI назвав аналоги: ' + ', '.join(
                f'{e["mpn"]} ({"є" if e.get("found") else "немає"} на {res.get("where") or "Mouser"})'
                for e in ai['equivalents']))
    if ai.get('error'):
        out.append(f'🧠 AI: {ai["error"]}')
    if res.get('note'):
        out.append(f'⚠️ {res["note"]}')
    marks = {'ok': '✓', 'better': '✓', 'unknown': '?', 'warn': '≈', 'bad': '✗'}
    for p in res['parts'][:limit]:
        checks = ', '.join(marks[x['state']] + ' ' + x['text'] + (f' → {x["have"]}' if x.get('have') else '')
                           for x in p['checks'])
        tags = ' '.join(t for t, on in (('⭐ Mouser радить як заміну', 'replacement' in p['origin']),
                                        ('🧠 відомий аналог', 'ai' in p['origin'])) if on)
        price = f'{p["buy_qty"]} шт × {p["price_need"]} {p["currency"]}' if p.get('price_need') else 'без ціни'
        out.append(f'• [{p["verdict"]}] {p["mouser_pn"]} · MPN {p["mpn"]} · {p["manufacturer"]} — на складі '
                   f'{p["stock"]} · {price}' + (f' · строк {p["lead_days"]} дн.' if p.get('lead_days') else '')
                   + (' · ⛔ ' + p['lifecycle'] if p.get('obsolete') else '') + (f' · {tags}' if tags else '')
                   + f'\n   {one_line(p["description"], 140)}' + (f'\n   параметри: {checks}' if checks else '')
                   + (f'\n   {p["url"]}' if p.get('url') else ''))
    if not res['parts']:
        out.append(f'{res.get("where") or "Mouser"} нічого підхожого не знайшов.')
    return _cut('\n'.join(out))


def _lines_from(args, cap):
    from agent.tools import ToolError
    raw = args.get('lines') or []
    if not isinstance(raw, list) or not raw:
        raise ToolError('lines — список позицій BOM')
    if len(raw) > cap:
        raise ToolError(f'забагато позицій ({len(raw)}) — до {cap}')
    out = []
    for i, it in enumerate(raw, start=1):
        if not isinstance(it, dict):
            raise ToolError(f'lines[{i}] — об\'єкт')
        try:
            qty = Decimal(str(it.get('qty', 1) if it.get('qty') not in (None, '') else 1))
        except InvalidOperation:
            raise ToolError(f'lines[{i}].qty — число')
        mpn = str(it.get('mpn') or '').strip()[:120]
        mouser = str(it.get('mouser_pn') or '').strip()[:80]
        sku = str(it.get('sku') or '').strip()[:255]
        jlc = str(it.get('jlcpcb_pn') or '').strip().upper()[:20]
        if jlc and not re.match(r'^C\d{1,9}$', jlc):
            raise ToolError(f'lines[{i}].jlcpcb_pn — C-номер JLCPCB / LCSC (C25804)')
        desc = str(it.get('description') or '').strip()
        if not (mpn or mouser or sku or jlc or desc):
            raise ToolError(f'lines[{i}]: потрібен mpn, mouser_pn, jlcpcb_pn, sku або description')
        out.append({'mpn': mpn, 'manufacturer': str(it.get('manufacturer') or '').strip()[:120], 'qty_per': qty,
                    'refs': str(it.get('refs') or '')[:2000], 'description': str(it.get('description') or '')[:300],
                    'mouser_hint': mouser, 'jlc_hint': jlc, 'sku': sku, 'skip': bool(it.get('dnp')) or qty == 0,
                    'note': 'DNP' if it.get('dnp') else ''})
    return out


def _boards(args) -> str:
    vals = [int(x) for x in (args.get('boards') or []) if str(x).isdigit()]
    return ', '.join(str(v) for v in vals) if vals else '1, 10, 100'


class _Rollback(Exception):
    pass


def _pname(est) -> str:
    from suppliers.services import platforms
    return platforms.name(est.platform)


def _plan_text(est, data, with_before=True) -> str:
    from suppliers.services import bom
    from suppliers.services.mouser_cart import cart_link
    cur = data['currency'] or est.currency
    out = []
    for v in data['variants']:
        line = f"Тираж {v['boards']}: {v['total']:.2f} {cur} · {v['per_board']} {cur} за 1"
        if v['missing']:
            line += f" · ✗ без ціни / не знайдено {v['missing']}"
        if v['short']:
            line += f" · ⚠️ мало на складі {_pname(est)} {v['short']}" + (f" (строк до {v['lead_days']} дн.)"
                                                                         if v['lead_days'] else '')
        if v['from_stock']:
            line += f" · 📦 зі складу Minerva {v['from_stock']}"
        out.append(line)
    c = data['counts']
    out.append(f"Позицій {c['lines']}: ✓ {c['found']} · ❔ вибрати {c['several']} · ✗ {c['none']} · не купувати "
               f"{c['skipped']} · ⛔ застарілих {c['obsolete']}")
    before = bom.bought_before([r['line'] for r in data['rows']]) if with_before and est.pk else {}
    icons = {'exact': '✓', 'chosen': '✋', 'several': '❔', 'none': '✗', 'error': '⚠️', '': '·'}
    for r in data['rows']:
        ln, p = r['line'], r['part']
        head = (f"{ln.position}. {icons.get(ln.match, '·')} {ln.mpn or ln.mouser_hint or '—'}"
                f"{' · ' + ln.manufacturer if ln.manufacturer else ''} · ×{ln.qty_per.normalize():f} на 1")
        if ln.refs:
            head += f' · {one_line(ln.refs, 60)}'
        if ln.skip:
            out.append(head + ' · не купувати')
            continue
        if p.get('mouser_pn'):
            head += (f"\n   Mouser {p['mouser_pn']} (MPN {p['mpn']}, {p['manufacturer']}) · на складі {p.get('stock', 0)}"
                     f" · min {p.get('min')} / ×{p.get('mult')}" + (f" · строк {p['lead_time']}" if p.get('lead_time') else '')
                     + (f" · ⛔ {p.get('lifecycle')}" if p.get('obsolete') else ''))
        if r['have'] is not None:
            head += f" · склад Minerva {r['have']:f}"
        cells = []
        for cell in r['cells']:
            st = cell.get('state')
            if st == 'stock':
                cells.append(f"{cell['boards']}: зі складу")
            elif st in ('ok', 'short'):
                cells.append(f"{cell['boards']}: {cell['qty']} × {cell['unit']} = {cell['total']}"
                             + (' ⚠️' if st == 'short' else '') + (' 💡' if cell.get('note') else ''))
            elif st == 'no_price':
                cells.append(f"{cell['boards']}: {cell['qty']} шт без ціни")
            elif st == 'none':
                cells.append(f"{cell['boards']}: ✗ треба {cell['to_buy']}")
        if cells:
            head += '\n   ' + ' | '.join(cells)
        if ln.match == 'several' and ln.candidates:
            head += '\n   інші варіанти: ' + '; '.join(
                f"{x['mouser_pn']} ({x['manufacturer']}, склад {x['stock']}, від {x['price']})" for x in ln.candidates[:4])
        for b in before.get(ln.pk, [])[:2]:
            head += f"\n   купували: {b['po']} {b['date']:%d.%m.%Y} · {b['qty']:f} шт" + (
                f" × {b['unit']} {b['currency']}" if b['unit'] is not None else '') + (f" · {b['supplier']}" if b['supplier'] else '')
        out.append(head)
    if est.pk and est.cart_key:
        cart = est.cart or {}
        out.append(f"🛒 Кошик Mouser {est.cart_key} на {est.cart_boards} шт: позицій {len(cart.get('items') or [])}, "
                   f"разом {cart.get('merchandise') or '—'} {cart.get('currency') or ''} · {cart_link(est)}")
    if est.pk and est.purchase_order_id:
        po = est.purchase_order
        out.append(f"🗒️ Закупівля {po} — {po.get_status_display()}")
    return '\n'.join(out)


def estimate_bom(ctx, args) -> str:
    owner = ctx.task.owner
    require(owner, VIEW)
    from suppliers.models import MouserSettings
    from suppliers.services import bom
    from suppliers.services.mouser import MouserError
    from suppliers.services import bom_compare, mouser_alt, platforms
    base = _estimate(ctx, args['estimate']) if args.get('estimate') not in (None, '') else None
    if base is not None:
        from agent.tools import ToolError
        lines = bom.lines_of(base)
        if not lines:
            raise ToolError(f'в оцінці BOM #{base.pk} немає позицій')
        if len(lines) > ESTIMATE_MAX:
            raise ToolError(f'в оцінці BOM #{base.pk} {len(lines)} позицій — за раз до {ESTIMATE_MAX}; '
                            f'propose_bom_estimate з estimate порахує її на іншій платформі у фоні')
    else:
        lines = _lines_from(args, ESTIMATE_MAX)
    cfg = MouserSettings.get()
    plats = _platforms(args.get('platforms')) if args.get('platforms') or base is None else \
        _other_platforms(base)
    missing = [f'{platforms.name(p)}: {platforms.missing(p)}' for p in plats if platforms.missing(p)]
    if missing:
        from agent.tools import ToolError
        raise ToolError('; '.join(missing))
    text = ''
    try:
        with transaction.atomic():
            boards = _boards(args) if args.get('boards') or base is None else base.boards
            ests = bom.create_many(owner, 'MCP: оцінка', lines, plats, source='agent', boards=boards, cfg=cfg)
            parts = []
            for est in ests:
                if base is not None:
                    est.spare_pct, est.use_stock = base.spare_pct, base.use_stock
                    est.optimize_breaks = base.optimize_breaks
                if 'spare_pct' in args:
                    est.spare_pct = clamp(args.get('spare_pct'), 0, 0, 200)
                if args.get('use_stock') is False:
                    est.use_stock = False
                est.save()
                bom.match(est, fallback_max=FALLBACK_AGENT)
                if platforms.info(est.platform)['auto_alt'] and mouser_alt.targets(est):
                    alt = mouser_alt.find_many(est, user=owner, ai=False, propose=True, replace_obsolete=True)
                    parts.append(f'🔁 {platforms.name(est.platform)}: ' + mouser_alt.summary_text(alt))
                est.refresh_from_db()
                parts.append((f'── {platforms.ICONS[est.platform]} {platforms.name(est.platform)} ──\n'
                              if len(ests) > 1 else '') + _plan_text(est, bom.plan(est, save=False), with_before=False))
            order = (lambda e: platforms.KEYS.index(platforms.clean(e.platform)))
            if base is not None:
                for est in ests:
                    if platforms.clean(est.platform) == platforms.clean(base.platform):
                        continue
                    a, b = sorted([base, est], key=order)
                    parts.append(f'── ⚖️ Де дешевше: {_pname(a)} ↔ {_pname(b)} (оцінка #{base.pk} — ціни '
                                 f'{_pname(base)} як збережено) ──\n'
                                 + bom_compare.text(bom_compare.compare(a, b, bom.parse_boards(boards)), limit=30))
            else:
                for est in ests[1:]:
                    parts.append(f'── ⚖️ Де дешевше: {_pname(ests[0])} ↔ {_pname(est)} ──\n'
                                 + bom_compare.text(bom_compare.compare(ests[0], est), limit=30))
            text = '\n'.join(parts)
            raise _Rollback
    except _Rollback:
        pass
    except (MouserError, bom.BomError) as e:
        raise _err(e)
    return _cut('Оцінка (не збережено; зберегти — propose_bom_estimate):\n' + text)


def _platform(value) -> str:
    from suppliers.services import platforms
    return value if value in platforms.KEYS else platforms.MOUSER


def _platforms(values) -> list:
    from suppliers.services import platforms
    got = {v for v in (values or []) if v in platforms.KEYS} if isinstance(values, (list, tuple)) else set()
    return [p for p in platforms.KEYS if p in got] or [platforms.MOUSER]


def _other_platforms(est) -> list:
    """Без platforms для наявної оцінки: Mouser ↔ DigiKey (platforms.DEFAULT_ON), JLCPCB — лише якщо попросили."""
    from suppliers.services import platforms
    return [p for p in platforms.DEFAULT_ON if p != platforms.clean(est.platform)] or [platforms.MOUSER]


def _estimate(ctx, value):
    from agent.tools import ToolError
    from suppliers.models import BomEstimate
    try:
        pk = int(str(value).lstrip('#'))
    except (TypeError, ValueError):
        raise ToolError('estimate — #id оцінки BOM')
    est = BomEstimate.objects.select_related('purchase_order', 'project', 'product').filter(pk=pk).first()
    if est is None:
        raise ToolError(f'оцінки BOM #{pk} немає')
    return est


def find_bom_estimates(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from django.db.models import Count, Q
    from suppliers.models import BomEstimate
    from suppliers.services import bom
    qs = BomEstimate.objects.select_related('purchase_order').annotate(n=Count('lines')).order_by('-created_at')
    q = ' '.join(str(args.get('query') or '').split())
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(source_name__icontains=q) | Q(lines__mpn__icontains=q)
                       | Q(lines__mouser_pn__icontains=q)).distinct()
    rows = list(qs[:clamp(args.get('limit'), 20, 1, 50)])
    if not rows:
        return 'Оцінок BOM немає.'
    out = []
    for e in rows:
        s = e.summary or {}
        totals = ', '.join(f"{v['boards']} шт {v['total']} {s.get('currency') or e.currency}"
                           for v in s.get('variants') or [])
        out.append(f"#{e.pk} {e.name} · {_pname(e)} · {e.get_source_display()} · позицій {e.n} · "
                   f"{e.get_status_display()}"
                   + (f" · той самий BOM: {', '.join(f'#{s.pk} {_pname(s)}' for s in bom.siblings(e))}"
                      if e.batch else '')
                   + (f" · {totals}" if totals else '') + (f" · 🛒 кошик ×{e.cart_boards}" if e.cart_key else '')
                   + (f" · закупівля {e.purchase_order}" if e.purchase_order_id else '')
                   + f" · {e.created_at:%d.%m.%Y}")
    return '\n'.join(out)


def get_bom_estimate(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from suppliers.services import bom
    est = _estimate(ctx, args.get('estimate'))
    head = (f"#{est.pk} {est.name} · {_pname(est)} · {est.get_source_display()} {est.source_name} · "
            f"{est.get_status_display()}"
            + (f" · ціни {_pname(est)} від {est.priced_at:%d.%m.%Y %H:%M}" if est.priced_at else ' · ціни ще не шукали')
            + (f" · той самий BOM: {', '.join(f'#{s.pk} {_pname(s)}' for s in bom.siblings(est))}" if est.batch else '')
            + f" · запас {est.spare_pct} % · склад Minerva {'так' if est.use_stock else 'ні'}"
            + (f" · проєкт {est.project}" if est.project_id else '') + (f" · виріб {est.product.sku}" if est.product_id else ''))
    if est.error:
        head += f'\n⚠️ {est.error}'
    return _cut(head + '\n' + _plan_text(est, bom.plan(est, save=False)))


def compare_bom_estimates(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from django.urls import reverse

    from agent.tools import ToolError
    from suppliers.services import bom_compare
    a, b = _estimate(ctx, args.get('a')), _estimate(ctx, args.get('b'))
    boards = []
    for x in args.get('boards') or []:
        try:
            boards.append(int(x))
        except (TypeError, ValueError):
            continue
    try:
        res = bom_compare.compare(a, b, boards or None)
    except bom_compare.CompareError as e:
        raise ToolError(str(e))
    url = reverse('admin:suppliers_bomestimate_compare') + f'?a={a.pk}&b={b.pk}&keep=1'
    if boards:
        url += '&boards=' + ','.join(str(n) for n in res['boards'])
    return _cut(bom_compare.text(res) + f'\nСторінка порівняння: {url}')


def mouser_orders(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    require(ctx.task.owner, PO_VIEW)
    from suppliers.services import mouser_orders as mo
    from suppliers.services.mouser import MouserError
    try:
        rows = mo.history(days=clamp(args.get('days'), 60, 1, 730))
    except MouserError as e:
        raise _err(e)
    if not rows:
        return 'Замовлень Mouser за цей період немає.'
    out = []
    for r in rows[:100]:
        po = r['po'] or r['draft']
        out.append(f"{r['date']} · Web {r['web'] or '—'} · Sales {r['sales'] or '—'} · PO Number {r['po_number'] or '—'}"
                   f" · {r['status'] or '—'}" + (f" · {r['buyer']}" if r['buyer'] else '')
                   + (f" · закупівля {po} ({po.get_status_display()})" if r['po'] else
                      (f" · чернетка {po} (прив'яжеться при імпорті)" if po else ' · ще не в закупівлях')))
    return _cut('\n'.join(out))


def get_mouser_order(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    require(ctx.task.owner, PO_VIEW)
    from agent.tools import ToolError
    from suppliers.services import mouser_orders as mo
    from suppliers.services.mouser import MouserError
    ref = str(args.get('order') or '').strip()
    if not ref:
        raise ToolError('order — Web № або Sales Order №')
    try:
        rows = mo.history(days=730)
        item = next((r for r in rows if ref in (r['web'], r['sales'])), None) or (
            {'web': ref, 'sales': ''} if ref.isdigit() else {'web': '', 'sales': ref})
        d = mo.detail(web=item.get('web', ''), sales=item.get('sales', ''))
    except MouserError as e:
        raise _err(e)
    po = mo._find_po({**item, **{k: d.get(k) for k in ('web', 'sales') if d.get(k)}})
    out = [f"Mouser Web {d['web'] or item.get('web') or '—'} · Sales {d['sales'] or '—'} · {d['date']} · {d['status']} · "
           f"разом {d['total'] or '—'} {d['currency']}" + (f" · доставка {d['shipping']}" if d['shipping'] else '')
           + (f" · PO Number {d['po_number']}" if d['po_number'] else ''),
           f"Закупівля Minerva: {po} ({po.get_status_display()})" if po else 'Закупівлі Minerva ще немає '
           '(propose_mouser_import).']
    for t in d.get('tracking') or []:
        out.append(f"📦 {t['number']}" + (f" {t['link']}" if t.get('link') else ''))
    for ln in d.get('lines') or []:
        out.append(f"• {ln['mouser_pn']} · MPN {ln['mpn']} · {ln['manufacturer']} · {ln['qty']} шт × {ln['unit']} = "
                   f"{ln['total']}" + (f" · Customer PN {ln['customer_pn']}" if ln['customer_pn'] else '')
                   + f" · {one_line(ln['description'], 80)}")
    return _cut('\n'.join(out))


# ── Пропозиції ────────────────────────────────────────────────────────────────

def propose_bom_estimate(ctx, args) -> str:
    owner = ctx.task.owner
    require(owner, ADD)
    from agent.tools import ToolError
    sku = str(args.get('product_sku') or '').strip()
    if args.get('estimate') not in (None, ''):
        require(owner, CHANGE)
        from suppliers.services import bom, platforms
        base = _estimate(ctx, args['estimate'])
        have = {platforms.clean(base.platform)} | {platforms.clean(s.platform) for s in bom.siblings(base)}
        wanted = _platforms(args.get('platforms')) if args.get('platforms') else _other_platforms(base)
        todo = [x for x in wanted if x not in have]
        if not todo:
            raise ToolError(f'оцінка BOM #{base.pk} уже є на: {", ".join(platforms.name(x) for x in sorted(have))}')
        where = ', '.join(platforms.name(x) for x in todo)
        p = propose(ctx, AgentProposal.MOUSER, field='🧮 Той самий BOM на іншій платформі',
                    new=f'#{base.pk} «{base.name}» ({_pname(base)}) → {where}', evidence=args.get('evidence'),
                    source='agent', data={'action': 'copy', 'estimate': base.pk, 'platforms': todo})
        return (f'Записано на перевірку (#{p.pk}): оцінка BOM #{base.pk} ще на {where} — людина підтвердить ✓, '
                f'потім compare_bom_estimates')
    data = {'action': 'estimate', 'name': str(args.get('name') or '').strip()[:200], 'boards': _boards(args),
            'project': str(args.get('project') or '').strip()[:40], 'platforms': _platforms(args.get('platforms'))}
    if sku:
        from inventory.services.stock import resolve_sku
        product = resolve_sku(sku)
        if product is None or not product.components.exists():
            raise ToolError(f'у товару «{sku}» немає BOM')
        data['product'] = product.pk
        count = product.components.count()
        what = f'BOM товару {product.sku}'
    else:
        lines = _lines_from(args, 500)
        data['lines'] = [{**ln, 'qty_per': str(ln['qty_per'])} for ln in lines]
        count = len(lines)
        what = data['name'] or 'BOM'
    from suppliers.services import platforms
    where = ', '.join(platforms.name(x) for x in data['platforms'])
    p = propose(ctx, AgentProposal.MOUSER, field='🧮 Нова оцінка BOM', new=f'{what} · позицій {count} · тиражі '
                f'{data["boards"]} · {where}', evidence=args.get('evidence'), source='agent', data=data)
    return f'Записано на перевірку (#{p.pk}): оцінка BOM «{what}», {count} позицій — людина підтвердить ✓'


def propose_bom_choice(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    from agent.tools import ToolError
    est = _estimate(ctx, args.get('estimate'))
    line = est.lines.filter(position=clamp(args.get('position'), 0, 0, 100000)).first()
    if line is None:
        raise ToolError(f'у оцінці #{est.pk} немає позиції {args.get("position")}')
    mpn = str(args.get('mouser_pn') or '').strip()[:80]
    if not mpn and 'skip' not in args:
        raise ToolError('потрібен mouser_pn або skip')
    data = {'action': 'choice', 'estimate': est.pk, 'line': line.pk, 'mouser_pn': mpn}
    if not mpn:
        data['skip'] = bool(args.get('skip'))
    new = f'деталь Mouser {mpn}' if mpn else ('не купувати' if data.get('skip') else 'купувати')
    propose(ctx, AgentProposal.MOUSER, field=f'🧮 #{est.pk} позиція {line.position} ({line.mpn or line.description[:40]})',
            old=line.mouser_pn or ('не купувати' if line.skip else '—'), new=new, evidence=args.get('evidence'),
            source=f'оцінка BOM #{est.pk}', data=data)
    return f'Записано на перевірку: позиція {line.position} → {new}'


def propose_mouser_cart(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    from agent.tools import ToolError
    from suppliers.services import bom, mouser_cart
    est = _estimate(ctx, args.get('estimate'))
    boards = clamp(args.get('boards'), 0, 0, 10_000_000)
    try:
        items = mouser_cart.items(est, boards)
    except bom.BomError as e:
        raise ToolError(str(e))
    if not items:
        raise ToolError('для цього тиражу нічого купувати на Mouser')
    total = sum((it['total'] for it in items if it['total'] is not None), Decimal('0'))
    data = {'action': 'cart', 'estimate': est.pk, 'boards': boards, 'draft_po': args.get('draft_po', True) is not False}
    propose(ctx, AgentProposal.MOUSER, field=f'🛒 Кошик Mouser · #{est.pk} {est.name}',
            old=f'кошик ×{est.cart_boards}' if est.cart_key else '—',
            new=f'тираж {boards}: {len(items)} позицій ≈ {total:.2f} {est.currency}'
                + (' + чернетка закупівлі' if data['draft_po'] else ''),
            evidence=args.get('evidence'), source=f'оцінка BOM #{est.pk}', data=data)
    return f'Записано на перевірку: кошик Mouser на {boards} шт ({len(items)} позицій ≈ {total:.2f} {est.currency})'


def propose_mouser_import(ctx, args) -> str:
    require(ctx.task.owner, PO_ADD)
    require(ctx.task.owner, PO_VIEW)
    from agent.tools import ToolError
    orders = [str(x).strip()[:30] for x in (args.get('orders') or []) if str(x).strip()][:50]
    if not orders and not args.get('all'):
        raise ToolError('потрібні orders або all=true')
    days = clamp(args.get('days'), 60, 1, 730)
    data = {'action': 'import', 'orders': orders, 'days': days}
    propose(ctx, AgentProposal.MOUSER, field='📜 Замовлення Mouser → закупівлі',
            new=(', '.join(orders) if orders else f'усі за {days} днів'), evidence=args.get('evidence'),
            source='Mouser Order API', data=data)
    return 'Записано на перевірку: ' + (f'{len(orders)} замовлень Mouser' if orders else f'усі замовлення за {days} днів') \
        + ' → закупівлі — людина підтвердить ✓'


def apply(p, user) -> str:
    from suppliers.models import BomEstimate, BomLine
    from suppliers.services import bom, mouser_cart, mouser_orders as mo
    from suppliers.services.mouser import MouserError
    from django.urls import reverse
    d = p.data or {}
    action = d.get('action')
    try:
        if action == 'estimate':
            if not user.has_perm(ADD):
                return 'немає права створювати оцінки BOM'
            from suppliers.admin_mouser import _project
            from inventory.models import Product
            project = _project(d.get('project'))
            if d.get('product'):
                product = Product.objects.filter(pk=d['product']).first()
                if product is None:
                    return 'товару вже немає'
                lines = bom.from_product(product)
                ests = bom.create_many(user, d.get('name') or f'BOM {product.sku}', lines, _platforms(d.get('platforms')),
                                       source=BomEstimate.SRC_PRODUCT, source_name=product.sku, product=product,
                                       project=project, boards=d.get('boards'))
            else:
                lines = [{**ln, 'qty_per': Decimal(str(ln.get('qty_per') or 1))} for ln in d.get('lines') or []]
                ests = bom.create_many(user, d.get('name') or 'BOM від агента', lines, _platforms(d.get('platforms')),
                                       source=BomEstimate.SRC_AGENT, source_name=f'завдання агенту #{p.task_id}',
                                       project=project, boards=d.get('boards'))
            from suppliers.services import platforms
            for est in ests:
                if platforms.ready(est.platform):
                    bom.start(est, user)
            p.result_url = reverse('admin:suppliers_bomestimate_work', args=[ests[0].pk])
        elif action == 'copy':
            if not (user.has_perm(ADD) and user.has_perm(CHANGE)):
                return 'немає права створювати й змінювати оцінки BOM'
            from suppliers.services import platforms
            est = BomEstimate.objects.filter(pk=d.get('estimate')).first()
            if est is None:
                return 'оцінки BOM вже немає'
            made = []
            for plat in d.get('platforms') or []:
                if plat not in platforms.KEYS or plat == platforms.clean(est.platform):
                    continue
                new, created = bom.copy_to(est, plat, user)
                made.append(new)
                if created and platforms.ready(plat):
                    bom.start(new, user)
            if not made:
                return 'немає на яку платформу'
            p.result_url = reverse('admin:suppliers_bomestimate_work', args=[made[0].pk])
        elif action == 'choice':
            if not user.has_perm(CHANGE):
                return 'немає права змінювати оцінки BOM'
            line = BomLine.objects.select_related('estimate').filter(pk=d.get('line'), estimate_id=d.get('estimate')).first()
            if line is None:
                return 'позиції вже немає'
            if d.get('mouser_pn'):
                bom.choose(line, d['mouser_pn'], user)
            else:
                line.skip = bool(d.get('skip'))
                line.save(update_fields=['skip'])
                bom.plan(line.estimate)
            p.result_url = reverse('admin:suppliers_bomestimate_work', args=[line.estimate_id]) + f'#l{line.pk}'
        elif action == 'cart':
            if not user.has_perm(CHANGE):
                return 'немає права змінювати оцінки BOM'
            est = BomEstimate.objects.filter(pk=d.get('estimate')).first()
            if est is None:
                return 'оцінки BOM вже немає'
            draft = bool(d.get('draft_po')) and user.has_perm(PO_ADD)
            snap = mouser_cart.create(est, int(d.get('boards') or 0), user, draft=draft)
            p.new_value = (f"{p.new_value} · Mouser: {len(snap.get('items') or [])} позицій, "
                           f"{snap.get('merchandise') or '—'} {snap.get('currency') or ''}")[:2000]
            p.result_url = reverse('admin:suppliers_bomestimate_work', args=[est.pk]) + '#cart'
        elif action == 'import':
            if not (user.has_perm(PO_ADD) and user.has_perm(PO_VIEW)):
                return 'немає права створювати закупівлі'
            out = mo.sync(days=d.get('days'), user=user, only=d.get('orders') or None)
            p.new_value = (f'{p.new_value} · {out["text"]}')[:2000]
            p.result_url = reverse('admin:suppliers_bomestimate_orders') + f"?days={d.get('days') or 60}"
            if out['errors'] and not out['created'] and not out['updated']:
                return '; '.join(out['messages'][:3]) or 'не вдалося'
        else:
            return 'невідома дія'
    except (MouserError, bom.BomError) as e:
        return str(e)[:300]
    p.save(update_fields=['result_url', 'new_value'])
    return ''


def describe(p) -> tuple:
    what = {'estimate': '🧮 Нова оцінка BOM', 'choice': '🧮 Деталь позиції BOM', 'cart': '🛒 Кошик Mouser',
            'import': '📜 Mouser → закупівлі', 'copy': '🧮 Той самий BOM на іншій платформі'}.get((p.data or {}).get('action'), '🧮 Mouser')
    return what, p.old_value, p.new_value


HANDLERS = {'mouser_search': mouser_search, 'mouser_alternatives': mouser_alternatives, 'estimate_bom': estimate_bom, 'find_bom_estimates': find_bom_estimates,
            'get_bom_estimate': get_bom_estimate, 'compare_bom_estimates': compare_bom_estimates,
            'mouser_orders': mouser_orders, 'get_mouser_order': get_mouser_order,
            'propose_bom_estimate': propose_bom_estimate, 'propose_bom_choice': propose_bom_choice,
            'propose_mouser_cart': propose_mouser_cart, 'propose_mouser_import': propose_mouser_import}
