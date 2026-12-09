"""🧭 JLCPCB для агента (MCP `/api/v1/mcp/`, REST `/api/v1/agent/tools/<назва>/`, agent/toolsets.py).

Читання (запити до jlcpcb.com / JLCPCB Open API і Mouser — лише читання):
  jlc_search_parts   — деталі JLCPCB: C-номери (Open API) або слова / MPN (пошук сайту jlcpcb.com): склад, Basic /
                       Extended, мінімум, ціни за ступенями (USD), ціна для потрібної кількості, заміна від JLCPCB,
                       «JLCPCB докупить» (Global Sourcing / передзамовлення);
  jlc_check_bom      — BOM (позиції або збережена чернетка) без збереження: що є на складі JLCPCB, чого мало, чого
                       немає; орієнтовна ціна деталей і монтажу; ⚖️ порівняння з Mouser — де та сама кількість
                       дешевша, «усе з JLCPCB» / «усе з Mouser» / «найвигідніше» (jlcpcb/services/compare.py,
                       у транзакції, що відкочується);
  find_jlc_drafts / get_jlc_draft — чернетки «🧭 Замовлення JLCPCB по кроках»: плата, монтаж, позиції, джерела,
                       збережене порівняння з Mouser, ціна JLCPCB, замовлення.
Пропозиції (людина ✓ у «🧩 Завдання агенту»):
  propose_jlc_draft     — нова чернетка: BOM позиціями або файлом (ref з list_files / upload_file), Gerber і
                          координати файлами; підбір деталей JLCPCB і порівняння з Mouser почнуться самі;
  propose_jlc_part      — для позиції чернетки інша деталь JLCPCB (C-номер, запам'ятовується для цього MPN);
  propose_jlc_sources   — «Звідки» позицій: склад JLCPCB / Global Sourcing / свої (напр. з Mouser) / не ставити;
  propose_jlc_compare   — підібрати деталі JLCPCB заново й порівняти з Mouser у чернетці (+ застосувати найвигідніше);
  propose_jlc_to_mouser — «📦 свої» позиції → оцінка BOM Mouser (далі кошик — propose_mouser_cart).
Права: перегляд — jlcpcb.view_jlcdraft; нова чернетка — jlcpcb.add_jlcdraft; зміни — jlcpcb.change_jlcdraft;
оцінка Mouser — ще й suppliers.add_bomestimate.
Замовлення в JLCPCB агент не створює й не оплачує (JPay, сайт jlcpcb.com) — лише людина в Minerva або на сайті.
"""
from decimal import Decimal, InvalidOperation

from django.db import transaction

from agent.models import AgentProposal
from agent.toolsets import clamp, one_line, propose, require

VIEW = 'jlcpcb.view_jlcdraft'
ADD = 'jlcpcb.add_jlcdraft'
CHANGE = 'jlcpcb.change_jlcdraft'
EST_ADD = 'suppliers.add_bomestimate'
CHECK_MAX = 60          # позицій у jlc_check_bom (~1 с на позицію в JLCPCB + Mouser пачками по 10)
LINES_MAX = 500
KEYWORDS_AGENT = 5      # пошуків Mouser за параметрами в jlc_check_bom (ліміт Mouser 30 на хвилину)
OUT_MAX = 9000
SEARCH_MAX = 30

_LINE = {'type': 'object', 'properties': {
    'mpn': {'type': 'string', 'description': 'Артикул виробника (MPN)'}, 'manufacturer': {'type': 'string'},
    'value': {'type': 'string', 'description': 'Номінал / Comment: «10k», «100nF»'},
    'footprint': {'type': 'string', 'description': 'Корпус: «0402», «SOT-23»'},
    'qty': {'type': 'number', 'description': 'Кількість на 1 плату (за замовчуванням — за позначеннями)'},
    'refs': {'type': 'string', 'description': 'Позначення: R1, R2…'}, 'description': {'type': 'string'},
    'lcsc': {'type': 'string', 'description': 'C-номер JLCPCB / LCSC, якщо відомий'},
    'dnp': {'type': 'boolean', 'description': 'Не ставиться'}}}
_EVIDENCE = {'type': 'string', 'description': 'Чому: звідки BOM, що просила людина, цифри'}
_DRAFT = {'type': 'integer', 'description': '#id чернетки (find_jlc_drafts)'}
_REF = {'type': 'string', 'description': 'Файл: ref з list_files / upload_file («upload:7», «msg:345:0»…)'}

SEARCH = {'name': 'jlc_search_parts',
          'description': 'Деталі JLCPCB (наживо): codes — C-номери (до 20), або query — MPN чи слова («10k 0402 1%»). '
                         'Для кожної: C-номер, MPN, виробник, корпус, Basic / Extended (Extended — плата за '
                         'завантаження котушки при монтажі), склад JLCPCB, мінімум, ціни за ступенями (USD), ціна й '
                         'скільки купити для qty, заміна, яку радить JLCPCB, чи продається. where: stock — лише зі '
                         'складу JLCPCB, buy — яких немає, але JLCPCB докупить (Global Sourcing / передзамовлення), '
                         'all — як шукає сайт.',
          'input_schema': {'type': 'object', 'properties': {
              'query': {'type': 'string'}, 'codes': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 20},
              'where': {'type': 'string', 'enum': ['all', 'stock', 'buy']},
              'qty': {'type': 'integer', 'minimum': 1, 'description': 'Скільки штук потрібно (ціна й наявність)'},
              'limit': {'type': 'integer', 'minimum': 1, 'maximum': SEARCH_MAX}}}}
