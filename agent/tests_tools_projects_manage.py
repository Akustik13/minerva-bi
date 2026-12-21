"""📁 Проєкти через MCP і REST: створити (з листа, з шаблоном плану), змінити поля, товари, учасників; зв'язки
(замовлення, Angebot, лист — лише своя скринька), план (свій, імпорт Excel / JSON, копія іншого проєкту, базовий,
шаблон), кроки й фази, ризики, статус, сторони, експорт PDF з діаграмою (без браузера) / Excel / JSON, лист із планом —
чернетка. Застосовує людина ✓; змінене після пропозиції не перезаписується.

python manage.py test agent.tests_tools_projects_manage --settings=tabele.settings_test
"""
import json
from datetime import timedelta

from agent import decide, tools, toolsets
from agent.models import AgentProposal, AgentTask
from agent.tests_tools_projects import ToolsBase
from api.models import APIKey
from crm.models import Customer
from email_assistant.models import EmailDraft
from projects import exchange, export, plan as plan_mod
from projects.models import (Project, ProjectLink, ProjectParticipant, ProjectParty, ProjectPhase, ProjectRisk,
                             ProjectStep, ProjectUpdate, StepDependency)
from sales.models import SalesOrder


class Base(ToolsBase):
    def setUp(self):
        super().setUp()
        self.customer = Customer.objects.create(name='Max Muster', company='ACME GmbH', email='buyer@acme.example')
        self.p = Project.objects.create(name='Antenne 5G', customer=self.customer, owner=self.user,
                                        start_date=self.today, due_date=self.today + timedelta(days=60))

    def ctx(self, owner=None, personal=True):
        c = super().ctx(owner)
        c.personal = personal
        return c

    def call(self, tool, ctx=None, **args):           # аргумент інструмента «name» — не плутати з назвою
        out, err = tools.run(ctx or self.ctx(), tool, args)
        self.assertFalse(err, out)
        return out

    def refused(self, tool, ctx=None, **args):
        out, err = tools.run(ctx or self.ctx(), tool, args)
        self.assertTrue(err, out)
        return out

    def apply_all(self, ctx, user=None):
        ids = list(ctx.task.proposals.values_list('pk', flat=True))
        out = decide.apply_selected(ctx.task, ids, user or self.user)
        return out

    def last(self, ctx):
        return ctx.task.proposals.order_by('-pk').first()

    def make_plan(self):
        phases = exchange.parse_json({'phases': [
            {'name': 'Entwicklung', 'steps': [{'title': 'Muster bauen', 'days': 5},
                                             {'title': 'Muster testen', 'days': 3}]},
            {'name': 'Lieferung', 'steps': [{'title': 'Freigabe', 'kind': 'milestone'}]}]})
        exchange.apply_import(self.p, phases, self.today, self.user)
        return {s.title: s for s in ProjectStep.objects.filter(project=self.p)}


class RightsTests(Base):
    def test_tools_by_rights(self):
        names = {t['name'] for t in toolsets.tools_for(self.user)}
        for n in ('project_form', 'project_plan', 'project_links', 'export_project', 'propose_project',
                  'propose_project_links', 'propose_project_plan', 'propose_project_steps', 'propose_project_risks',
                  'propose_project_status', 'propose_project_parties', 'propose_project_send'):
            self.assertIn(n, names)
        viewer = self.person('viewer', 'projects')
        names = {t['name'] for t in toolsets.tools_for(viewer)}
        self.assertIn('project_plan', names)
        self.assertNotIn('propose_project_steps', names)
        self.refused('propose_project_status', self.ctx(owner=viewer), project=self.p.code, health='on_track',
                     text='alles gut')
        self.assertEqual(toolsets.module_for_kind(AgentProposal.PROJECT).__name__, 'agent.tools_projects_manage')


