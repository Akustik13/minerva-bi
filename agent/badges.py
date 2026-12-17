"""🤖 Лічильники агента для меню («🤖 Агент Minerva») і «📌 Мій дашборд» — лише читання, кожному своє.

- tasks   — завдання людини, що чекають її перевірки (👀) + завершились помилкою за FAILED_DAYS;
- drafts  — чернетки агента в скриньках людини, яких ще ніхто не надіслав / не видалив, і листи, які агент
            надішле сам (заплановано, ще не пішли);
- journal — листи, на яких доручення агента впали з помилкою, за FAILED_DAYS.

«Нове» (червоне пульсування) — те, що агент закінчив ПІСЛЯ того, як людина востаннє відкривала відповідну сторінку
(`mark_seen`: список завдань / доручень / журналу, чернетки пошти, сторінка перевірки завдання).
Мітки — `UserProfile.ui_prefs["agent_seen"]` {ключ: ISO-час}, тож однаково на ПК і телефоні; ще не бачив — нове лише
те, що закінчилось за останню добу. Права — як у сторінок агента (view_agenttask / view_agentrule / view_agentrun),
дані — лише людини (власник завдання, власник скриньки).
"""
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

FAILED_DAYS = 7
FIRST_SEEN_HOURS = 24
KEYS = ('tasks', 'drafts', 'journal')
SEEN_KEY = 'agent_seen'

# пункти меню → ключ лічильника (адреси — ті самі, що в MV_GROUPS «🤖 Агент Minerva» у base_site.html)
MENU = {
    '/admin/agent/agenttask/': 'tasks',
    '/admin/agent/agentrule/': 'drafts',
    '/admin/agent/agentrun/': 'journal',
}


def _profile(user):
    try:
        return user.profile
    except Exception:  # noqa: BLE001 — без профілю «нового» немає
        return None


def _seen(user) -> dict:
    p = _profile(user)
    raw = (getattr(p, 'ui_prefs', None) or {}).get(SEEN_KEY) if p is not None else None
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        at = parse_datetime(v) if isinstance(v, str) else None
        if k in KEYS and at is not None:
            out[k] = at if timezone.is_aware(at) else timezone.make_aware(at)
    return out


def mark_seen(user, key, upto=None):
    """Людина побачила `key` (відкрила сторінку): «нове» — лише те, що закінчиться після `upto` (за замовчуванням
    зараз). Мітка лише посувається вперед; рядок профілю — під select_for_update, решта ui_prefs не змінюється."""
    from django.db import transaction
    if key not in KEYS or not getattr(user, 'is_authenticated', False):
        return
    p = _profile(user)
    if p is None or p.pk is None:
        return
    upto = upto or timezone.now()
    old = _seen(user).get(key)
    if old is not None and old >= upto:
        return
    try:
        with transaction.atomic():
            row = type(p)._default_manager.select_for_update().filter(pk=p.pk).first()
            if row is None:
                return
            prefs = dict(row.ui_prefs or {})
            seen = dict(prefs.get(SEEN_KEY) or {}) if isinstance(prefs.get(SEEN_KEY), dict) else {}
            cur = parse_datetime(seen.get(key) or '') if isinstance(seen.get(key), str) else None
            if cur is not None and timezone.is_naive(cur):
                cur = timezone.make_aware(cur)
            if cur is not None and cur >= upto:
                return
            seen[key] = upto.isoformat()
            prefs[SEEN_KEY] = seen
            type(p)._default_manager.filter(pk=row.pk).update(ui_prefs=prefs)
            p.ui_prefs = prefs
    except Exception:  # noqa: BLE001 — мітка «бачив» не варта помилки сторінки
        return


def _is_new(qs, field, since):
    return qs.filter(**{f'{field}__gt': since}).exists()