CHECK = {'name': 'jlc_check_bom',
         'description': f'Перевірити BOM у JLCPCB без збереження (до {CHECK_MAX} позицій; ~1 с на позицію): для '
                        'кожної — деталь JLCPCB (C-номер з BOM → MPN → номінал і корпус), Basic / Extended, склад, '
                        'скільки купити з запасом на втрати, ціна; чого немає чи мало; орієнтовна ціна монтажу '
                        '(налаштування, напр. setup, трафарет, Extended, паяні точки). mouser=true (за замовчуванням) '
                        '— ⚖️ та сама кількість на Mouser: що де дешевше у валюті Minerva (з платою JLCPCB за котушку '
                        'Extended і своїх деталей), «усе з JLCPCB», «усе з Mouser», «найвигідніше». lines — позиції або '
                        'draft — збережена чернетка (перевіряється наживо, теж без збереження). Зберегти — '
                        'propose_jlc_draft / propose_jlc_compare.',
         'input_schema': {'type': 'object', 'properties': {
             'lines': {'type': 'array', 'items': _LINE, 'maxItems': CHECK_MAX}, 'draft': _DRAFT,
             'boards': {'type': 'integer', 'minimum': 1, 'maximum': 100000,
                        'description': 'Скільки плат змонтувати (за замовчуванням 5)'},
             'mouser': {'type': 'boolean'}}}}
FIND = {'name': 'find_jlc_drafts',
        'description': 'Чернетки «🧭 Замовлення JLCPCB по кроках»: #id, назва, крок, плата, монтаж, позицій BOM, '
                       'стан підбору, замовлення JLCPCB. query — назва, файл Gerber / BOM або MPN у позиціях.',
        'input_schema': {'type': 'object', 'properties': {
            'query': {'type': 'string'}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}}}}
GET = {'name': 'get_jlc_draft',
       'description': 'Чернетка JLCPCB повністю (без нових пошуків): плата (параметри), монтаж (тираж, сторона, '
                      'BOM, звірка з координатами), позиції — деталь JLCPCB, склад, купити, ціна, «Звідки», Mouser; '
                      'орієнтовна ціна деталей і монтажу; збережене порівняння з Mouser; що купити де (склад JLCPCB / '
                      'Global Sourcing / свої); ціна JLCPCB і доставка, якщо порахована; замовлення.',
       'input_schema': {'type': 'object', 'properties': {'draft': _DRAFT}, 'required': ['draft']}}
P_DRAFT = {'name': 'propose_jlc_draft',
           'description': 'Запропонувати нову чернетку JLCPCB (людина ✓): BOM — lines або bom_file, координати — '
                          'cpl_file, плата — gerber_file (файли — ref з list_files / upload_file; Gerber Minerva '
                          'передасть у JLCPCB). Після ✓ Minerva сама підбере деталі JLCPCB і (mouser, за '
                          'замовчуванням так) порівняє з Mouser. Замовляє людина.',
           'input_schema': {'type': 'object', 'properties': {
               'name': {'type': 'string'}, 'lines': {'type': 'array', 'items': _LINE, 'maxItems': LINES_MAX},
               'bom_file': _REF, 'cpl_file': _REF, 'gerber_file': _REF,
               'boards': {'type': 'integer', 'minimum': 2, 'maximum': 100000, 'description': 'Скільки плат змонтувати'},
               'side': {'type': 'string', 'enum': ['top', 'bottom', 'both']},
               'project': {'type': 'string', 'description': 'Код проєкту P-… або #id'},
               'product_sku': {'type': 'string', 'description': 'Виріб Minerva, для якого плата'},
               'mouser': {'type': 'boolean'}, 'evidence': _EVIDENCE}, 'required': ['evidence']}}
P_PART = {'name': 'propose_jlc_part',
          'description': 'Запропонувати для позиції чернетки іншу деталь JLCPCB (людина ✓): code — C-номер (з '
                         'jlc_search_parts); remember (за замовчуванням так) — той самий MPN / номінал + корпус далі '
                         'теж цією деталлю.',
          'input_schema': {'type': 'object', 'properties': {
              'draft': _DRAFT, 'position': {'type': 'integer', 'description': '№ позиції'},
              'code': {'type': 'string'}, 'remember': {'type': 'boolean'}, 'evidence': _EVIDENCE},
              'required': ['draft', 'position', 'code', 'evidence']}}
P_SOURCES = {'name': 'propose_jlc_sources',
             'description': 'Запропонувати «Звідки» для позицій чернетки (людина ✓): jlc — склад JLCPCB, global — '
                            'Global Sourcing (замовити на сайті JLCPCB), own — свої / надішлемо в JLCPCB (напр. з '
                            'Mouser), none — не ставити. Найвигідніше за порівнянням — propose_jlc_compare '
                            'apply_mix=true.',
             'input_schema': {'type': 'object', 'properties': {
                 'draft': _DRAFT, 'changes': {'type': 'array', 'maxItems': LINES_MAX, 'items': {
                     'type': 'object', 'properties': {
                         'position': {'type': 'integer'},
                         'source': {'type': 'string', 'enum': ['jlc', 'global', 'own', 'none']}},
                     'required': ['position', 'source']}},
                 'evidence': _EVIDENCE}, 'required': ['draft', 'changes', 'evidence']}}
