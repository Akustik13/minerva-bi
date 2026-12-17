"""🤖 Лічильники агента в меню й «📌 Мій дашборд» (agent/badges.py): лише свої, нове пульсує, доки не відкриєте.

python manage.py test agent.tests_badges --settings=tabele.settings_test
"""
import datetime

from django.contrib.auth.models import User
from django.utils import timezone

from agent import badges
from agent.models import AgentProposal, AgentRun, AgentSchedule, AgentTask
from agent.tests import Base
from email_assistant.models import EmailDraft, ScheduledEmail


class BadgeBase(Base):
    def task(self, status, *, owner=None, finished=None, **kw):
        return AgentTask.objects.create(owner=owner or self.user, title='Вага з даташитів', instruction='x',
                                        status=status, finished_at=finished, **kw)

    def agent_run(self, status, **kw):
        rule = getattr(self, '_rule', None) or self.rule()
        self._rule = rule
        return AgentRun.objects.create(rule=rule, message=self.mail(), status=status, finished_at=timezone.now(), **kw)


class SummaryTests(BadgeBase):
    def test_counts_only_own_and_recent(self):
        now = timezone.now()
        self.task(AgentTask.REVIEW, finished=now)
        self.task(AgentTask.FAILED, finished=now)
        self.task(AgentTask.FAILED, finished=now - datetime.timedelta(days=badges.FAILED_DAYS + 1))   # давно
        self.task(AgentTask.RUNNING)
        self.task(AgentTask.DONE, finished=now)
        other = User.objects.create_superuser('kolega', 'k@x.y', 'p')
        self.task(AgentTask.REVIEW, owner=other, finished=now)
        s = badges.summary(self.user)['tasks']
        self.assertEqual((s['n'], s['review'], s['failed'], s['running'], s['sev']), (2, 1, 1, 1, 'warn'))
        self.assertIn('чекають перевірки: 1', s['title'])

    def test_new_until_seen_then_again_for_later(self):
        self.task(AgentTask.REVIEW, finished=timezone.now())
        self.assertTrue(badges.summary(self.user)['tasks']['new'])
        badges.mark_seen(self.user, 'tasks')
        self.user.profile.refresh_from_db()
        self.assertFalse(badges.summary(self.user)['tasks']['new'])
        self.task(AgentTask.REVIEW, finished=timezone.now() + datetime.timedelta(seconds=5))
        self.assertTrue(badges.summary(self.user)['tasks']['new'])

    def test_new_proposal_in_mcp_task(self):
        """MCP пише пропозиції в те саме завдання весь день — finished_at порожній, «нове» — за пропозицією."""
        t = self.task(AgentTask.REVIEW)
        badges.mark_seen(self.user, 'tasks', timezone.now() - datetime.timedelta(minutes=1))
        self.user.profile.refresh_from_db()
        AgentProposal.objects.create(task=t, kind=AgentProposal.FIELD, field='weight', new_value='3')
        self.assertTrue(badges.summary(self.user)['tasks']['new'])

    def test_drafts_planned_and_journal(self):
        draft = EmailDraft.objects.create(account=self.account, subject='Re: Lieferschein', body='Danke')
        self.agent_run(AgentRun.DRAFTED, draft=draft)
        self.agent_run(AgentRun.DRAFTED, draft=None)                        # чернетку вже надіслали / видалили
        sched = ScheduledEmail.objects.create(account=self.account, to_emails=['a@b.de'], subject='Re: x', body='y',
                                              scheduled_at=timezone.now())
        self.agent_run(AgentRun.SCHEDULED, scheduled=sched)
        self.agent_run(AgentRun.FAILED)
        s = badges.summary(self.user)
        self.assertEqual((s['drafts']['n'], s['drafts']['planned']), (1, 1))
        self.assertTrue(s['drafts']['new'])
        self.assertEqual((s['journal']['n'], s['journal']['sev']), (1, 'warn'))

    def test_no_rights_nothing(self):
        plain = User.objects.create_user('gost', 'g@x.y', 'p', is_staff=True)
        plain.profile.role = 'readonly'                                  # роль без розділу «агент»
        plain.profile.save()
        plain = User.objects.get(pk=plain.pk)
        self.assertEqual(badges.summary(plain), {})
        self.assertEqual(badges.widget_data(plain), {})

    def test_mark_seen_keeps_other_prefs_and_only_moves_forward(self):
        p = self.user.profile
        p.ui_prefs = {'theme': 'light', 'menu': {'mode': 'full'}}
        p.save()
        later = timezone.now() + datetime.timedelta(hours=1)
        badges.mark_seen(self.user, 'journal', later)
        badges.mark_seen(self.user, 'journal', timezone.now())          # раніше — не відкочує
        p.refresh_from_db()
        self.assertEqual(p.ui_prefs['theme'], 'light')
        self.assertEqual(p.ui_prefs['menu'], {'mode': 'full'})
        self.assertEqual(p.ui_prefs['agent_seen']['journal'], later.isoformat())


