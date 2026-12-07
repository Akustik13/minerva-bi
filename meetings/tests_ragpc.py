"""«🖥 Відкрити на RAG-ПК» — сторінка наради на RAG-ПК (стан, тека, файли, помилка; без тексту наради):
meetings/services.issue_view_ticket / redeem_view, meetings/admin.py ragpc_view, POST /api/v1/meetings/view/.

    python manage.py test meetings.tests_ragpc --settings=tabele.settings_test

Кнопка — лише власнику й лише коли запис уже був на RAG-ПК (bench_session); POST → 302 на вікно запису з
#minerva-view=<квиток>; квиток діє раз і недовго, обмінює його лише ключ RAG-ПК (meetings:write); у відповіді —
номер, uid, сесія, назва, без розшифровки.
"""
from django.contrib.auth.models import User
from django.urls import reverse

from api import key_insight, log_analysis
from api.models import APIKey
from api.tests_meetings import MeetingsAPIBase
from core.shared_cache import cache as shared
from meetings import services
from meetings.models import Meeting, MeetingSettings

BENCH = "https://192.168.2.68:8791/#minerva-view="


class RagPcViewTests(MeetingsAPIBase):
    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})

    def url(self, m):
        return reverse("admin:meetings_meeting_ragpc", args=[m.pk])

    def page(self, m):
        return self.client.get(reverse("admin:meetings_meeting_page", args=[m.pk]))

    def test_button_only_once_the_recording_was_on_the_rag_pc(self):
        self.client.force_login(self.owner)
        ready = self.meeting()
        self.assertNotContains(self.page(ready), "🖥 Відкрити на RAG-ПК")      # ще не записували
        m, _ = self.processed()
        r = self.page(m)
        self.assertContains(r, "🖥 Відкрити на RAG-ПК")
        self.assertContains(r, f'action="{self.url(m)}" target="_blank"')
        self.assertTrue(Meeting.objects.get(pk=m.pk).bench_session)

    def test_post_opens_the_rag_pc_page_with_a_ticket(self):
        m, _ = self.processed()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url(m)).status_code, 405)
        r = self.client.post(self.url(m))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(BENCH), r["Location"])
        self.assertEqual(r["Referrer-Policy"], "no-referrer")
        ticket = r["Location"].split("#minerva-view=", 1)[1]
        data = self.post("view/", {"ticket": ticket})
        self.assertEqual(data.status_code, 200, data.content)
        got = data.json()["meeting"]
        self.assertEqual((got["id"], got["uid"], got["session"], got["title"], got["status"]),
                         (m.pk, str(m.uid), m.bench_session, m.title, m.status))
        self.assertTrue(got["return_url"].endswith(f"/admin/meetings/meeting/{m.pk}/page/"), got["return_url"])
        self.assertNotIn("segments", data.content.decode())
        self.assertNotIn("push_token", data.json())
        self.assertError(self.post("view/", {"ticket": ticket}), 404, "ticket_invalid")    # лише раз

    def test_only_the_owner(self):
        m, _ = self.processed()
        boss = User.objects.create_superuser("boss", "boss@sevskiy.example", "p")
        self.client.force_login(boss)
        self.assertEqual(self.client.post(self.url(m)).status_code, 404)

    def test_refused_while_disabled_or_never_recorded(self):
        m = self.meeting()
        self.client.force_login(self.owner)
        r = self.client.post(self.url(m))
        self.assertRedirects(r, reverse("admin:meetings_meeting_page", args=[m.pk]), fetch_redirect_response=False)
        with self.assertRaises(services.MeetingError):
            services.issue_view_ticket(self.owner, m)
        m, _ = self.processed()
        MeetingSettings.objects.filter(pk=1).update(enabled=False)
        with self.assertRaisesMessage(services.MeetingError, services.DISABLED_TEXT):
            services.issue_view_ticket(self.owner, Meeting.objects.get(pk=m.pk))

    def test_expired_bad_and_foreign_key(self):
        m, _ = self.processed()
        ticket = services.issue_view_ticket(self.owner, m)
        shared.delete(services.VIEW_KEY.format(services._sha(ticket)))
        self.assertError(self.post("view/", {"ticket": ticket}), 410, "ticket_expired")
        self.assertError(self.post("view/", {"ticket": "nope"}), 404, "ticket_invalid")
        shop_less = APIKey.objects.create(name="інший", scopes=["orders:read"])
        ticket = services.issue_view_ticket(self.owner, m)
        r = self.post("view/", {"ticket": ticket}, client=self.client_for(shop_less))
        self.assertEqual(r.status_code, 403, r.content)
        self.assertEqual(self.post("view/", {"ticket": ticket}).status_code, 200)      # той самий квиток — ще діє

    def test_session_is_the_current_one(self):
        m, _ = self.processed()
        ticket = services.issue_view_ticket(self.owner, m)
        Meeting.objects.filter(pk=m.pk).update(bench_session="20261207-101010-abcd")      # записали заново
        self.assertEqual(self.post("view/", {"ticket": ticket}).json()["meeting"]["session"], "20261207-101010-abcd")

    def test_documented_for_keys_and_log(self):
        self.assertIn("MeetingViewRedeemView", key_insight.MEETING_VIEWS)
        self.assertIn("MeetingViewRedeemView.post", key_insight.SUMMARIES)
        self.assertIn("MeetingViewRedeemView.post", log_analysis.PHRASES)