P_COMPARE = {'name': 'propose_jlc_compare',
             'description': 'Запропонувати оновити чернетку (людина ✓; далі — у фоні): match — підібрати деталі '
                            'JLCPCB заново, mouser (за замовчуванням так) — ⚖️ порівняти з Mouser і зберегти, '
                            'apply_mix — потім поставити «Звідки» як найвигідніше (дешевше на Mouser → свої, дешевше '
                            'в JLCPCB → склад JLCPCB; лише та сама деталь, що є на складі).',
             'input_schema': {'type': 'object', 'properties': {
                 'draft': _DRAFT, 'match': {'type': 'boolean'}, 'mouser': {'type': 'boolean'},
                 'apply_mix': {'type': 'boolean'}, 'evidence': _EVIDENCE}, 'required': ['draft', 'evidence']}}
P_MOUSER = {'name': 'propose_jlc_to_mouser',
            'description': 'Запропонувати оцінку BOM Mouser з позицій «📦 свої» чернетки (людина ✓): Minerva знайде '
                           'ціни Mouser у фоні; далі кошик Mouser і чернетка закупівлі — propose_mouser_cart '
                           '(find_bom_estimates «JLCPCB»).',
            'input_schema': {'type': 'object', 'properties': {'draft': _DRAFT, 'evidence': _EVIDENCE},
                             'required': ['draft', 'evidence']}}

TOOLS = [SEARCH, CHECK, FIND, GET, P_DRAFT, P_PART, P_SOURCES, P_COMPARE, P_MOUSER]
KINDS = {AgentProposal.JLC: '🧭 JLCPCB'}
APPLY_PERMS = (ADD, CHANGE)


def tools_for(user) -> list:
    if user is None or not user.has_perm(VIEW):
        return []
    out = [SEARCH, CHECK, FIND, GET]
    if user.has_perm(ADD):
        out.append(P_DRAFT)
    if user.has_perm(CHANGE):
        out += [P_PART, P_SOURCES, P_COMPARE]
        if user.has_perm(EST_ADD):
            out.append(P_MOUSER)
    return out


def _err(text):
    from agent.tools import ToolError
    return ToolError(str(text))


def _cut(text) -> str:
    return text if len(text) <= OUT_MAX else text[:OUT_MAX].rstrip() + '\n… (скорочено)'


def _usd(v) -> str:
    return '—' if v is None else f'${v}'


class _Rollback(Exception):
    pass


# ── Читання ───────────────────────────────────────────────────────────────────

def _part_text(p, qty) -> str:
    from jlcpcb.services import parts
    breaks = ', '.join(f'{q}+ ${pr}' for q, pr in (p.get('breaks') or [])[:6]) or 'немає'
    bits = [f"{p.get('code')} · MPN {p.get('mpn') or '—'} · {p.get('manufacturer') or '—'}"
            + (f" · {p['package']}" if p.get('package') else '')
            + (f" · {parts.LIBRARIES[p['library']]}" if p.get('library') in parts.LIBRARIES else ''),
            one_line(p.get('description'), 140),
            f"склад JLCPCB {p.get('stock') or 0} · мінімум {p.get('min') or 1} · ціни: {breaks}"]
    if qty:
        q = parts.buy_qty(qty, p)
        unit = parts.price_at(p.get('breaks'), q)
        bits.append(f"на {qty} шт: купити {q} × {_usd(unit)}"
                    + (f" = ${(unit * q).quantize(Decimal('0.01'))}" if unit is not None else '')
                    + ('' if (p.get('stock') or 0) >= qty else ' · ⚠️ на складі менше'))
    if p.get('presale') and not p.get('stock'):
        bits.append(f"🌍 немає на складі — JLCPCB докупить (до {p['presale']} шт)")
    if p.get('alternative'):
        bits.append(f"JLCPCB радить заміну: {p['alternative']}")
    if p.get('buyable') is False:
        bits.append('⛔ не продається' + (f": {p['no_buy']}" if p.get('no_buy') else ''))
    if p.get('url'):
        bits.append(p['url'])
    return '\n   '.join(bits)


