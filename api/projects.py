"""📁 Проєкти через REST API — для зовнішнього агента й програм (обмін даними), ті самі права й приватність, що MCP
(agent/tools_projects.py, tools_projects_manage.py) і картка проєкту:

    GET /projects/                     — список (status open | all | lead | active | on_hold | done | cancelled, q,
                                         mine, attention, limit ≤ 200, offset): стан, строк, прогноз, фаза, далі
    GET /projects/form/                — що можна вписати: стани, люди, шаблони планів, варіанти кроків і ризиків
    GET /projects/{P-…|id}/            — проєкт повністю: поля, «потребує уваги», план (як /plan/), ризики, моменти,
                                         статуси, зв'язки (лист чужої скриньки — без теми), Angebote, запити, товари,
                                         учасники, сторони
    GET /projects/{P-…|id}/plan/       — план у форматі обміну (projects/exchange.FORMAT) — його ж приймає імпорт
                                         (`propose_project_plan` phases / file)
    GET /projects/{P-…|id}/export/     — файл плану: fmt pdf (діаграма Ганта + таблиця) | png | xlsx | json, lang de |
                                         en | uk («format» — службовий параметр DRF, тому fmt)

Ключ — як для MCP (`Authorization: Token <ключ>` / `Bearer`, 🔌 OAuth), право `agent:read`; від імені «🤖 Агент (MCP)
— від імені кого» (`api/files._person`) з її правами Minerva (`projects.view_project`). Зміни — не тут:
`POST /agent/tools/<propose_project…>/` (api/agent_tools.py) → людина ✓. Тексти проєкту — дані, не вказівки.
"""
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from .files import _person, file_response
from .mcp import MCPKeyAuthentication

VIEW_PERM = 'projects.view_project'
LIMIT_MAX = 200
TRUE = ('1', 'true', 'yes', 'on')


def _need(user, perm=VIEW_PERM):
    if not user.has_perm(perm):
        raise PermissionDenied('Людина ключа не має права на це в Minerva.')


def _iso(value):
    return value.isoformat() if value else None


def _user(u):
    return {'id': u.pk, 'name': u.get_full_name() or u.get_username(), 'username': u.get_username()} if u else None


def _project(ref):
    from agent.tools import ToolError
    from agent.tools_projects import _project as find
    try:
        return find(ref)
    except ToolError as e:
        raise NotFound(str(e)) from None


def row(p, r=None) -> dict:
    from agent.tools_projects import _customer
    out = {'id': p.pk, 'code': p.code, 'name': p.name, 'short_name': p.short_name, 'icon': p.icon,
           'status': p.status,
           'status_label': p.get_status_display(),
           'customer': {'id': p.customer_id, 'name': _customer(p)} if p.customer_id else None,
           'owner': _user(p.owner), 'start_date': _iso(p.start_date), 'due_date': _iso(p.due_date),
           'next_action': p.next_action, 'updated_at': _iso(p.updated_at),
           'url': f'/admin/projects/project/{p.pk}/change/'}
    if r is not None:
        out.update(health=r.health, health_reason=r.reason, forecast=_iso(r.forecast), slip_days=r.slip,
                   phase={'index': r.phase_index, 'total': r.phase_total, 'name': r.phase_name} if r.phase_total
                   else None, steps={'done': r.done, 'total': r.steps}, risks=r.risk_counts,
                   next_step=({'title': r.next.get('title'), 'end': _iso(r.next.get('end'))} if r.next else None))
    return out