class CreateEditTests(Base):
    def test_create_with_template_products_participants(self):
        ctx = self.ctx()
        out = self.call('propose_project', ctx, name='Hamster transmitters 30 MHz', customer='ACME GmbH',
                        due_date=(self.today + timedelta(days=90)).isoformat(), template=plan_mod.templates()[0].name, products_add=['AN220213-01C'],
                        participants_add=[{'email': 'Eng@acme.example', 'name': 'Eng', 'role': 'customer'}],
                        next_action='Muster bestellen', evidence='Kunde: bitte Projekt starten')
        self.assertIn('людина підтвердить', out)
        self.assertFalse(Project.objects.filter(name='Hamster transmitters 30 MHz').exists())
        res = self.apply_all(ctx)
        self.assertEqual(res['applied'], 1, res)
        p = Project.objects.get(name='Hamster transmitters 30 MHz')
        self.assertEqual((p.customer, p.owner, p.next_action), (self.customer, self.user, 'Muster bestellen'))
        self.assertTrue(p.code.startswith('P-'))
        self.assertTrue(ProjectStep.objects.filter(project=p).exists())             # план за шаблоном
        self.assertEqual(list(p.products.values_list('sku', flat=True)), ['AN220213-01C'])
        self.assertTrue(ProjectParticipant.objects.filter(project=p, email='eng@acme.example', role='customer').exists())
        pr = self.last(ctx)
        self.assertIn(p.code, pr.new_value)
        self.assertEqual(pr.result_url, f'/admin/projects/project/{p.pk}/change/')
        self.refused('propose_project', name='Hamster transmitters 30 MHz')        # відкритий з такою назвою вже є

    def test_create_from_own_mail_only_personal(self):
        acc = self.mailbox(self.user, 'slava@sevskiy.de')
        msg = self.mail(acc, 'Polecoz PO V440 – AN110206-01S 7000 pcs', 'buyer@acme.example')
        self.refused('propose_project', self.ctx(personal=False), message=msg.pk)   # спільний ключ — без пошти
        ctx = self.ctx()
        self.call('propose_project', ctx, message=msg.pk)
        self.assertIn('Polecoz', self.last(ctx).new_value)
        other = self.person('olga', 'projects', ops={'projects': ['view', 'add', 'change']})
        bad = decide.apply_selected(ctx.task, [self.last(ctx).pk], other)          # лист — лише власник завдання
        self.assertEqual(bad['applied'], 0)
        ctx2 = self.ctx()
        self.call('propose_project', ctx2, message=msg.pk, name='Polecoz 7000')
        self.apply_all(ctx2)
        p = Project.objects.get(name='Polecoz 7000')
        self.assertTrue(ProjectLink.objects.filter(project=p, thread=msg.thread, status=ProjectLink.CONFIRMED).exists())
        self.assertEqual(p.source_thread_id, msg.thread_id)

    def test_edit_only_named_and_stale(self):
        ctx = self.ctx()
        self.call('propose_project', ctx, project=self.p.code, status='on_hold', next_action='Warten auf Kunde',
                  products_add=['FT220407'])
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, Project.ACTIVE)
        self.apply_all(ctx)
        self.p.refresh_from_db()
        self.assertEqual((self.p.status, self.p.next_action), (Project.ON_HOLD, 'Warten auf Kunde'))
        self.assertEqual(self.p.name, 'Antenne 5G')                                 # не назване — як було
        self.assertIn('FT220407', list(self.p.products.values_list('sku', flat=True)))
        self.assertIn('нічого', self.call('propose_project', project=self.p.code, status='on_hold'))
        ctx = self.ctx()
        self.call('propose_project', ctx, project=self.p.code, name='Antenne 5G v2')
        Project.objects.filter(pk=self.p.pk).update(name='Antenne 5G (Kunde)')     # людина змінила тим часом
        res = self.apply_all(ctx)
        self.assertEqual(res['applied'], 0)
        self.assertEqual(Project.objects.get(pk=self.p.pk).name, 'Antenne 5G (Kunde)')
        self.refused('propose_project', project=self.p.code, start_date='2026-13-40')
        self.refused('propose_project', project=self.p.code, owner='niemand')