def jlc_search_parts(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from jlcpcb.services import parts_api
    codes = [str(c).strip().upper() for c in (args.get('codes') or []) if str(c).strip()][:20]
    query = ' '.join(str(args.get('query') or '').split())[:120]
    where = {'stock': 'stock', 'buy': 'buy'}.get(args.get('where') or '', '')
    qty = clamp(args.get('qty'), 0, 0, 10_000_000)
    limit = clamp(args.get('limit'), 10, 1, SEARCH_MAX)
    if not codes and len(query) < 2:
        raise _err('потрібні codes (C-номери) або query (щонайменше 2 символи)')
    try:
        client = parts_api.Client()
        found = client.details(codes) if codes else client.search(query, size=max(limit, 20), presale=where)
    except parts_api.PartsAPIError as e:
        raise _err(e)
    if codes:
        missing = [c for c in codes if c not in {p.get('code') for p in found}]
    else:
        missing = []
    if not found:
        return 'JLCPCB нічого не знайшов.' + (f" Немає: {', '.join(missing)}" if missing else '')
    out = [f'Знайдено {len(found)}' + (' (лише ті, що JLCPCB докупить)' if where == 'buy' else '')
           + ':'] + [f'• {_part_text(p, qty)}' for p in found[:limit]]
    if missing:
        out.append(f"Немає в JLCPCB: {', '.join(missing)}")
    return _cut('\n'.join(out))


def _clean_lines(args, cap):
    raw = args.get('lines') or []
    if not isinstance(raw, list) or not raw:
        raise _err('lines — список позицій BOM')
    if len(raw) > cap:
        raise _err(f'забагато позицій ({len(raw)}) — до {cap}')
    from jlcpcb.services.assembly_files import split_refs
    out = []
    for i, it in enumerate(raw, start=1):
        if not isinstance(it, dict):
            raise _err(f'lines[{i}] — об\'єкт')
        refs = str(it.get('refs') or '')[:2000]
        try:
            qty = Decimal(str(it['qty'])) if it.get('qty') not in (None, '') else Decimal(len(split_refs(refs)) or 1)
        except (InvalidOperation, ValueError):
            raise _err(f'lines[{i}].qty — число')
        mpn, value = str(it.get('mpn') or '').strip()[:120], str(it.get('value') or '').strip()[:200]
        lcsc = str(it.get('lcsc') or '').strip().upper()[:20]
        if not (mpn or value or lcsc):
            raise _err(f'lines[{i}]: потрібен mpn, value або lcsc')
        out.append({'mpn': mpn, 'manufacturer': str(it.get('manufacturer') or '').strip()[:120], 'value': value,
                    'footprint': str(it.get('footprint') or '').strip()[:120], 'refs': refs, 'lcsc': lcsc,
                    'description': str(it.get('description') or '').strip()[:300], 'qty_per': str(qty),
                    'skip': bool(it.get('dnp')) or qty == 0, 'note': 'DNP' if it.get('dnp') else ''})
    return out


def _bulk_lines(d, lines):
    from jlcpcb.models import JLCDraftLine
    JLCDraftLine.objects.bulk_create([JLCDraftLine(
        draft=d, position=i + 1, refs=ln['refs'], value=ln['value'], footprint=ln['footprint'],
        lcsc_hint=ln['lcsc'], mpn=ln['mpn'], manufacturer=ln['manufacturer'], description=ln['description'],
        qty_per=Decimal(str(ln['qty_per'])), skip=ln['skip'], note=ln['note']) for i, ln in enumerate(lines)])


def _draft(value):
    from jlcpcb.models import JLCDraft
    try:
        pk = int(str(value).lstrip('#'))
    except (TypeError, ValueError):
        raise _err('draft — #id чернетки JLCPCB')
    d = JLCDraft.objects.select_related('order', 'product', 'project').filter(pk=pk).first()
    if d is None:
        raise _err(f'чернетки JLCPCB #{pk} немає')
    return d


def _summary_text(s) -> str:
    st = s.get('states') or {}
    out = [f"Позицій ставиться {s['placed']} (не ставиться {s['skip']}): ✓ є {st.get('found', 0) + st.get('chosen', 0)}"
           f" · ⚠️ мало {st.get('low', 0)} · ✗ немає {st.get('missing', 0)} · ❔ перевірити {st.get('check', 0)}"
           + (f" · ⏳ не шукали {st['pending']}" if st.get('pending') else ''),
           f"Деталі зі складу JLCPCB ≈ ${s['jlc_parts']}" + (f" (без ціни {s['no_price']})" if s['no_price'] else '')
           + f" · монтаж ≈ ${s['assembly']} (setup ${s['fees']['setup']}, трафарет ${s['fees']['stencil']}, Extended "
           f"{s['extended']} × = ${s['fees']['extended']}, паяні точки ${s['fees']['joints']}"
           + (f", невідомо для {s['joints_unknown']} поз." if s['joints_unknown'] else '') + f") · разом ≈ ${s['total']}"]
    if s.get('global') or s.get('own'):
        out.append(f"🌍 Global Sourcing {s.get('global', 0)} · 📦 свої {s.get('own', 0)}")
    if s.get('in_my_parts'):
        out.append(f"Уже лежать у JLCPCB (My Parts): {s['in_my_parts']}")
    return '\n'.join(out)


def jlc_check_bom(ctx, args) -> str:
    owner = ctx.task.owner
    require(owner, VIEW)
    from jlcpcb.models import JLCDraft
    from jlcpcb.services import compare, parts, pcb_options
    with_mouser = args.get('mouser', True) is not False
    boards = clamp(args.get('boards'), 0, 0, 100000)
    text, notes = '', []
    try:
        with transaction.atomic():
            if args.get('draft') not in (None, ''):
                d = _draft(args.get('draft'))
                n = d.lines.count()
                if n > CHECK_MAX:
                    raise _err(f'у чернетці {n} позицій — тут до {CHECK_MAX}; решту дивіться на сторінці чернетки')
                if not n:
                    raise _err('у чернетці ще немає BOM')
                if boards:
                    d.assembly_qty = boards
                d.assembly = True
                d.save()
                title = f'Чернетка #{d.pk} {d} (не збережено)'
            else:
                lines = _clean_lines(args, CHECK_MAX)
                boards = boards or 5
                d = JLCDraft.objects.create(owner=owner, name='MCP: перевірка BOM', assembly=True, assembly_qty=boards,
                                            pcb_param={**pcb_options.defaults(), 'qty': pcb_options.qty_at_least(boards)})
                _bulk_lines(d, lines)
                title = 'Перевірка BOM (не збережено; зберегти — propose_jlc_draft)'
            m = parts.match(d)
            if m['errors']:
                notes.append('JLCPCB: ' + '; '.join(m['errors'][:2]))
            if with_mouser:
                try:
                    lk = compare.lookup(d, keyword_max=KEYWORDS_AGENT)
                    if lk['not_checked']:
                        notes.append(f"Mouser не перевірено для {lk['not_checked']} поз." + (
                            f" ({lk['error'][:150]})" if lk['error'] else ' (ліміт пошуків за параметрами)'))
                except compare.CompareError as e:
                    notes.append(str(e))
            my_parts = parts.my_parts_safe()
            d = JLCDraft.objects.get(pk=d.pk)
            s = parts.summary(d, my_parts)
            text = f'{title} · {parts.boards(d)} плат\n' + _summary_text(s)
            if with_mouser:
                text += '\n' + compare.text(compare.compare(d, my_parts))
            else:
                text += '\n' + _lines_text(s['rows'])
            raise _Rollback
    except _Rollback:
        pass
    if notes:
        text += '\n⚠️ ' + '\n⚠️ '.join(notes)
    return _cut(text)


def _lines_text(rows, limit=200) -> str:
    out = []
    for r in rows[:limit]:
        ln, p = r['ln'], r['p']
        head = f"{ln.position}. {r['icon']} {ln.mpn or ln.value or '—'}" + (f' · {ln.footprint}' if ln.footprint else '') \
            + f" · {one_line(ln.refs, 40)} · ×{r['qty_per']} на плату · треба {r['need']}"
        if ln.skip or ln.source == 'none':
            out.append(head + ' · не ставиться')
            continue
        if p:
            head += (f"\n   JLCPCB {ln.part_code} {r['lib']} · {p.get('mpn')} ({p.get('manufacturer')}) · склад "
                     f"{p.get('stock') or 0}" + (f" · My Parts {r['have']}" if r['have'] else '')
                     + f" · купити {r['buy']} × {_usd(r['unit'])} = {_usd(r['total'])}" + (' ⚠️ мало' if r['short'] else ''))
        else:
            head += '\n   JLCPCB: не знайдено'
        head += f" · звідки: {ln.get_source_display()}"
        e = r['ext']
        if e.get('found'):
            head += (f"\n   Mouser {e.get('mouser_pn')} ({e.get('mpn')}) · склад {e.get('stock')} · "
                     f"{e.get('buy_qty')} × {e.get('unit') or '—'} {e.get('currency') or ''}"
                     + ('' if e.get('verdict') == 'same' else ' · ≈ схожа'))
        if ln.note:
            head += f'\n   {one_line(ln.note, 160)}'
        out.append(head)
    return '\n'.join(out)


def find_jlc_drafts(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from django.db.models import Count, Q
    from jlcpcb.models import JLCDraft
    qs = JLCDraft.objects.select_related('order').annotate(n=Count('lines')).order_by('-updated_at')
    q = ' '.join(str(args.get('query') or '').split())
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(gerber_name__icontains=q) | Q(bom_name__icontains=q)
                       | Q(lines__mpn__icontains=q)).distinct()
    rows = list(qs[:clamp(args.get('limit'), 20, 1, 50)])
    if not rows:
        return 'Чернеток JLCPCB немає.'
    out = []
    for d in rows:
        states = dict(d.lines.values_list('match').annotate(c=Count('pk')))
        qty = (d.pcb_param or {}).get('qty')
        out.append(f"#{d.pk} {d} · {d.get_step_display()} · {d.get_status_display()}"
                   + (f" · плат {qty}" if qty else '')
                   + (f" · монтаж {d.assembly_qty} шт ({d.get_assembly_side_display()}), BOM {d.n} поз." if d.assembly
                      else ' · без монтажу')
                   + (f" · ✓ {states.get('found', 0) + states.get('chosen', 0)} ⚠️ {states.get('low', 0)} "
                      f"✗ {states.get('missing', 0)}" if d.n else '')
                   + (f" · замовлення {d.order.jlc_order_number or d.order.jlc_order_id}" if d.order_id else '')
                   + f" · {d.updated_at:%d.%m.%Y}")
    return '\n'.join(out)


def get_jlc_draft(ctx, args) -> str:
    require(ctx.task.owner, VIEW)
    from django.urls import reverse
    from jlcpcb.services import compare, parts, pcb_options, wizard
    d = _draft(args.get('draft'))
    p = {**pcb_options.defaults(), **(d.pcb_param or {})}
    out = [f"#{d.pk} {d} · {d.get_step_display()} · {d.get_status_display()}"
           + (f" · {d.owner}" if d.owner_id else '') + (f" · виріб {d.product.sku}" if d.product_id else '')
           + (f" · проєкт {d.project}" if d.project_id else ''),
           f"Сторінка: {reverse('admin:jlcpcb_jlcdraft_change', args=[d.pk])}",
           f"Gerber: {d.gerber_name or 'ще немає'}" + (' · ✓ у JLCPCB' if d.file_key else ''),
           f"Плата: {pcb_options.describe(p)}"]
    if d.error:
        out.append(f'⚠️ {d.error}')
    if d.assembly:
        chk = d.cpl_check or {}
        out.append(f"Монтаж: {d.assembly_qty} шт · {d.get_assembly_side_display()} · BOM {d.bom_name or '—'} · "
                   f"координати {d.cpl_name or '—'}" + (f" · проблем звірки {len(chk.get('problems') or [])}"
                                                       if chk.get('problems') else ''))
    else:
        out.append('Без монтажу (лише плата).')
    if d.assembly and d.lines.exists():
        my = parts.my_parts_safe()
        s = parts.summary(d, my)
        out.append(_summary_text(s))
        res = compare.compare(d, my)
        if res['checked']:
            t = res['totals']
            out.append(f"⚖️ Збережене порівняння з Mouser ({res['currency']}): усе з JLCPCB {t['jlc']['total']} · "
                       f"усе з Mouser {t['mouser']['total']} · найвигідніше {t['mix']['total']} (з Mouser "
                       f"{t['mix']['to_mouser']} поз.; змінити «Звідки» — {res['to_apply']} поз.)"
                       + (f" · не перевірено {res['unchecked']}" if res['unchecked'] else ''))
        else:
            out.append('⚖️ З Mouser ще не порівнювали (jlc_check_bom draft=… або propose_jlc_compare).')
        buy = parts.purchase(d)
        out.append(f"Купити: склад JLCPCB {len(buy['jlc'])} поз. (разом з монтажем) · Global Sourcing "
                   f"{len(buy['global'])} (на сайті JLCPCB) · свої {len(buy['own'])} (→ propose_jlc_to_mouser)")
        out.append(_lines_text(s['rows']))
    q = wizard.quote_view(d) if d.quote else {}
    if q.get('has'):
        out.append(f"Ціна JLCPCB (USD): плата {_usd(q.get('pcb'))} · доставка {_usd(q.get('ship_price'))} · разом "
                   f"≈ ${q.get('total')}" + (' · ⚠️ застаріла' if q.get('stale') else ''))
    if d.order_id:
        out.append(f"Замовлення JLCPCB: {d.order.jlc_order_number or d.order.jlc_order_id} · "
                   f"{d.order.get_local_status_display()}")
    return _cut('\n'.join(out))


# ── Пропозиції ────────────────────────────────────────────────────────────────

def _file_ref(ctx, value, what):
    ref = str(value or '').strip()
    if not ref:
        return ''
    from agent import files
    from agent.toolsets import mail_viewer
    try:
        name, _data, _ct = files.open_file(ctx.task.owner, ref, mail_viewer(ctx) is not None)
    except files.FileError as e:
        raise _err(f'{what}: {e}')
    return {'ref': ref[:300], 'name': name[:255]}


def propose_jlc_draft(ctx, args) -> str:
    owner = ctx.task.owner
    require(owner, ADD)
    files_ = {k: _file_ref(ctx, args.get(k), label) for k, label in
              (('gerber_file', 'Gerber'), ('bom_file', 'BOM'), ('cpl_file', 'координати'))}
    lines = _clean_lines(args, LINES_MAX) if args.get('lines') else []
    if not lines and not files_['bom_file'] and not files_['gerber_file']:
        raise _err('потрібні lines, bom_file або gerber_file')
    if lines and files_['bom_file']:
        raise _err('або lines, або bom_file')
    sku = str(args.get('product_sku') or '').strip()
    if sku:
        from inventory.services.stock import resolve_sku
        if resolve_sku(sku) is None:
            raise _err(f'товару «{sku}» немає')
    boards = clamp(args.get('boards'), 0, 0, 100000)
    data = {'action': 'draft', 'name': one_line(args.get('name'), 200), 'lines': lines,
            'files': {k: v for k, v in files_.items() if v}, 'boards': boards,
            'side': args.get('side') if args.get('side') in ('top', 'bottom', 'both') else 'top',
            'project': str(args.get('project') or '').strip()[:40], 'product': sku[:255],
            'mouser': args.get('mouser', True) is not False}
    what = data['name'] or (files_['gerber_file'] or files_['bom_file'] or {}).get('name') or 'BOM'
    bits = [f'BOM {len(lines)} поз.' if lines else '', f"BOM-файл {files_['bom_file']['name']}" if files_['bom_file'] else '',
            f"координати {files_['cpl_file']['name']}" if files_['cpl_file'] else '',
            f"Gerber {files_['gerber_file']['name']}" if files_['gerber_file'] else '',
            f'монтаж {boards} шт' if boards else '', '⚖️ + Mouser' if data['mouser'] else '']
    p = propose(ctx, AgentProposal.JLC, field='🧭 Нова чернетка JLCPCB', new=f"{what} · " + ' · '.join(b for b in bits if b),
                evidence=args.get('evidence'), source='agent', data=data)
    return f'Записано на перевірку (#{p.pk}): чернетка JLCPCB «{what}» — людина підтвердить ✓'


def _line(d, position):
    ln = d.lines.filter(position=clamp(position, 0, 0, 100000)).first()
    if ln is None:
        raise _err(f'у чернетці #{d.pk} немає позиції {position}')
    return ln


def _editable(d):
    from jlcpcb.models import JLCDraft
    if d.status != JLCDraft.DRAFT:
        raise _err(f'чернетку #{d.pk} уже замовлено — її не змінити')


def propose_jlc_part(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    from jlcpcb.services import parts
    d = _draft(args.get('draft'))
    _editable(d)
    ln = _line(d, args.get('position'))
    code = str(args.get('code') or '').strip().upper()
    if not parts.CODE_RE.match(code):
        raise _err('code — C-номер JLCPCB (напр. C25804)')
    data = {'action': 'part', 'draft': d.pk, 'line': ln.pk, 'code': code, 'remember': args.get('remember', True) is not False}
    propose(ctx, AgentProposal.JLC, field=f'🧭 #{d.pk} позиція {ln.position} ({one_line(ln.mpn or ln.value, 40)})',
            old=ln.part_code or '—', new=f'деталь JLCPCB {code}', evidence=args.get('evidence'),
            source=f'чернетка JLCPCB #{d.pk}', data=data)
    return f'Записано на перевірку: позиція {ln.position} → {code}'


def propose_jlc_sources(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    from jlcpcb.models import JLCDraftLine as L
    d = _draft(args.get('draft'))
    _editable(d)
    labels = dict(L.SOURCES)
    changes, old, new = [], [], []
    for it in (args.get('changes') or [])[:LINES_MAX]:
        if not isinstance(it, dict) or it.get('source') not in labels:
            raise _err('changes: [{position, source: jlc | global | own | none}]')
        ln = _line(d, it.get('position'))
        if ln.source == it['source']:
            continue
        changes.append({'line': ln.pk, 'source': it['source']})
        old.append(f'{ln.position}: {labels[ln.source]}')
        new.append(f"{ln.position}: {labels[it['source']]}")
    if not changes:
        raise _err('нічого змінювати — «Звідки» вже такі')
    propose(ctx, AgentProposal.JLC, field=f'🧭 #{d.pk} «Звідки» деталей ({len(changes)} поз.)', old='; '.join(old),
            new='; '.join(new), evidence=args.get('evidence'), source=f'чернетка JLCPCB #{d.pk}',
            data={'action': 'sources', 'draft': d.pk, 'changes': changes})
    return f'Записано на перевірку: «Звідки» для {len(changes)} поз.'


def propose_jlc_compare(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    d = _draft(args.get('draft'))
    _editable(d)
    if not d.assembly or not d.lines.exists():
        raise _err('у чернетці немає BOM монтажу')
    data = {'action': 'compare', 'draft': d.pk, 'match': bool(args.get('match')),
            'mouser': args.get('mouser', True) is not False, 'apply_mix': bool(args.get('apply_mix'))}
    if not (data['match'] or data['mouser']):
        raise _err('match або mouser')
    what = ' → '.join(x for x, on in (('підібрати деталі JLCPCB', data['match']), ('⚖️ порівняти з Mouser', data['mouser']),
                                       ('«Звідки» як найвигідніше', data['apply_mix'])) if on)
    propose(ctx, AgentProposal.JLC, field=f'🧭 #{d.pk} {d}', new=what, evidence=args.get('evidence'),
            source=f'чернетка JLCPCB #{d.pk}', data=data)
    return f'Записано на перевірку: {what}'


def propose_jlc_to_mouser(ctx, args) -> str:
    require(ctx.task.owner, CHANGE)
    require(ctx.task.owner, EST_ADD)
    from jlcpcb.models import JLCDraftLine as L
    d = _draft(args.get('draft'))
    n = d.lines.filter(source=L.SRC_OWN, skip=False).count()
    if not n:
        raise _err('у чернетці немає позицій «📦 свої» — спершу propose_jlc_sources або propose_jlc_compare apply_mix')
    propose(ctx, AgentProposal.JLC, field=f'🧮 Оцінка BOM Mouser з чернетки JLCPCB #{d.pk}', new=f'свої позиції: {n}',
            evidence=args.get('evidence'), source=f'чернетка JLCPCB #{d.pk}', data={'action': 'mouser', 'draft': d.pk})
    return f'Записано на перевірку: {n} поз. «свої» → оцінка BOM Mouser'


# ── ✓ людини ──────────────────────────────────────────────────────────────────

def _upload(user, ref):
    from django.core.files.base import ContentFile
    from agent import files
    name, data, _ct = files.open_file(user, ref, True)
    f = ContentFile(data, name=name)
    return f


def _apply_draft(p, user, d):
    from django.urls import reverse
    from jlcpcb.models import JLCDraft
    from jlcpcb.services import compare, wizard
    from agent import files
    product = project = None
    if d.get('product'):
        from inventory.services.stock import resolve_sku
        product = resolve_sku(d['product'])
    if d.get('project'):
        from suppliers.admin_mouser import _project
        project = _project(d['project'])
    draft = wizard.new(user, d.get('name') or '', product=product, project=project)
    notes = []
    refs = d.get('files') or {}
    boards = int(d.get('boards') or 0)
    try:
        if refs.get('gerber_file'):
            try:
                wizard.set_gerber(draft, _upload(user, refs['gerber_file']['ref']))
            except (wizard.WizardError, files.FileError) as e:
                notes.append(f'Gerber: {e}')
        draft.refresh_from_db()
        if d.get('lines') or refs.get('bom_file'):
            if boards and int((draft.pcb_param or {}).get('qty') or 0) < boards:
                draft.pcb_param = {**(draft.pcb_param or {}), 'qty': boards}
                draft.save(update_fields=['pcb_param', 'updated_at'])
            wizard.set_assembly_options(draft, True, qty=boards or None, side=d.get('side') or 'top')
            if refs.get('bom_file'):
                wizard.read_bom(draft, _upload(user, refs['bom_file']['ref']))
            else:
                _bulk_lines(draft, d['lines'])
            if refs.get('cpl_file'):
                try:
                    wizard.read_cpl(draft, _upload(user, refs['cpl_file']['ref']))
                except (wizard.WizardError, files.FileError) as e:
                    notes.append(f'координати: {e}')
            draft = JLCDraft.objects.get(pk=draft.pk)
            if draft.step in ('gerber', 'pcb', 'assembly'):
                draft.step = 'parts'
                draft.save(update_fields=['step', 'updated_at'])
            compare.start(draft, user, match=True, mouser=bool(d.get('mouser')))
    except (wizard.WizardError, files.FileError) as e:
        notes.append(str(e))
    p.result_url = reverse('admin:jlcpcb_jlcdraft_change', args=[draft.pk])
    p.new_value = (f"{p.new_value} · чернетка #{draft.pk}" + (f" · ⚠️ {'; '.join(notes)}" if notes else ''))[:2000]
    return ''


def apply(p, user) -> str:
    from django.urls import reverse
    from jlcpcb.models import JLCDraft, JLCDraftLine
    from jlcpcb.services import compare, parts
    d = p.data or {}
    action = d.get('action')
    if action == 'draft':
        if not user.has_perm(ADD):
            return 'немає права створювати чернетки JLCPCB'
        out = _apply_draft(p, user, d)
        p.save(update_fields=['result_url', 'new_value'])
        return out
    if not user.has_perm(CHANGE):
        return 'немає права змінювати чернетки JLCPCB'
    draft = JLCDraft.objects.filter(pk=d.get('draft')).first()
    if draft is None:
        return 'чернетки вже немає'
    if draft.status != JLCDraft.DRAFT:
        return 'чернетку вже замовлено — не змінити'
    url = reverse('admin:jlcpcb_jlcdraft_change', args=[draft.pk])
    try:
        if action == 'part':
            ln = JLCDraftLine.objects.filter(pk=d.get('line'), draft=draft).first()
            if ln is None:
                return 'позиції вже немає'
            parts.choose(ln, d.get('code') or '', user, remember=bool(d.get('remember', True)))
            p.result_url = url + f'#ln-{ln.pk}'
        elif action == 'sources':
            lines = {ln.pk: ln for ln in draft.lines.all()}
            done = 0
            for ch in d.get('changes') or []:
                ln = lines.get(ch.get('line'))
                if ln is not None:
                    parts.set_source(ln, ch.get('source'))
                    done += 1
            if not done:
                return 'позицій уже немає'
            p.result_url = url + '#s-parts'
        elif action == 'compare':
            if d.get('mouser'):
                from suppliers.models import MouserSettings
                if not MouserSettings.get().search_key:
                    return 'у Minerva немає ключа Mouser Search API («🔌 Підключення Mouser»)'
            compare.start(draft, user, match=bool(d.get('match')), mouser=bool(d.get('mouser')),
                          mix=bool(d.get('apply_mix')))
            p.result_url = url + '#s-compare'
        elif action == 'mouser':
            if not user.has_perm(EST_ADD):
                return 'немає права створювати оцінки BOM'
            est = parts.to_mouser(draft, user)
            from suppliers.models import MouserSettings
            from suppliers.services import bom
            if MouserSettings.get().search_key:
                bom.start(est, user)
            p.result_url = reverse('admin:suppliers_bomestimate_work', args=[est.pk])
            p.new_value = (f'{p.new_value} · оцінка BOM #{est.pk}')[:2000]
        else:
            return 'невідома дія'
    except (parts.PartsError, compare.CompareError) as e:
        return str(e)[:300]
    p.save(update_fields=['result_url', 'new_value'])
    return ''


def describe(p) -> tuple:
    what = {'draft': '🧭 Нова чернетка JLCPCB', 'part': '🧭 Деталь JLCPCB позиції', 'sources': '🧭 «Звідки» деталей',
            'compare': '⚖️ JLCPCB ↔ Mouser', 'mouser': '🧮 Свої → оцінка BOM Mouser'}.get(
        (p.data or {}).get('action'), '🧭 JLCPCB')
    return what, p.old_value, p.new_value


HANDLERS = {'jlc_search_parts': jlc_search_parts, 'jlc_check_bom': jlc_check_bom, 'find_jlc_drafts': find_jlc_drafts,
            'get_jlc_draft': get_jlc_draft, 'propose_jlc_draft': propose_jlc_draft, 'propose_jlc_part': propose_jlc_part,
            'propose_jlc_sources': propose_jlc_sources, 'propose_jlc_compare': propose_jlc_compare,
            'propose_jlc_to_mouser': propose_jlc_to_mouser}
