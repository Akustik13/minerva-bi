"""🔢 Номери продукції для агента й MCP (agent/toolsets.py): пошук у реєстрі, «що це за номер», коди, підбір номера
за описом і пропозиція взяти / змінити номер — застосовує людина ✓ («🧩 Завдання агенту»).

Логіка — product_numbers/services.py (видача, пошук, довідка) і assist.py (підбір); номер видається лише при ✓
(services.take — наступний вільний у групі на ту мить), тож у пропозиції — номер «якщо ніхто не візьме раніше».
Читання — `product_numbers.view_productnumber`, пропозиції — add (взяти) / change (змінити).
"""
from agent.models import AgentProposal
from agent.toolsets import clamp, one_line, propose, require

VIEW_PERM = 'product_numbers.view_productnumber'
ADD_PERM = 'product_numbers.add_productnumber'
CHANGE_PERM = 'product_numbers.change_productnumber'
LIST_MAX = 100
EDITABLE = ('description', 'status', 'customer', 'project', 'hfss_file', 'altium_file', 'gerber_files', 'variants',
            'notes')

_EVIDENCE = {'type': 'string', 'description': 'Чому: що просила людина, лист, нарада, схожі номери…'}

FIND = {'name': 'find_product_numbers',
        'description': 'Реєстр номерів продукції (плати й вироби, які розробляємо; колишня таблиця Online_Product_'
                       'Catalogue). Номер = тип (2 літери: AN антена, TB тестова плата, TM трансивер-модуль, FT фільтр…) '
                       '+ частота / застосування (2 цифри: 08 LoRa 868, 24 Bluetooth / Wi-Fi 2.45 GHz, 15 GNSS…) + хто '
                       'створив (2 цифри) + порядковий (2 цифри), напр. TB240401; варіант — суфікс (-01C). Пошук: номер '
                       'або артикул (AN220213-01C-175 → AN220213), частина номера (AN08 — група), слова з опису / клієнта '
                       '/ файлів; фільтри — коди type, application, creator, стан, клієнт, проєкт (код P-…).',
        'input_schema': {'type': 'object', 'properties': {
            'query': {'type': 'string'}, 'type': {'type': 'string', 'description': 'Код типу, напр. AN'},
            'application': {'type': 'string', 'description': 'Код частоти, напр. 24'},
            'creator': {'type': 'string', 'description': 'Код розробника, напр. 04'},
            'status': {'type': 'string', 'description': 'development, proto_ready, released… (product_number_codes)'},
            'customer': {'type': 'string'}, 'project': {'type': 'string', 'description': 'Код проєкту P-…'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': LIST_MAX}}}}
GET = {'name': 'get_product_number',
       'description': 'Що це за номер: розшифровка кожної частини, усі записи з ним (опис, стан, клієнт, проєкт, файли '
                      'HFSS / Altium / Gerber, варіанти), товари складу з артикулом, що починається з номера (доступно / '
                      'на складі), група (скільки номерів, наступний вільний). Номер може бути й артикулом '
                      '(AN220213-01C-175-MHF1). Номера ще немає — чи він вільний.',
       'input_schema': {'type': 'object', 'properties': {'number': {'type': 'string'}}, 'required': ['number']}}
CODES = {'name': 'product_number_codes',
         'description': 'Довідники номерів продукції: типи (2 літери), частоти / застосування (2 цифри), розробники '
                        '(«Хто створив», 2 цифри; позначено, хто — людина ключа), клієнти номерів, стани.',
         'input_schema': {'type': 'object', 'properties': {}}}
SUGGEST = {'name': 'suggest_product_number',
           'description': 'Підібрати номер за описом виробу («BLE AoA анкер, тестова плата», «антена LoRa 868 для '
                          'Muster GmbH»): тип, частота, розробник, опис англійською, клієнт і схожі наявні номери; для '
                          'кожного варіанта — наступний вільний номер. Нічого не бере (взяти — propose_product_number). '
                          'ai=false — лише за словами довідників, без витрат на AI.',
           'input_schema': {'type': 'object', 'properties': {
               'text': {'type': 'string'}, 'ai': {'type': 'boolean'},
               'creator': {'type': 'string', 'description': 'Код розробника, якщо людину ключа ще не прив’язано'}},
               'required': ['text']}}
PROPOSE = {'name': 'propose_product_number',
           'description': 'Запропонувати (людина підтвердить ✓): action take — взяти наступний вільний номер групи '
                          'type + application + creator (номер видається при ✓; якщо його тим часом хтось узяв — '
                          'наступний), з описом (англійською, як у реєстрі), клієнтом, проєктом (код P-…), станом; '
                          'action update — змінити поля наявного запису (description, status, customer, project, '
                          'hfss_file, altium_file, gerber_files, variants, notes).',
           'input_schema': {'type': 'object', 'properties': {
               'action': {'type': 'string', 'enum': ['take', 'update']},
               'type': {'type': 'string'}, 'application': {'type': 'string'}, 'creator': {'type': 'string'},
               'description': {'type': 'string'}, 'customer': {'type': 'string'}, 'project': {'type': 'string'},
               'status': {'type': 'string'},
               'number': {'type': 'string', 'description': 'Для update: номер або #id запису'},
               'fields': {'type': 'object', 'description': 'Для update: поля й нові значення'},
               'evidence': _EVIDENCE}, 'required': ['evidence']}}

TOOLS = [FIND, GET, CODES, SUGGEST, PROPOSE]
KINDS = {AgentProposal.PNUMBER: '🔢 Номер продукції'}
APPLY_PERMS = (ADD_PERM, CHANGE_PERM)


def tools_for(user) -> list:
    if user is None or not user.has_perm(VIEW_PERM):
        return []
    out = [FIND, GET, CODES]
    if user.has_perm(ADD_PERM):
        out.append(SUGGEST)
    if user.has_perm(ADD_PERM) or user.has_perm(CHANGE_PERM):
        out.append(PROPOSE)
    return out


def _line(d) -> str:
    bits = [d['number'], d['status_name'], one_line(d['description'] or '—', 140)]
    if d['customer']:
        bits.append(f'клієнт {d["customer"]}')
    if d.get('project'):
        bits.append(f'проєкт {d["project"]["code"]}')
    return ' · '.join(bits) + f'  (#{d["id"]})'


def _project(value):
    from agent.tools import ToolError
    from projects.models import Project
    value = str(value or '').strip()
    if not value:
        return None
    p = (Project.objects.filter(pk=int(value)).first() if value.isdigit()
         else Project.objects.filter(code__iexact=value.split()[0]).first())
    if p is None:
        raise ToolError(f'проєкту «{value}» немає')
    return p


def find_product_numbers(ctx, args) -> str:
    from product_numbers import services
    require(ctx.task.owner, VIEW_PERM)
    project = _project(args.get('project')) if args.get('project') else None
    qs = services.search(args.get('query', ''), type_=args.get('type', ''), application=args.get('application', ''),
                         creator=args.get('creator', ''), status=args.get('status', ''),
                         customer=args.get('customer', ''), project=project)
    limit = clamp(args.get('limit'), 40, 1, LIST_MAX)
    total = qs.count()
    rows = [_line(services.info(o)) for o in qs.order_by('base', 'suffix', 'pk')[:limit]]
    if not rows:
        return 'Нічого не знайдено.'
    more = f'\n… ще {total - limit}' if total > limit else ''
    return f'Номерів: {total}\n' + '\n'.join(rows) + more


def get_product_number(ctx, args) -> str:
    from agent.tools import ToolError
    from product_numbers import services
    require(ctx.task.owner, VIEW_PERM)
    d = services.lookup(args.get('number', ''))
    if d.get('kind') != 'number':
        raise ToolError('це не номер (2 латинські літери + 6 цифр, напр. TB240401)')
    out = [f'{d["number"]}' + (f' (основа {d["base"]}, варіант {d["suffix"]})' if d['suffix'] else '')]
    out.append('Розшифровка: ' + ' · '.join(f'{p["code"]} — {p["name"] or ("порядковий" if p["part"] == "serial" else "немає в довіднику")}'
                                             for p in d['parts']))
    if not d['found']:
        out.append('У реєстрі такого номера немає' + (' — він вільний.' if d.get('free') else
                                                      ' — номери групи вже далі (можливо, взяли поза реєстром).'))
    if d.get('duplicate'):
        out.append('⚠️ Номер має кілька різних записів (успадковано з таблиці).')
    for r in d['records']:
        out.append('— ' + _line(r))
        files = [x for x in (r['hfss_file'], r['altium_file'], r['gerber_files']) if x]
        if files:
            out.append('  файли: ' + one_line(' · '.join(files), 300))
        if r['variants']:
            out.append('  варіанти: ' + one_line(r['variants'], 300))
        if r['notes']:
            out.append('  примітки: ' + one_line(r['notes'], 300))
    if ctx.task.owner.has_perm('inventory.view_product'):
        prods = d.get('products') or []
        out.append('Товари складу: ' + ('; '.join(f'{p["sku"]} (доступно {p["available"]:g} / на складі '
                                                  f'{p["on_hand"]:g})' for p in prods) if prods else 'немає'))
    g = d.get('group') or {}
    out.append(f'Група {g.get("prefix")}: номерів {g.get("count")}, наступний вільний {g.get("next") or "—"}')
    return '\n'.join(out)


def product_number_codes(ctx, args) -> str:
    from product_numbers import services
    require(ctx.task.owner, VIEW_PERM)
    d = services.dictionaries(ctx.task.owner)
    out = ['Номер = тип + частота / застосування + хто створив + порядковий (2 цифри), напр. TB240401.',
           'ТИПИ: ' + '; '.join(f'{t["code"]} {t["name"]}' for t in d['types']),
           'ЧАСТОТИ / ЗАСТОСУВАННЯ: ' + '; '.join(f'{a["code"]} {a["name"]}' for a in d['applications']),
           'ХТО СТВОРИВ: ' + ('; '.join(f'{c["code"]} {c["name"]}' + (' (людина ключа)' if c['me'] else '')
                                        for c in d['creators']) or '—'),
           'КЛІЄНТИ: ' + (', '.join(c['name'] + (f' ({c["code"]})' if c['code'] else '') for c in d['customers']) or '—'),
           'СТАНИ: ' + '; '.join(f'{s["code"]} — {s["name"]}' for s in d['statuses'])]
    return '\n'.join(out)


def suggest_product_number(ctx, args) -> str:
    from agent.tools import ToolError
    from product_numbers import assist
    require(ctx.task.owner, ADD_PERM)
    text = str(args.get('text') or '').strip()
    if not text:
        raise ToolError('text — опис виробу')
    d = assist.suggest(text, ctx.task.owner, use_ai=args.get('ai', True) is not False,
                       creator=str(args.get('creator') or ''))
    if not d.get('options'):
        return (d.get('note') or 'Не вдалося підібрати.') + ' ' + (d.get('new_code_hint') or '')
    src = 'AI' if d['source'] == 'ai' else 'слова довідників'
    out = [f'Підібрано ({src}){": " + d["note"] if d.get("note") else ""}']
    for i, o in enumerate(d['options']):
        num = o['number'] or (o['prefix'] + '··')
        out.append(f'{"⭐" if i == 0 else "•"} {num} — {o["type"]} {o["type_name"]} · {o["application"]} '
                   f'{o["application_name"]}' + (f' · {o["creator"]} {o["creator_name"]}' if o['creator'] else '')
                   + (f' — {o["reason"]}' if o['reason'] else '') + (f' ⚠️ {o["error"]}' if o['error'] else ''))
    out.append(f'Опис: {d.get("description") or "—"}')
    if d.get('customer'):
        out.append(f'Клієнт: {d["customer"]["name"]}')
    if d.get('similar'):
        out.append('Схожі наявні: ' + '; '.join(f'{s["number"]} {one_line(s["description"], 80)}' for s in d['similar']))
    if d.get('new_code_hint'):
        out.append(d['new_code_hint'])
    if d.get('creator_missing'):
        out.append('Людини ключа немає серед розробників — у creator вкажіть код розробника.')
    out.append('Взяти номер — propose_product_number (action take), людина підтвердить ✓.')
    return '\n'.join(out)


def propose_number(ctx, args) -> str:
    from agent.tools import ToolError
    from product_numbers import services
    from product_numbers.models import ProductNumber
    user = ctx.task.owner
    action = args.get('action') or 'take'
    if action == 'take':
        require(user, ADD_PERM)
        try:
            preview = services.peek(args.get('type'), args.get('application'), args.get('creator') or user)
        except services.NumberError as e:
            raise ToolError(str(e))
        project = _project(args.get('project')) if args.get('project') else None
        customer = str(args.get('customer') or '').strip()
        if customer and services.resolve_customer(customer) is None:
            raise ToolError(f'клієнта «{customer}» немає в довіднику номерів (product_number_codes)')
        status = services.normalize_status(args.get('status')) if args.get('status') else ''
        if args.get('status') and not status:
            raise ToolError('невідомий стан (product_number_codes)')
        creator = services.resolve_creator(args.get('creator') or user)
        desc = str(args.get('description') or '').strip()[:2000]
        propose(ctx, AgentProposal.PNUMBER, field=preview['prefix'], old='',
                new=f'{preview["number"]} — {one_line(desc or "без опису", 200)}', evidence=args.get('evidence', ''),
                data={'action': 'take', 'type': preview['prefix'][:2], 'application': preview['prefix'][2:4],
                      'creator': creator.code, 'description': desc, 'customer': customer,
                      'project': project.pk if project else None, 'status': status,
                      'request': str(args.get('evidence') or '')[:2000]})
        return (f'Записано на перевірку: взяти номер {preview["number"]} ({preview["meaning"]}). Видасться при ✓ '
                f'людини — якщо його тим часом візьмуть, буде наступний вільний у групі {preview["prefix"]}.')
    if action == 'update':
        require(user, CHANGE_PERM)
        ref = str(args.get('number') or '').strip()
        obj = None
        if ref.lstrip('#').isdigit():
            obj = ProductNumber.objects.filter(pk=int(ref.lstrip('#'))).first()
        elif ref:
            same = list(ProductNumber.objects.filter(number__iexact=ref))
            if len(same) > 1:
                raise ToolError(f'{ref} має кілька записів — вкажіть #id (get_product_number)')
            obj = same[0] if same else None
        if obj is None:
            raise ToolError(f'запису «{ref}» немає')
        fields = args.get('fields') or {}
        if not isinstance(fields, dict) or not fields:
            raise ToolError('fields — що змінити')
        bad = sorted(set(fields) - set(EDITABLE))
        if bad:
            raise ToolError('ці поля не змінюються: ' + ', '.join(bad))
        if 'status' in fields and not services.normalize_status(fields['status']):
            raise ToolError('невідомий стан (product_number_codes)')
        if fields.get('customer') and services.resolve_customer(fields['customer']) is None:
            raise ToolError('такого клієнта немає в довіднику номерів')
        if fields.get('project'):
            fields['project'] = _project(fields['project']).code
        old = {k: _show(obj, k) for k in fields}
        propose(ctx, AgentProposal.PNUMBER, field=obj.number,
                old='; '.join(f'{k}: {one_line(v, 80)}' for k, v in old.items()),
                new='; '.join(f'{k}: {one_line(v, 80)}' for k, v in fields.items()),
                evidence=args.get('evidence', ''), data={'action': 'update', 'id': obj.pk, 'fields': fields,
                                                         'old': old})
        return f'Записано на перевірку: змінити {obj.number} — ' + ', '.join(fields)
    raise ToolError('action — take або update')


def _show(obj, field) -> str:
    v = getattr(obj, field)
    if field == 'status':
        return obj.status
    if field == 'customer':
        return v.name if v else ''
    if field == 'project':
        return v.code if v else ''
    return '' if v is None else str(v)


def apply(p, user) -> str:
    from product_numbers import services
    from product_numbers.models import ProductNumber
    d = p.data or {}
    if d.get('action') == 'take':
        if not user.has_perm(ADD_PERM):
            return 'немає права брати номери продукції'
        from projects.models import Project
        project = Project.objects.filter(pk=d.get('project')).first() if d.get('project') else None
        try:
            obj = services.take(d.get('type'), d.get('application'), d.get('creator'),
                                description=d.get('description', ''), customer=d.get('customer') or None,
                                project=project, status=d.get('status', ''), user=user, source=ProductNumber.MCP,
                                request_text=d.get('request', ''))
        except services.NumberError as e:
            return str(e)
        p.result_url = services.admin_url(obj)
        p.new_value = f'{obj.number} — {one_line(obj.description or "без опису", 200)}'
        p.save(update_fields=['result_url', 'new_value'])
        return ''
    if d.get('action') == 'update':
        if not user.has_perm(CHANGE_PERM):
            return 'немає права змінювати номери продукції'
        obj = ProductNumber.objects.filter(pk=d.get('id')).first()
        if obj is None:
            return 'запису вже немає'
        for k, v in (d.get('old') or {}).items():
            if _show(obj, k) != v:
                return f'{k} змінилось після пропозиції — перевірте ще раз'
        for k, v in (d.get('fields') or {}).items():
            if k == 'status':
                v = services.normalize_status(v)
            elif k == 'customer':
                v = services.resolve_customer(v) if v else None
            elif k == 'project':
                from projects.models import Project
                v = Project.objects.filter(code__iexact=v).first() if v else None
            else:
                v = str(v or '').strip()
            setattr(obj, k, v)
        from django.utils import timezone
        obj.modified_on = timezone.localdate()
        obj.save()
        p.result_url = services.admin_url(obj)
        p.save(update_fields=['result_url'])
        return ''
    return 'невідома дія'


def describe(p) -> tuple:
    if (p.data or {}).get('action') == 'take':
        return '🔢 Взяти номер продукції', '—', p.new_value
    return '🔢 Змінити номер продукції', f'{p.field}: {p.old_value}', p.new_value


HANDLERS = {'find_product_numbers': find_product_numbers, 'get_product_number': get_product_number,
            'product_number_codes': product_number_codes, 'suggest_product_number': suggest_product_number,
            'propose_product_number': propose_number}