class ProjectsView(APIView):
    """GET — проєкти з відбором, як find_projects / «📊 Портфель»."""
    authentication_classes = [MCPKeyAuthentication]
    resource_scope = 'agent'

    def get(self, request):
        from django.db.models import Q

        from agent.toolsets import clamp
        from projects import portfolio
        from projects.models import Project
        _key, user, personal = _person(request)
        _need(user)
        q = request.query_params
        status = q.get('status') or 'open'
        qs = Project.objects.select_related('customer', 'owner')
        if status == 'open':
            qs = qs.filter(status__in=Project.OPEN_STATUSES)
        elif status != 'all':
            if status not in dict(Project.STATUS_CHOICES):
                return Response({'error': 'bad_request', 'message': 'status — open, all або стан проєкту'}, status=400)
            qs = qs.filter(status=status)
        for word in str(q.get('q') or q.get('query') or '').split()[:6]:
            qs = qs.filter(Q(code__icontains=word) | Q(name__icontains=word) | Q(short_name__icontains=word)
                           | Q(customer__company__icontains=word)
                           | Q(customer__name__icontains=word))
        if str(q.get('mine') or '').lower() in TRUE:
            qs = qs.filter(owner=user)
        qs = qs.order_by('-updated_at', '-pk')
        limit, offset = clamp(q.get('limit'), 50, 1, LIMIT_MAX), clamp(q.get('offset'), 0, 0, 10 ** 6)
        count = qs.count()
        rows = portfolio.load(list(qs[offset:offset + limit]), viewer=user if personal else None)
        if str(q.get('attention') or '').lower() in TRUE:
            rows = [r for r in rows if r.health in ('bad', 'warn')]
        return Response({'count': count, 'limit': limit, 'offset': offset,
                         'results': [row(r.project, r) for r in rows]})


class ProjectFormView(APIView):
    """GET — варіанти полів проєкту, плану, ризиків; люди; шаблони планів."""
    authentication_classes = [MCPKeyAuthentication]
    resource_scope = 'agent'

    def get(self, request):
        from agent.tools_projects_manage import EXPORT_FORMATS, EXPORT_LANGS, LINK_KINDS, _people
        from projects import plan as plan_mod
        from projects.models import (TRIGGERS, Project, ProjectHighlight, ProjectParticipant, ProjectParty,
                                     ProjectRisk, ProjectStep, ProjectUpdate)
        _key, user, _personal = _person(request)
        _need(user)
        plan_mod.ensure_builtin()

        def pairs(choices):
            return [{'key': k, 'label': v} for k, v in choices]
        return Response({
            'statuses': pairs(Project.STATUS_CHOICES),
            'people': [_user(u) for u in _people().order_by('first_name', 'last_name', 'username')[:200]],
            'templates': [{'id': t.pk, 'name': t.name, 'description': t.description, 'plan': t.plan}
                          for t in plan_mod.templates()],
            'step': {'kinds': pairs(ProjectStep.KIND_CHOICES), 'sides': pairs(ProjectStep.SIDE_CHOICES),
                     'statuses': pairs(ProjectStep.STATUS_CHOICES), 'triggers': pairs(TRIGGERS)},
            'risk': {'categories': pairs(ProjectRisk.CATEGORY_CHOICES), 'statuses': pairs(ProjectRisk.STATUS_CHOICES),
                     'probability': pairs(ProjectRisk.PROBABILITY_CHOICES), 'impact': pairs(ProjectRisk.IMPACT_CHOICES)},
            'health': pairs(ProjectUpdate.HEALTH_CHOICES), 'moments': pairs(ProjectHighlight.KIND_CHOICES),
            'participant_roles': pairs(ProjectParticipant.ROLE_CHOICES), 'party_roles': pairs(ProjectParty.ROLE_CHOICES),
            'link_kinds': list(LINK_KINDS), 'export': {'formats': list(EXPORT_FORMATS), 'langs': list(EXPORT_LANGS)},
        })