class LinksTests(Base):
    def test_link_order_offer_and_decide_suggestion(self):
        o = SalesOrder.objects.create(source='digikey', order_number='102497269', order_date=self.today)
        ctx = self.ctx()
        self.call('propose_project_links', ctx, project=self.p.code, link=['order:102497269'])
        self.apply_all(ctx)
        link = ProjectLink.objects.get(project=self.p, order=o)
        self.assertEqual(link.status, ProjectLink.CONFIRMED)
        sugg = ProjectLink.objects.create(project=self.p, purchase_order=None, order=SalesOrder.objects.create(
            source='shop', order_number='PO-31728-001', order_date=self.today), source=ProjectLink.AUTO,
            status=ProjectLink.SUGGESTED, reason='товар проєкту')
        out = self.call('project_links', project=self.p.code)
        self.assertIn(f"зв'язок #{sugg.pk}", out)
        ctx = self.ctx()
        self.call('propose_project_links', ctx, project=self.p.code, reject=[f'#{sugg.pk}'],
                  unlink=['order:102497269'])
        self.apply_all(ctx)
        sugg.refresh_from_db()
        self.assertEqual(sugg.status, ProjectLink.REJECTED)
        self.assertFalse(ProjectLink.objects.filter(pk=link.pk).exists())
        self.refused('propose_project_links', project=self.p.code, link=['order:999'])
        self.refused('propose_project_links', project=self.p.code, link=['fax:1'])

    def test_mail_link_needs_personal_and_own_mailbox(self):
        mine = self.mailbox(self.user, 'slava@sevskiy.de')
        msg = self.mail(mine, 'Re: Antenne 5G', 'buyer@acme.example')
        other = self.mailbox(self.other_user(), 'olga@sevskiy.de')
        alien = self.mail(other, 'Fremd', 'x@y.example')
        self.refused('propose_project_links', self.ctx(personal=False), project=self.p.code, link=[f'mail:{msg.pk}'])
        self.refused('propose_project_links', project=self.p.code, link=[f'mail:{alien.pk}'])
        ctx = self.ctx()
        self.call('propose_project_links', ctx, project=self.p.code, link=[f'mail:{msg.pk}'])
        self.apply_all(ctx)
        self.assertTrue(ProjectLink.objects.filter(project=self.p, thread=msg.thread).exists())

    def other_user(self):
        return self.person('olga2', 'projects')