class WidgetAndViewTests(BadgeBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_widget_data(self):
        self.task(AgentTask.REVIEW, finished=timezone.now())
        self.agent_run(AgentRun.FAILED)
        AgentSchedule.objects.create(owner=self.user, name='Ранок', instruction='x',
                                     time=datetime.time(8, 0))
        d = self.client.get('/dashboard/api/widget-data/').json()
        self.assertEqual((d['agent_review'], d['agent_errors'], d['agent_schedules']), (1, 1, 1))
        self.assertTrue(d['_new']['agent_review'])
        self.assertTrue(d['_agent'])
        self.assertEqual(d['_href']['agent_errors'], '/admin/agent/agentrun/?status__exact=failed')

    def test_badges_view_and_list_marks_seen(self):
        self.task(AgentTask.REVIEW, finished=timezone.now() - datetime.timedelta(minutes=1))
        items = self.client.get('/agent/badges/').json()['items']
        self.assertEqual(items['/admin/agent/agenttask/']['n'], 1)
        self.assertTrue(items['/admin/agent/agenttask/']['new'])
        self.assertEqual(self.client.get('/admin/agent/agenttask/').status_code, 200)
        items = self.client.get('/agent/badges/').json()['items']
        self.assertFalse(items['/admin/agent/agenttask/']['new'])
        self.assertEqual(items['/admin/agent/agenttask/']['n'], 1)    # число лишається, доки не перевірите

    def test_review_page_marks_only_up_to_this_task(self):
        old = self.task(AgentTask.REVIEW, finished=timezone.now() - datetime.timedelta(minutes=5))
        self.task(AgentTask.REVIEW, finished=timezone.now())
        self.client.get(f'/admin/agent/agenttask/{old.pk}/review/')
        self.assertTrue(badges.summary(User.objects.get(pk=self.user.pk))['tasks']['new'])


class UnreadFilterTests(Base):
    """«● Тільки непрочитані» — на сервері: усі непрочитані, а не лише прочитані рядки поточної сторінки сховано."""

    def test_unread_only_lists_all_unread_and_keeps_filter_in_pages(self):
        from email_assistant.models import EmailMessage
        for i in range(35):
            self.mail(subject=f'Gelesen {i}')
        EmailMessage.objects.filter(account=self.account).update(is_read=True)
        old = self.mail(subject='Ungelesen alt', when=timezone.now() - datetime.timedelta(days=30))
        self.client.force_login(self.user)
        html = self.client.get('/email/?folder=inbox').content.decode()
        self.assertNotIn('Ungelesen alt', html)                         # 30 новіших прочитаних — на першій сторінці
        r = self.client.get('/email/?folder=inbox&unread=1')
        html = r.content.decode()
        self.assertIn('Ungelesen alt', html)
        self.assertNotIn('Gelesen 3', html)
        self.assertTrue(r.context['unread_only'])
        self.assertIn('unread=1', r.context['filter_qs'])
        self.assertIn('id="em-unread-btn"', html)
        self.assertEqual(old.is_read, False)
