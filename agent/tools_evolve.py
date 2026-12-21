"""🧬 Саморозвиток Minerva для агента й MCP (agent/toolsets.py): LLM записує побажання — чого бракує, що незручно,
помилки, ключові механізми й критичні моменти, які помітила під час роботи.

suggest_improvement нічого в Minerva не змінює й не стає пропозицією «🧩 Завдання агенту»: побажання йде в
«💡 Побажання до Minerva» (evolve/services.add_wish), там людина розбирає, Minerva складає завдання на доробку, і лише
після рішення людини Claude Code реалізує його на окремій гілці. Ключу досить agent:read (agent/mcp.NOTE_TOOLS).
list_improvements — назви й стан побажань (щоб не дублювати); текст — лише своїх.
Дає будь-якій активній людині, поки «Приймати побажання від LLM» увімкнено.
"""
from agent.tools import ToolError
from agent.toolsets import clamp, one_line

_KINDS = ["feature", "improve", "bug", "mechanism", "critical", "docs"]

SUGGEST = {
    'name': 'suggest_improvement',
    'description': '🧬 Записати побажання до самої Minerva (саморозвиток системи): чого бракує (інструмента, поля, '
                   'фільтра, звіту), що незручно, де помилка — або ключовий механізм (як насправді працює процес, що '
                   'важливо не зламати) чи критичний момент (ризик втратити дані, гроші, замовлення). Нічого не '
                   'змінює: людина розбере побажання, Minerva складе завдання на доробку. Те саме ще раз — лише '
                   '«просили N разів». Без персональних даних (імен клієнтів, адрес, телефонів, ключів). kind: '
                   'feature — нова можливість, improve — покращення, bug — помилка, mechanism — ключовий механізм, '
                   'critical — критичний момент, docs — бракує пояснення в гіді.',
    'input_schema': {'type': 'object', 'properties': {
        'title': {'type': 'string', 'description': 'Коротко, що зробити (до 200 символів)'},
        'text': {'type': 'string', 'description': 'Суть: що саме, навіщо, як мало б бути'},
        'kind': {'type': 'string', 'enum': _KINDS},
        'area': {'type': 'string', 'description': 'Розділ Minerva: sales, inventory, email_assistant, shipping, '
                                                  'crm, projects, agent… або своїми словами'},
        'where': {'type': 'string', 'description': 'Де виникло: що ви робили, який інструмент чи сторінка'},
        'example': {'type': 'string', 'description': 'Приклад або кроки (без персональних даних)'}},
        'required': ['title', 'text']}}
LIST = {
    'name': 'list_improvements',
    'description': '🧬 Побажання до Minerva, які вже записано (назва, вид, стан, скільки разів просили, завдання) — '
                   'перевірити перед suggest_improvement, чи таке вже є. query — слова з назви; status — new, '
                   'grouped (у завданні), rejected, done.',
    'input_schema': {'type': 'object', 'properties': {
        'query': {'type': 'string'}, 'status': {'type': 'string', 'enum': ['new', 'grouped', 'rejected', 'done']},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}}}

TOOLS = [SUGGEST, LIST]


def enabled() -> bool:
    try:
        from django.apps import apps
        if not apps.is_installed('evolve'):
            return False
        from evolve.services import settings_
        return bool(settings_().enabled)
    except Exception:  # noqa: BLE001 — таблиці ще немає (до migrate) — без інструментів
        return False


def tools_for(user) -> list:
    if user is None or not getattr(user, 'is_active', False) or not enabled():
        return []
    return list(TOOLS)


def _client(ctx) -> str:
    key = getattr(ctx, 'api_key', None)
    if key is not None:
        from agent.mcp import client_name
        session = getattr(ctx, 'mcp_session', '') or getattr(ctx.task, 'mcp_session', '') or ''
        name = client_name(session if session and not session.startswith('day:') else '')
        return name if name != 'MCP-клієнт' else (key.name or name)
    task = ctx.task
    return f'Завдання агенту #{task.pk}' if getattr(task, 'pk', None) else 'Агент Minerva'


def _suggest(ctx, args):
    from evolve.models import Wish
    from evolve.services import EvolveError, add_wish
    user = ctx.task.owner
    if not enabled():
        raise ToolError('приймання побажань вимкнено')
    key = getattr(ctx, 'api_key', None)
    try:
        wish, created = add_wish(
            args.get('title'), args.get('text'), kind=str(args.get('kind') or 'improve'),
            area=args.get('area') or '', where=args.get('where') or '', example=args.get('example') or '',
            source=Wish.MCP if key is not None else Wish.AGENT, client=_client(ctx), key=key,
            author=user if getattr(user, 'pk', None) else None)
    except EvolveError as e:
        raise ToolError(str(e)) from None
    if created:
        return (f'✓ Записано побажання #{wish.pk} «{wish.title}» ({wish.get_kind_display()}). Людина розбере '
                f'його в «💡 Побажання до Minerva». Продовжуйте основне завдання.')
    return (f'✓ Таке побажання вже є — #{wish.pk} «{wish.title}» ({wish.get_status_display()}); тепер просили '
            f'{wish.times} разів, ваш контекст додано. Продовжуйте основне завдання.')


def _list(ctx, args):
    from evolve.services import find_wishes, wish_line
    user = ctx.task.owner
    rows = find_wishes(args.get('query') or '', args.get('status') or '', clamp(args.get('limit'), 30, 1, 100))
    if not rows:
        return 'Побажань не знайдено — можна записати нове (suggest_improvement).'
    out = []
    for w in rows:
        line = wish_line(w)
        if getattr(user, 'pk', None) and w.author_id == user.pk and w.text:
            line += ' — ' + one_line(w.text, 300)
        out.append(line)
    return 'Побажання до Minerva (назва · стан · скільки разів просили):\n' + '\n'.join(out)


HANDLERS = {'suggest_improvement': _suggest, 'list_improvements': _list}