def summary(user) -> dict:
    """{ключ: {n, new, sev, title, …}} для пунктів меню й плиток дашборда; без права — ключа немає."""
    from agent.models import AgentRun, AgentTask
    out = {}
    if not getattr(user, 'is_authenticated', False) or not user.is_active:
        return out
    now = timezone.now()
    week = now - timedelta(days=FAILED_DAYS)
    seen = _seen(user)

    def since(key):
        return seen.get(key) or (now - timedelta(hours=FIRST_SEEN_HOURS))

    if user.has_perm('agent.view_agenttask'):
        mine = AgentTask.objects.filter(owner=user)
        review = mine.filter(status=AgentTask.REVIEW)
        failed = mine.filter(status=AgentTask.FAILED, finished_at__gte=week)
        running = mine.filter(status__in=(AgentTask.QUEUED, AgentTask.RUNNING)).count()
        n_review, n_failed = review.count(), failed.count()
        from django.db.models import Q
        from agent.models import AgentProposal
        at = since('tasks')
        # перевірка: агент закінчив після того, як людина бачила список, — або дописав пропозицію (MCP пише в те саме
        # завдання весь день, finished_at там порожній)
        review_new = bool(n_review) and review.filter(
            Q(finished_at__gt=at) | Q(proposals__status=AgentProposal.PENDING, proposals__created_at__gt=at)).exists()
        failed_new = bool(n_failed) and _is_new(failed, 'finished_at', at)
        new = review_new or failed_new
        parts = []
        if n_review:
            parts.append(f'👀 чекають перевірки: {n_review}')
        if n_failed:
            parts.append(f'⚠️ з помилкою за {FAILED_DAYS} днів: {n_failed}')
        if running:
            parts.append(f'⚙️ агент працює: {running}')
        out['tasks'] = {'n': n_review + n_failed, 'review': n_review, 'failed': n_failed, 'running': running,
                        'new': new, 'review_new': review_new, 'failed_new': failed_new,
                        'sev': 'warn' if n_failed else '', 'title': ' · '.join(parts)}

    if user.has_perm('agent.view_agentrule') or user.has_perm('agent.view_agentrun'):
        runs = AgentRun.objects.filter(rule__account__user=user)
        drafts = runs.filter(status=AgentRun.DRAFTED, outcome='', draft__isnull=False)
        planned = runs.filter(status=AgentRun.SCHEDULED, scheduled__status='pending', scheduled__sent_at__isnull=True)
        n_drafts, n_planned = drafts.count(), planned.count()
        if user.has_perm('agent.view_agentrule'):
            parts = []
            if n_drafts:
                parts.append(f'📝 чернеток агента чекають вас: {n_drafts}')
            if n_planned:
                parts.append(f'✉️ агент надішле сам: {n_planned}')
            out['drafts'] = {'n': n_drafts, 'planned': n_planned,
                             'new': bool(n_drafts) and _is_new(drafts, 'finished_at', since('drafts')),
                             'sev': '', 'title': ' · '.join(parts)}
        if user.has_perm('agent.view_agentrun'):
            bad = runs.filter(status=AgentRun.FAILED, created_at__gte=week)
            n_bad = bad.count()
            out['journal'] = {'n': n_bad, 'new': bool(n_bad) and _is_new(bad, 'created_at', since('journal')),
                              'sev': 'warn' if n_bad else '',
                              'title': f'⚠️ листів з помилкою агента за {FAILED_DAYS} днів: {n_bad}' if n_bad else ''}

    if user.has_perm('agent.view_agentschedule'):
        from agent.models import AgentSchedule
        out['schedules'] = {'n': AgentSchedule.objects.filter(owner=user, enabled=True).count(), 'new': False}
    return out


def widget_data(user) -> dict:
    """Ключі для /dashboard/api/widget-data/ («📌 Мій дашборд»): agent_* числа, `_new` — що пульсує, `_href` —
    куди веде плитка помилок, `_agent` — у людини є агент (плитки-посилання агента)."""
    s = summary(user)
    if not s:
        return {}
    data, new, href = {}, {}, {}
    if 'tasks' in s:
        t = s['tasks']
        data['agent_review'], data['agent_running'] = t['review'], t['running']
        new['agent_review'] = t['review_new']
    if 'drafts' in s:
        data['agent_drafts'], data['agent_planned'] = s['drafts']['n'], s['drafts']['planned']
        new['agent_drafts'] = s['drafts']['new']
    if 'tasks' in s or 'journal' in s:
        t_bad = s.get('tasks', {}).get('failed', 0)
        j_bad = s.get('journal', {}).get('n', 0)
        data['agent_errors'] = t_bad + j_bad
        new['agent_errors'] = bool(s.get('tasks', {}).get('failed_new') or s.get('journal', {}).get('new'))
        href['agent_errors'] = ('/admin/agent/agentrun/?status__exact=failed' if j_bad >= t_bad and 'journal' in s
                                else '/admin/agent/agenttask/?status__exact=failed')
    if 'schedules' in s:
        data['agent_schedules'] = s['schedules']['n']
    data['_new'], data['_href'], data['_agent'] = new, href, True
    return data
