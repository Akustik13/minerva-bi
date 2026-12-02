"""❗ Важливо / 📬 запит на прочитання / ⏰ нагадати, якщо немає реакції — у листах, які готує агент (MCP, REST,
завдання агенту): propose_email, propose_rfq_reply, propose_project_send → `send_options` чернетки й запланованого
листа (як галочки «Написати»), галочки на сторінці перевірки, відповідь постачальнику — заголовки листа й ⏰.

python manage.py test agent.tests_mcp_mail_options --settings=tabele.settings_test
"""
import json
from unittest import mock

from agent import tools
from agent.models import AgentProposal, AgentTask
from agent.tests_tasks import Base
from agent import tests_tools_rfq as rfq_tests      # модулем: інакше тести MailTests запустились би ще раз
from api.models import APIKey
from email_assistant.models import EmailAccount, EmailDraft, MailFollowup, ScheduledEmail


class ProposeEmailTests(Base):
    def setUp(self):
        super().setUp()
        EmailAccount.objects.create(user=self.user, email_address='slava@sevskiy.de', imap_username='x',
                                    imap_password='x', smtp_username='x', smtp_password='x')
        self.client.force_login(self.user)

    def propose(self, **args):
        task = self.task('Напиши на anna@kunde.de про строк поставки')
        ctx = tools.Context(task)
        out, err = tools.run(ctx, 'propose_email', {'to': ['anna@kunde.de'], 'subject': 'Lieferzeit',
                                                    'body': 'Hallo Anna,\nLieferung in 2 Wochen.', **args})
        return task, out, err

    def test_options_to_draft_and_scheduled(self):
        task, out, err = self.propose(important=True, read_receipt=True, remind_days=5, remind_until='reply')
        self.assertFalse(err, out)
        self.assertIn('❗ важливо', out)
        self.assertIn('⏰ нагадати через 5 дн., якщо немає відповіді', out)
        p = task.proposals.get(kind=AgentProposal.MAIL)
        self.assertEqual(p.data['send_options'], {'importance': 'important', 'read_receipt': True, 'remind_days': 5,
                                                  'until': 'reply'})
        from agent import decide
        self.assertEqual(decide.mail(p, self.user), '')
        draft = EmailDraft.objects.get()
        self.assertEqual(draft.send_options['remind_days'], 5)
        page = self.client.get(f'/email/compose/?draft={draft.pk}').content.decode()
        self.assertRegex(page, r'name="opt_important" value="1"\s*checked')       # у формі галочки вже стоять
        task2, _out, _err = self.propose(read_receipt=True)
        p2 = task2.proposals.get(kind=AgentProposal.MAIL)
        self.assertEqual(decide.mail(p2, self.user, send=True), '')
        sched = ScheduledEmail.objects.get()
        self.assertEqual((sched.send_options['read_receipt'], sched.send_options['remind_days']), (True, 0))

    def test_no_options_and_bad_values(self):
        task, out, err = self.propose()
        self.assertFalse(err, out)
        self.assertNotIn('send_options', task.proposals.get().data)
        for bad in ({'remind_days': 0.5}, {'remind_days': 99}, {'remind_until': 'never'}):
            _t, out, err = self.propose(**bad)
            self.assertTrue(err, bad)

    def test_review_page_checkboxes_override(self):
        task, _out, _err = self.propose(important=True)
        p = task.proposals.get(kind=AgentProposal.MAIL)
        page = self.client.get(f'/admin/agent/agenttask/{task.pk}/review/').content.decode()
        self.assertIn('name="opt_receipt"', page)
        self.assertRegex(page, r'name="opt_important" value="1"\s*checked')
        r = self.client.post(f'/admin/agent/agenttask/{task.pk}/review/', {
            'action': 'mail_draft', 'pid': p.pk, 'to': 'anna@kunde.de', 'subject': 'Lieferzeit',
            'body': 'Hallo Anna', 'cc': '', 'opts_form': '1', 'opt_receipt': '1', 'opt_remind': '1',
            'remind_days': '7', 'remind_until': 'reaction'})                     # ❗ зняли, 📬 і ⏰ поставили
        self.assertEqual(r.status_code, 302)
        draft = EmailDraft.objects.get()
        self.assertEqual(draft.send_options, {'importance': '', 'read_receipt': True, 'remind_days': 7,
                                              'until': 'reaction'})

    def test_mcp_schema_has_options(self):
        from agent import mcp
        key = APIKey.objects.create(name='C', scopes=['agent:read', 'agent:write'], agent_user=self.user,
                                    owner=self.user, private=True)
        defs = {t['name']: t for t in mcp.tool_defs(self.user, key)}
        props = defs['propose_email']['inputSchema']['properties']
        for k in ('important', 'read_receipt', 'remind_days', 'remind_until'):
            self.assertIn(k, props)