class PlanTests(Base):
    def test_own_phases_then_steps_edit_and_dependencies(self):
        ctx = self.ctx()
        self.call('propose_project_plan', ctx, project=self.p.code, phases=[
            {'name': 'Entwicklung', 'gate': 'Muster OK', 'steps': [
                {'title': 'Muster bauen', 'days': 5}, {'title': 'Muster testen', 'days': 3},
                {'title': 'Freigabe', 'kind': 'milestone', 'after': [2]}]}])
        self.assertFalse(ProjectStep.objects.filter(project=self.p).exists())
        self.apply_all(ctx)
        steps = {s.title: s for s in ProjectStep.objects.filter(project=self.p)}
        self.assertEqual(len(steps), 3)
        self.assertTrue(StepDependency.objects.filter(predecessor=steps['Muster testen'],
                                                      successor=steps['Freigabe']).exists())
        self.assertEqual(ProjectPhase.objects.get(project=self.p).gate, 'Muster OK')
        out = self.call('project_plan', project=self.p.code)
        self.assertIn(f'крок #{steps["Muster bauen"].pk}', out)
        self.refused('propose_project_plan', project=self.p.code, template=plan_mod.templates()[0].name)  # не порожній
        ctx = self.ctx()
        self.call('propose_project_steps', ctx, project=self.p.code,
                  phases=[{'name': 'Serie'}],
                  steps=[{'id': f'#{steps["Muster testen"].pk}', 'status': 'doing', 'assignee': 'slava'},
                         {'title': 'Serie fertigen', 'phase': 'Serie', 'duration': 10, 'after': ['Freigabe']}],
                  delete_steps=[f'#{steps["Muster bauen"].pk}'])
        self.apply_all(ctx)
        t = ProjectStep.objects.get(pk=steps['Muster testen'].pk)
        self.assertEqual((t.status, t.assignee), (ProjectStep.DOING, self.user))
        self.assertEqual(t.title, 'Muster testen')                                 # не назване — як було
        serie = ProjectStep.objects.get(project=self.p, title='Serie fertigen')
        self.assertEqual((serie.phase.name, serie.duration_days, serie.source), ('Serie', 10, ProjectStep.AI))
        self.assertTrue(StepDependency.objects.filter(predecessor=steps['Freigabe'], successor=serie).exists())
        self.assertFalse(ProjectStep.objects.filter(pk=steps['Muster bauen'].pk).exists())
        # змінено після пропозиції — відмова
        ctx = self.ctx()
        self.call('propose_project_steps', ctx, project=self.p.code, steps=[{'id': f'#{t.pk}', 'status': 'done'}])
        ProjectStep.objects.filter(pk=t.pk).update(status=ProjectStep.WAITING)
        self.assertEqual(self.apply_all(ctx)['applied'], 0)
        self.assertEqual(ProjectStep.objects.get(pk=t.pk).status, ProjectStep.WAITING)
        # базовий план і шаблон
        ctx = self.ctx()
        self.call('propose_project_plan', ctx, project=self.p.code, baseline=True, save_template='5G Antenne')
        self.apply_all(ctx)
        self.p.refresh_from_db()
        self.assertIsNotNone(self.p.baseline_at)
        from projects.models import ProjectTemplate
        self.assertTrue(ProjectTemplate.objects.filter(name='5G Antenne').exists())

    def test_import_excel_json_and_copy(self):
        self.make_plan()
        xlsx = export.xlsx(self.p, 'de')
        phases = exchange.parse_xlsx(xlsx)
        self.assertEqual([s['title'] for ph in phases for s in ph['steps']],
                         ['Muster bauen', 'Muster testen', 'Freigabe'])
        self.assertEqual(phases[1]['steps'][0]['kind'], 'milestone')
        data = exchange.plan_json(self.p)
        self.assertEqual(data['format'], exchange.FORMAT)
        other = Project.objects.create(name='Antenne 6G', owner=self.user)
        start = self.today + timedelta(days=30)
        ctx = self.ctx()
        self.call('propose_project_plan', ctx, project=other.code, copy_from=self.p.code, start=start.isoformat())
        self.apply_all(ctx)
        copied = list(ProjectStep.objects.filter(project=other).order_by('order'))
        self.assertEqual([s.title for s in copied], ['Muster bauen', 'Muster testen', 'Freigabe'])
        self.assertEqual(min(s.start for s in copied if s.start), start)         # зсунуто до нового старту
        # файл .xlsx через ref upload:
        from agent import files
        third = Project.objects.create(name='Antenne 7G', owner=self.user)
        up = files.save(self.user, 'plan.xlsx', xlsx)
        ctx = self.ctx()
        self.call('propose_project_plan', ctx, project=third.code, file=f'upload:{up.pk}')
        self.apply_all(ctx)
        self.assertEqual(ProjectStep.objects.filter(project=third).count(), 3)
        self.refused('propose_project_plan', project=Project.objects.create(name='X').code,
                     phases=[{'name': 'A', 'steps': [{'title': 'a', 'after': [5]}]}])

    def test_export_pdf_png_json_and_send_draft(self):
        self.make_plan()
        out = self.call('export_project', project=self.p.code, format='pdf', lang='de')
        self.assertIn(f'pjexport:{self.p.pk}:plan:de:pdf', out)
        name, data, ctype = exchange.export_file(self.p, 'plan', 'de', 'pdf')
        self.assertTrue(data.startswith(b'%PDF'))
        png = exchange.export_file(self.p, 'plan', 'en', 'png')[1]
        self.assertTrue(png.startswith(b'\x89PNG'))
        js = self.call('export_project', project=self.p.code, format='json')
        self.assertIn('minerva-project-plan', js)
        from agent import files
        self.assertTrue(files.open_file(self.user, f'pjexport:{self.p.pk}:plan:uk:xlsx')[1].startswith(b'PK'))
        nobody = self.person('nobody', 'sales')
        with self.assertRaises(files.FileError):
            files.open_file(nobody, f'pjexport:{self.p.pk}:plan:de:pdf')
        self.mailbox(self.user, 'slava@sevskiy.de')
        self.p.participants.create(email='buyer@acme.example', role='customer')
        ctx = self.ctx()
        self.call('propose_project_send', ctx, project=self.p.code, formats=['pdf', 'xlsx'], lang='de')
        self.assertFalse(EmailDraft.objects.exists())
        self.apply_all(ctx)
        draft = EmailDraft.objects.get()
        self.assertEqual(draft.to_emails, ['buyer@acme.example'])
        self.assertEqual(len(draft.attachments), 2)
        self.assertEqual(self.last(ctx).result_url, f'/email/compose/?draft={draft.pk}')


