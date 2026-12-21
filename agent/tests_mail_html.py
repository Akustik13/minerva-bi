"""propose_email з HTML / Markdown: очищення за білим списком, стандартний стиль таблиць, text/plain з HTML,
multipart/alternative, сторінка перевірки з редактором. Лише body — як раніше.

python manage.py test agent.tests_mail_html --settings=tabele.settings_test
"""
import email
import email.policy
import json
from unittest import mock

from django.test import SimpleTestCase

from agent import decide, tools
from agent.models import AgentProposal
from agent.tests_tasks import Base
from email_assistant import mail_html
from email_assistant.models import EmailAccount, EmailDraft, ScheduledEmail

COLS = ['Магазин', 'Замовлення', 'Клієнт', 'Країна', 'Товар', 'К-сть', 'Термін', 'Примітка', 'Статус']


def big_table(styled=True):
    head = ''.join(f'<th>{c}</th>' for c in COLS)
    rows = ''.join('<tr>' + ''.join(f'<td>r{r}c{c}</td>' for c in range(9)) + '</tr>' for r in range(8))
    style = ' style="border-collapse:collapse;border:2px solid #123456"' if styled else ''
    return f'<table{style}><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>'


class SanitizerTests(SimpleTestCase):
    def test_script_handlers_and_unknown_removed(self):
        out = mail_html.clean('<p onclick="x()" style="color:red;position:fixed;background:url(javascript:1)">Hi'
                              '<script>alert(1)</script><iframe src="http://e"></iframe>'
                              '<img src="http://evil/x.png" onerror="y()"><b>bold</b></p>')
        self.assertNotIn('script', out)
        self.assertNotIn('onclick', out)
        self.assertNotIn('iframe', out)
        self.assertNotIn('<img', out)
        self.assertNotIn('onerror', out)
        self.assertNotIn('position', out)
        self.assertNotIn('url', out)
        self.assertIn('color:red', out)
        self.assertIn('<b>bold</b>', out)
        self.assertNotIn('alert', out)

    def test_links_only_http_https_mailto(self):
        out = mail_html.clean('<a href="javascript:alert(1)">a</a><a href="https://x.de/?a=1&b=2">b</a>'
                              '<a href="mailto:a@b.de">c</a><a href="data:text/html,x">d</a><a href="/admin/">e</a>')
        self.assertNotIn('javascript', out)
        self.assertNotIn('data:', out)
        self.assertNotIn('/admin/', out)
        self.assertIn('href="https://x.de/?a=1&amp;b=2"', out)
        self.assertIn('href="mailto:a@b.de"', out)

    def test_style_whitelist(self):
        own = mail_html.parse_style('border:1px solid #000;padding:4px;margin:0;background-color:#fff;color:#111;'
                                    'text-align:center;vertical-align:top;font-weight:bold;font-size:12px;'
                                    'white-space:nowrap;width:50%;position:absolute;display:none;font-family:x;'
                                    'color:expression(alert(1))')
        self.assertEqual(set(own), {'border', 'padding', 'margin', 'background-color', 'color', 'text-align',
                                    'vertical-align', 'font-weight', 'font-size', 'white-space', 'width'})
        self.assertEqual(own['color'], '#111')

    def test_table_8x9_keeps_borders_and_colors(self):
        out = mail_html.clean(big_table(styled=False))
        self.assertEqual(out.count('<tr'), 9)
        self.assertEqual(out.count('<th '), 9)
        self.assertEqual(out.count('<td '), 72)
        self.assertIn('border-collapse:collapse', out)
        self.assertIn('background-color:#1f4e79', out)           # шапка кольором
        self.assertEqual(out.count('background-color:#f2f6fa'), 4 * 9)   # чергування рядків
        self.assertEqual(out.count('border:1px solid #c5ced9'), 1 + 9 + 72)

    def test_author_style_wins_standard_fills_gaps(self):
        out = mail_html.clean('<table><tr><th style="background-color:#ff0000">A</th></tr>'
                              '<tr><td style="border-bottom:1px solid #000">x</td></tr></table>')
        self.assertIn('background-color:#ff0000', out)
        self.assertNotIn('#1f4e79', out)                       # власний колір шапки не перебито
        self.assertIn('color:#ffffff', out)                    # а решта стандартного — на місці
        self.assertNotIn('border:1px solid #c5ced9;padding:6px 10px;vertical-align:top;border-bottom', out)
        self.assertIn('border-bottom:1px solid #000', out)

    def test_malformed_html_is_closed(self):
        out = mail_html.clean('<div><table><tr><td>x</div>')
        self.assertTrue(out.endswith('</div>'))
        self.assertEqual(out.count('<table'), out.count('</table>'))