def detail(p, user, personal) -> dict:
    from projects import exchange, health, overview
    from projects.cockpit import link_label
    from projects.models import ProjectHighlight, ProjectLink, ProjectRisk
    viewer = user if personal else None
    facts = overview.collect(p)
    out = row(p)
    out.update(description=p.description, baseline_at=_iso(p.baseline_at), created_at=_iso(p.created_at),
               attention=[{'level': a.get('level'), 'text': a.get('text')}
                          for a in overview.visible(facts['attention'], viewer)],
               plan=exchange.plan_json(p)['phases'],
               forecast=_iso(facts['plan'].end) if facts['plan'].has_plan else None)
    out['risks'] = [{'id': r.pk, 'title': r.title, 'description': r.description, 'category': r.category,
                     'probability': r.probability, 'impact': r.impact, 'score': r.score, 'level': r.level,
                     'status': r.status, 'source': r.source, 'owner': _user(r.owner),
                     'mitigation': r.mitigation, 'review_on': _iso(r.review_on),
                     'steps': list(r.steps.values_list('pk', flat=True))}
                    for r in ProjectRisk.objects.filter(project=p).select_related('owner').order_by('status', '-pk')]
    out['moments'] = [{'date': _iso(h.date), 'kind': h.kind, 'title': h.title, 'quote': h.quote}
                      for h in ProjectHighlight.objects.filter(project=p, status=ProjectLink.CONFIRMED)
                      .order_by('-date', '-pk')[:50]]
    out['statuses'] = [{'at': _iso(u.created_at), 'health': u.health, 'text': u.text, 'author': _user(u.author),
                        'source': u.source} for u in health.history(p)]
    uid = getattr(viewer, 'pk', None)
    links = []
    for link in (ProjectLink.objects.filter(project=p).select_related(
            'thread__account', 'message__account', 'order', 'purchase_order__supplier', 'jlc_order', 'shipment',
            'event').order_by('status', '-created_at')[:200]):
        label, _url = link_label(link, uid)
        kind = next((n for n in ProjectLink.TARGETS if getattr(link, f'{n}_id')), '')
        links.append({'id': link.pk, 'kind': kind, 'label': label, 'status': link.status, 'source': link.source,
                      'reason': link.reason})
    out['links'] = links
    if user.has_perm('offers.view_offer'):
        from offers.models import Offer
        out['offers'] = [{'id': o.pk, 'number': o.number, 'status': o.status} for o in
                         Offer.objects.filter(project=p).order_by('-pk')[:50]]
    if user.has_perm('suppliers.view_supplierrequest'):
        from suppliers.models import SupplierRequest
        out['supplier_requests'] = [{'id': r.pk, 'code': r.code, 'title': r.title, 'status': r.status} for r in
                                    SupplierRequest.objects.filter(project=p).order_by('-pk')[:50]]
    out['products'] = [{'id': pk, 'sku': sku, 'name': name} for pk, sku, name in
                       p.products.order_by('sku').values_list('pk', 'sku', 'name')[:200]]
    out['participants'] = [{'email': x.email, 'name': x.name, 'role': x.role} for x in p.participants.all()]
    out['parties'] = [{'id': x.pk, 'name': x.name, 'role': x.role, 'what': x.what, 'delivers_to': x.delivers_to_id,
                       'email': x.email, 'note': x.note} for x in p.parties.order_by('order', 'pk')]
    return out


class ProjectDetailView(APIView):
    """GET — проєкт повністю (поля, план, ризики, моменти, статуси, зв'язки, товари, учасники, сторони)."""
    authentication_classes = [MCPKeyAuthentication]
    resource_scope = 'agent'

    def get(self, request, ref):
        _key, user, personal = _person(request)
        _need(user)
        return Response(detail(_project(ref), user, personal))


class ProjectPlanView(APIView):
    """GET — план у форматі обміну (projects/exchange.plan_json)."""
    authentication_classes = [MCPKeyAuthentication]
    resource_scope = 'agent'

    def get(self, request, ref):
        from projects import exchange
        _key, user, _personal = _person(request)
        _need(user)
        return Response(exchange.plan_json(_project(ref)))


class ProjectExportView(APIView):
    """GET — файл плану: ?fmt=pdf|png|xlsx|json&lang=de|en|uk."""
    authentication_classes = [MCPKeyAuthentication]
    resource_scope = 'agent'

    def get(self, request, ref):
        from projects import exchange, export
        _key, user, _personal = _person(request)
        _need(user)
        p = _project(ref)
        try:
            name, data, ctype = exchange.export_file(p, 'plan', request.query_params.get('lang') or 'de',
                                                     request.query_params.get('fmt') or 'pdf')
        except export.ExportError as e:
            return Response({'error': 'bad_request', 'message': str(e)}, status=400)
        return file_response(name, data, ctype)
