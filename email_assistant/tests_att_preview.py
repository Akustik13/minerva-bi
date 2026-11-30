"""👁 Швидкий перегляд вкладень листа, що пишеться (/email/att-preview/<ref>/, static/admin/js/mv_attview.js):
документ Minerva / файл чернетки — з тими самими правами, що й під час надсилання; чужа чернетка й файл поза
папкою замовлення — не віддаються.

python manage.py test email_assistant.tests_att_preview --settings=tabele.settings_test
"""
import io
import os
from urllib.parse import quote

from email_assistant import attachments
from email_assistant.models import EmailDraft
from email_assistant.tests_drafts import Base


def _docx():
    import docx
    d = docx.Document()
    d.add_paragraph('Proforma PI-HR-031')
    t = d.add_table(rows=1, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = 'TM270402-04H', '50'
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


PDF = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n'


class AttPreviewTests(Base):
    def url(self, ref, **q):
        return f'/email/att-preview/{quote(ref, safe="")}/' + ('?' + '&'.join(f'{k}={v}' for k, v in q.items()) if q else '')

    def draft(self, account, *items):
        return EmailDraft.objects.create(account=account, subject='S', to_emails=['a@b.c'], body='B',
                                         attachments=list(items))

    def test_draft_files_are_shown(self):
        d = self.draft(self.account, attachments.store_file('PI-HR-031.docx', _docx()),
                       attachments.store_file('Rechnung.pdf', PDF, 'application/pdf'))
        page = self.client.get(self.url(f'draft:{d.pk}:0', embed=1))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page['X-Frame-Options'], 'SAMEORIGIN')                 # вікно на сторінці листа
        self.assertContains(page, 'TM270402-04H')                               # Word — текстом і таблицею
        raw = self.client.get(self.url(f'draft:{d.pk}:1', raw=1))
        self.assertEqual(raw['Content-Type'], 'application/pdf')
        self.assertEqual(raw.content, PDF)
        dl = self.client.get(self.url(f'draft:{d.pk}:0', download=1))
        self.assertIn('attachment', dl['Content-Disposition'])

    def test_foreign_draft_and_unknown_refs_are_not_served(self):
        theirs = self.draft(self.other_account, attachments.store_file('secret.docx', _docx()))
        page = self.client.get(self.url(f'draft:{theirs.pk}:0', embed=1))
        self.assertContains(page, 'Файл не знайдено або немає права його бачити.')
        self.assertNotContains(page, 'TM270402-04H')
        raw = self.client.get(self.url(f'draft:{theirs.pk}:0', raw=1))
        self.assertNotEqual(raw.content, _docx())
        self.assertContains(self.client.get(self.url('nonsense', embed=1)), 'Файл не знайдено')

    def test_order_file_stays_in_order_folder(self):
        from sales.models import SalesOrder
        order = SalesOrder.objects.create(source='digikey', order_number='102497269')
        folder = attachments.order_dir(order)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'Invoice_102497269.pdf'), 'wb') as fh:
            fh.write(PDF)
        with open(os.path.join(self.media, 'secret.txt'), 'w') as fh:
            fh.write('top secret')
        raw = self.client.get(self.url(f'order:{order.pk}:Invoice_102497269.pdf', raw=1))
        self.assertEqual(raw.content, PDF)
        page = self.client.get(self.url(f'order:{order.pk}:../../../secret.txt', embed=1))
        self.assertNotContains(page, 'top secret')

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url('draft:1:0')).status_code, 302)

    def test_compose_chips_have_preview(self):
        d = self.draft(self.account, attachments.store_file('PI-HR-031.docx', _docx()))
        page = self.client.get(f'/email/compose/?draft={d.pk}').content.decode()
        self.assertIn(f'class="mvav-eye" data-ref="draft:{d.pk}:0" data-name="PI-HR-031.docx"', page)
        self.assertIn('/static/admin/js/mv_attview.js', page)                  # скрипт — у base_site