class TextTests(SimpleTestCase):
    def test_plain_text_from_html(self):
        text = mail_html.to_text(mail_html.clean(
            '<h2>Привіт</h2><p>Рядок<br>два</p><ul><li>один</li><li>два</li></ul>'
            '<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>22</td></tr></table>'
            '<p><a href="https://x.de/p">сайт</a></p>'))
        self.assertIn('Привіт', text)
        self.assertIn('Рядок\nдва', text)
        self.assertIn('- один\n- два', text)
        self.assertIn('A | B', text)
        self.assertIn('1 | 22', text)
        self.assertIn('сайт (https://x.de/p)', text)
        self.assertNotIn('<', text)

    def test_markdown(self):
        html = mail_html.from_markdown('# Звіт\n\nТекст **жирний** і *курсив* <script>x</script>\n\n'
                                       '| Магазин | К-сть |\n|:--|--:|\n| DigiKey | 4 |\n| Mouser | 2 |\n\n'
                                       '- один\n- два\n\n1. перший\n2. другий\n\n[сайт](https://x.de)')
        self.assertIn('<h1', html)
        self.assertIn('<strong>жирний</strong>', html)
        self.assertIn('<em>курсив</em>', html)
        self.assertNotIn('<script', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertEqual(html.count('<tr'), 3)
        self.assertIn('text-align:right', html)
        self.assertIn('<ul>', html)
        self.assertIn('<ol>', html)
        self.assertIn('href="https://x.de"', html)
        self.assertIn('background-color:#1f4e79', html)

    def test_prepare_modes(self):
        self.assertEqual(mail_html.prepare('  Просто текст  ', '', ''), ('Просто текст', ''))
        self.assertEqual(mail_html.prepare('<b>x</b> як текст', '', 'text'), ('<b>x</b> як текст', ''))
        text, html = mail_html.prepare('', '<p>Привіт</p>', '')
        self.assertEqual((text, html), ('Привіт', '<p>Привіт</p>'))
        text, html = mail_html.prepare('<p>Hi</p>', '', 'html')
        self.assertEqual(text, 'Hi')
        text, html = mail_html.prepare('**Hi**', '', 'markdown')
        self.assertEqual((text, html), ('Hi', '<p><strong>Hi</strong></p>'))
        with self.assertRaises(ValueError):
            mail_html.prepare('x', '', 'rtf')


class ProposeHtmlTests(Base):
    def setUp(self):
        super().setUp()
        self.account = EmailAccount.objects.create(user=self.user, email_address='slava@sevskiy.de',
                                                   imap_username='x', imap_password='x', smtp_username='x',
                                                   smtp_password='x')
        self.client.force_login(self.user)

    def propose(self, **args):
        task = self.task('Напиши на anna@kunde.de пам’ятку')
        out, err = tools.run(tools.Context(task), 'propose_email',
                             {'to': ['anna@kunde.de'], 'subject': 'Пам’ятка', **args})
        return task, out, err

    def test_body_only_is_unchanged(self):
        task, out, err = self.propose(body='Привіт,\nтекст')
        self.assertFalse(err, out)
        p = task.proposals.get()
        self.assertEqual(p.mail_body, 'Привіт,\nтекст')
        self.assertNotIn('body_html', p.data)
        self.assertNotIn('форматований', out)
        self.assertEqual(decide.mail(p, self.user), '')
        self.assertEqual(EmailDraft.objects.get().body_html, '')

    def test_needs_some_body(self):
        _t, out, err = self.propose()
        self.assertTrue(err)
        _t, out, err = self.propose(body='x', format='rtf')
        self.assertTrue(err)
        self.assertIn('format', out)

    def test_table_saved_to_draft_with_text_part(self):
        task, out, err = self.propose(body_html=big_table(styled=False))
        self.assertFalse(err, out)
        self.assertIn('форматований', out)
        p = task.proposals.get()
        self.assertIn('background-color:#1f4e79', p.data['body_html'])
        self.assertIn('Магазин | Замовлення', p.mail_body)
        self.assertEqual(decide.mail(p, self.user), '')
        draft = EmailDraft.objects.get()
        self.assertEqual(draft.body_html.count('<td'), 72)
        self.assertIn('border:1px solid', draft.body_html)
        self.assertIn('r7c8', draft.body)
        page = self.client.get(f'/email/compose/?draft={draft.pk}').content.decode()
        self.assertIn('background-color:#1f4e79', page)                    # редактор «Написати» показує таблицю

    def test_script_and_onclick_stripped_letter_created(self):
        task, out, err = self.propose(body_html='<p onclick="evil()">Привіт<script>alert(1)</script></p>'
                                                + big_table())
        self.assertFalse(err, out)
        p = task.proposals.get()
        self.assertNotIn('script', p.data['body_html'])
        self.assertNotIn('onclick', p.data['body_html'])
        self.assertIn('Привіт', p.mail_body)

    def test_only_script_is_empty_letter(self):
        _t, out, err = self.propose(body_html='<script>alert(1)</script>')
        self.assertTrue(err)

    def test_markdown_format(self):
        task, out, err = self.propose(body='| A | B |\n|---|---|\n| 1 | 2 |', format='markdown')
        self.assertFalse(err, out)
        p = task.proposals.get()
        self.assertIn('<table', p.data['body_html'])
        self.assertIn('A | B', p.mail_body)

    def test_scheduled_and_both_mime_parts(self):
        from email_assistant.smtp_client import SMTPClient
        task, _out, _err = self.propose(body_html='<p>Привіт</p>' + big_table())
        p = task.proposals.get()
        self.assertEqual(decide.mail(p, self.user, send=True), '')
        sched = ScheduledEmail.objects.get()
        self.assertTrue(sched.body_html)
        sent = {}

        class Conn:
            def login(self, *a):
                pass

            def sendmail(self, frm, to, data):
                sent['data'] = data

            def quit(self):
                pass

        with mock.patch.object(SMTPClient, '_open', return_value=Conn()), \
                mock.patch('email_assistant.imap_client.IMAPClient', side_effect=OSError('no imap')):
            r = SMTPClient(self.account).send(sched.to_emails, sched.subject, sched.body, body_html=sched.body_html)
        self.assertTrue(r['ok'], r)
        msg = email.message_from_bytes(sent['data'], policy=email.policy.default)
        self.assertEqual(msg.get_content_type(), 'multipart/alternative')
        kinds = [part.get_content_type() for part in msg.iter_parts()]
        self.assertEqual(kinds, ['text/plain', 'text/html'])
        parts = {part.get_content_type(): part.get_payload(decode=True).decode() for part in msg.iter_parts()}
        self.assertIn('r7c8', parts['text/plain'])
        self.assertIn('background-color:#1f4e79', parts['text/html'])

    def test_review_page_editor_and_edit(self):
        task, _out, _err = self.propose(body_html='<p>Привіт</p>' + big_table())
        p = task.proposals.get()
        url = f'/admin/agent/agenttask/{task.pk}/review/'
        page = self.client.get(url).content.decode()
        self.assertIn('contenteditable="true"', page)
        self.assertIn('name="body_html"', page)
        self.assertNotIn('<textarea name="body"', page)
        self.assertIn('background-color:#1f4e79', page)
        r = self.client.post(url, {'action': 'mail_draft', 'pid': p.pk, 'to': 'anna@kunde.de',
                                   'subject': 'Пам’ятка', 'cc': '',
                                   'body_html': '<p onclick="x()">Виправлено<script>1</script></p><table><tr><td>z</td></tr></table>'})
        self.assertEqual(r.status_code, 302)
        draft = EmailDraft.objects.get()
        self.assertIn('Виправлено', draft.body_html)
        self.assertNotIn('onclick', draft.body_html)
        self.assertNotIn('script', draft.body_html)
        self.assertIn('Виправлено', draft.body)
        p.refresh_from_db()
        self.assertIn('Виправлено', p.data['body_html'])

    def test_plain_letter_keeps_textarea(self):
        task, _out, _err = self.propose(body='Привіт')
        page = self.client.get(f'/admin/agent/agenttask/{task.pk}/review/').content.decode()
        self.assertIn('<textarea name="body"', page)
        self.assertNotIn('contenteditable="true"', page)

    def test_rewrite_keeps_html(self):
        from agent import mail_edit
        task, _out, _err = self.propose(body_html='<p>Hallo</p>' + big_table())
        p = task.proposals.get()
        answer = json.dumps({'subject': 'Memo', 'body': '<p onclick="x()">Hello</p><table><tr><td>1</td></tr></table>'})
        with mock.patch('email_assistant.ai_helper._call_ai_direct', return_value=answer) as call:
            self.assertEqual(mail_edit.rewrite(p, self.user, change='англійською', body_html=p.data['body_html']), '')
        self.assertIn('HTML', call.call_args.args[0])
        p.refresh_from_db()
        self.assertIn('<table', p.data['body_html'])
        self.assertNotIn('onclick', p.data['body_html'])
        self.assertIn('Hello', p.mail_body)

    def test_mcp_schema(self):
        from agent import tools_mail
        props = tools_mail.PROPOSE_EMAIL['input_schema']['properties']
        for k in ('body', 'body_html', 'format'):
            self.assertIn(k, props)
        self.assertEqual(tools_mail.PROPOSE_EMAIL['input_schema']['required'], ['subject'])