class RisksStatusPartiesTests(Base):
    def test_risks_status_parties(self):
        steps = self.make_plan()
        ctx = self.ctx()
        self.call('propose_project_risks', ctx, project=self.p.code, risks=[
            {'title': 'Lieferzeit Stecker', 'category': 'supply', 'probability': 3, 'impact': 3,
             'steps': [f'#{steps["Muster bauen"].pk}'], 'mitigation': 'Zweitlieferant'}])
        self.apply_all(ctx)
        r = ProjectRisk.objects.get(project=self.p, title='Lieferzeit Stecker')
        self.assertEqual((r.score, r.source, r.mitigation), (9, ProjectRisk.AI, 'Zweitlieferant'))
        self.assertIn(f'#{r.pk}', self.call('get_project', project=self.p.code))
        ctx = self.ctx()
        self.call('propose_project_risks', ctx, project=self.p.code, risks=[{'id': f'#{r.pk}', 'status': 'closed'}])
        self.apply_all(ctx)
        r.refresh_from_db()
        self.assertEqual((r.status, r.title), (ProjectRisk.CLOSED, 'Lieferzeit Stecker'))
        rule = ProjectRisk.objects.create(project=self.p, title='Prognose > Termin', source=ProjectRisk.RULE,
                                          rule_key='due')
        self.refused('propose_project_risks', project=self.p.code, delete=[f'#{rule.pk}'])
        ctx = self.ctx()
        self.call('propose_project_status', ctx, project=self.p.code, health='at_risk', text='Stecker verspätet')
        self.apply_all(ctx)
        u = ProjectUpdate.objects.get(project=self.p)
        self.assertEqual((u.health, u.ai_draft, u.author), ('at_risk', True, self.user))
        ctx = self.ctx()
        self.call('propose_project_parties', ctx, project=self.p.code, parties=[
            {'name': 'JLCPCB', 'role': 'manufacturer', 'what': 'PCBA', 'delivers_to': 'Wir'},
            {'name': 'Wir', 'role': 'we'}])
        self.apply_all(ctx)
        jlc = ProjectParty.objects.get(project=self.p, name='JLCPCB')
        self.assertEqual(jlc.delivers_to.name, 'Wir')