def fake_send(calls):
    def fake(client, to_emails, subject, body_text, **kw):
        calls.append(kw)
        return {'ok': True, 'message_id': f'<opt-{len(calls)}@sevskiy.de>'}
    return fake


class RFQReplyOptionsTests(rfq_tests.RFQBase):
    def setUp(self):                            # листування з JLC — як rfq_tests.MailTests
        super().setUp()
        sent = self.mail(frm='slava@sevskiy.de', to=['mia@jlcpcb.com'], subject=f'[{self.req.code}] PCB',
                         folder='sent', name='Slava')
        thread = sent.thread
        if thread is None:
            from email_assistant.models import EmailThread
            thread = EmailThread.objects.create(account=self.account, subject=sent.subject)
            sent.thread = thread
            sent.save(update_fields=['thread'])
        self.reply_msg = self.mail(frm='mia@jlcpcb.com', name='Mia', subject=f'Re: [{self.req.code}] PCB',
                                   body='Dear Slava,\n100 pcs 1.10 USD', thread=thread, in_reply_to=sent.message_id)
        rfq_tests.R.objects.filter(pk=self.r2.pk).update(thread=thread, sent_message=sent)

    def test_reply_with_importance_receipt_and_reminder(self):
        c = self.ctx()
        out = self.call('propose_rfq_reply', c, request=self.req.code, supplier=self.jlc.name,
                        body='Dear Mia,\nplease confirm ENIG by Friday.', reply_to_id=self.reply_msg.pk,
                        important=True, read_receipt=True, remind_days=3)
        self.assertIn('📬 запит на прочитання', out)
        calls = []
        with mock.patch('email_assistant.smtp_client.SMTPClient.send', fake_send(calls)):
            p, _res = self.apply_last(c)
        self.assertEqual(p.status, AgentProposal.APPLIED, p.error)
        self.assertEqual((calls[0]['importance'], calls[0]['read_receipt']), ('important', True))
        f = MailFollowup.objects.get()
        self.assertTrue(f.read_receipt)
        self.assertIsNotNone(f.remind_at)
        self.assertEqual(f.recipients, ['mia@jlcpcb.com'])


class ProjectSendOptionsTests(Base):
    def test_project_plan_mail_draft_with_options(self):
        from datetime import timedelta

        from django.utils import timezone

        from projects import exchange
        from projects.models import Project
        EmailAccount.objects.create(user=self.user, email_address='slava@sevskiy.de', imap_username='x',
                                    imap_password='x', smtp_username='x', smtp_password='x')
        p = Project.objects.create(name='Antenne', owner=self.user, start_date=timezone.localdate(),
                                   due_date=timezone.localdate() + timedelta(days=30))
        exchange.apply_import(p, exchange.parse_json({'phases': [{'name': 'A', 'steps': [{'title': 'x'}]}]}),
                              None, self.user)
        task = AgentTask.objects.create(owner=self.user, title='t', instruction='t')
        ctx = tools.Context(task)
        out, err = tools.run(ctx, 'propose_project_send', {'project': p.code, 'formats': ['xlsx'],
                                                           'important': True, 'remind_days': 2})
        self.assertFalse(err, out)
        from agent import decide
        res = decide.apply_selected(task, list(task.proposals.values_list('pk', flat=True)), self.user)
        self.assertEqual(res['applied'], 1, res)
        draft = EmailDraft.objects.get()
        self.assertEqual((draft.send_options['importance'], draft.send_options['remind_days']), ('important', 2))
        self.assertEqual(json.loads(json.dumps(draft.send_options))['until'], 'reaction')