class RestTests(Base):
    def setUp(self):
        super().setUp()
        self.key = APIKey.objects.create(name='Agent', scopes=['agent:read', 'agent:write'], agent_user=self.user,
                                         owner=self.user, private=True)

    def api(self, path, method='get', data=None, key=None):
        auth = {'HTTP_AUTHORIZATION': f'Token {(key or self.key).key}'}
        if method == 'post':
            return self.client.post(path, json.dumps(data or {}), content_type='application/json', **auth)
        return self.client.get(path, data or {}, **auth)

    def test_list_detail_plan_export_and_bridge(self):
        self.make_plan()
        j = self.api('/api/v1/projects/').json()
        self.assertEqual(j['results'][0]['code'], self.p.code)
        d = self.api(f'/api/v1/projects/{self.p.code}/').json()
        self.assertEqual(d['customer']['name'], 'ACME GmbH')
        self.assertEqual(d['plan'][0]['steps'][0]['title'], 'Muster bauen')
        self.assertEqual(self.api(f'/api/v1/projects/{self.p.code}/plan/').json()['format'], exchange.FORMAT)
        r = self.api(f'/api/v1/projects/{self.p.code}/export/', data={'fmt': 'pdf', 'lang': 'en'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['X-Minerva-Content-Type'], 'application/pdf')
        form = self.api('/api/v1/projects/form/').json()
        self.assertTrue(form['templates'] and form['templates'][0]['plan'])
        self.assertIn('on_track', [x['key'] for x in form['health']])
        r = self.api('/api/v1/agent/tools/propose_project_status/', 'post',
                     {'project': self.p.code, 'health': 'on_track', 'text': 'läuft'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(AgentProposal.objects.filter(kind=AgentProposal.PROJECT, data__action='status').exists())
        self.assertEqual(self.api('/api/v1/projects/P-1999-999/').status_code, 404)


class LongTextTests(Base):
    """Довгі тексти агента після ✓ уміщаються в поля бази: «…» обрізання — у межах max_length (завдання 36 на
    робочій базі: наступна дія 255 + «…» = 256 → PostgreSQL «value too long» → 500; SQLite довжину не перевіряє)."""

    def assert_fits(self, objs):
        from django.db import models
        for obj in objs:
            obj.refresh_from_db()
            for f in obj._meta.concrete_fields:
                if isinstance(f, models.CharField) and f.max_length:
                    value = getattr(obj, f.attname) or ''
                    self.assertLessEqual(len(value), f.max_length, f'{type(obj).__name__}.{f.name}')

    def test_long_values_fit_fields(self):
        long = ' '.join(['Schweizer Bauteilersatz GNSS-LED Freigabe'] * 20)
        steps = self.make_plan()
        phase = ProjectPhase.objects.filter(project=self.p).first()
        ctx = self.ctx()
        self.call('propose_project', ctx, project=self.p.code, name=long, next_action=long, evidence='Kunde')
        self.call('propose_project_steps', ctx, project=self.p.code,
                  phases=[{'id': f'#{phase.pk}', 'name': long, 'gate': long}, {'name': 'Neu ' + long, 'gate': long}],
                  steps=[{'id': f'#{steps["Muster bauen"].pk}', 'title': long},
                         {'title': 'Neu ' + long, 'phase': 'Neu ' + long, 'duration': 2}])
        self.call('propose_project_risks', ctx, project=self.p.code,
                  risks=[{'title': long, 'probability': 2, 'impact': 2}])
        self.call('propose_project_status', ctx, project=self.p.code, health='at_risk', text=long)
        out = self.apply_all(ctx)
        self.assertEqual(out, {'applied': 4, 'failed': []})
        self.p.refresh_from_db()
        self.assertEqual(len(self.p.next_action), 255)
        self.assertTrue(self.p.next_action.endswith('…'))
        self.assert_fits([self.p, *ProjectPhase.objects.filter(project=self.p),
                          *ProjectStep.objects.filter(project=self.p), *ProjectRisk.objects.filter(project=self.p),
                          *ctx.task.proposals.all()])

    def test_one_line_limit(self):
        self.assertEqual(toolsets.one_line('abc', 3), 'abc')
        self.assertEqual(toolsets.one_line('abcd', 3), 'ab…')
        self.assertLessEqual(len(toolsets.one_line('x ' * 500, 255)), 255)
        self.assertEqual(len(toolsets.one_line('x' * 500, 255)), 255)

    def test_old_proposal_too_long_applies(self):
        """Пропозиція, збережена старим кодом (255 + «…» = 256), застосовується — обрізається при ✓."""
        ctx = self.ctx()
        self.call('propose_project', ctx, project=self.p.code, next_action='Warten', evidence='Kunde')
        prop = self.last(ctx)
        data = dict(prop.data)
        data['fields'] = {**data['fields'], 'next_action': 'x' * 255 + '…', 'name': 'N' * 201}
        prop.data = data
        prop.save(update_fields=['data'])
        out = self.apply_all(ctx)
        self.assertEqual(out, {'applied': 1, 'failed': []})
        self.p.refresh_from_db()
        self.assertEqual((len(self.p.next_action), len(self.p.name)), (255, 200))
        self.assertTrue(self.p.next_action.endswith('…'))

    def test_database_error_is_a_message_not_500(self):
        from unittest import mock

        from django.db import DataError
        from django.urls import reverse
        ctx = self.ctx()
        self.call('propose_project_status', ctx, project=self.p.code, health='on_track', text='läuft')
        prop = self.last(ctx)
        self.client.force_login(self.user)
        url = reverse('admin:agent_agenttask_review', args=[ctx.task.pk])
        with mock.patch('agent.decide.apply_one', side_effect=DataError('value too long for type character varying(255)')), \
                self.assertLogs('agent.decide', 'ERROR'):
            r = self.client.post(url, {'action': 'apply', 'ids': [prop.pk]}, follow=True)
        self.assertEqual(r.status_code, 200)
        prop.refresh_from_db()
        self.assertEqual(prop.status, AgentProposal.FAILED)
        self.assertIn('база даних не прийняла зміну', prop.error)
        self.assertTrue(any('база даних не прийняла зміну' in str(m) for m in r.context['messages']))
