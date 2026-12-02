"""🔎 Хто що шукав на сайті (ShopSearchEvent, shop/search_stats.py): покупець з кабінету (X-Customer-Session) —
поіменно, гість — анонімний відбиток дня (X-Visitor), мова; статистика, список пошуків, колонка «Хто шукав», блок
«🔎 Що шукав» у картці покупця.

python manage.py test shop.tests_search_who --settings=tabele.settings_test
"""
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import APIKey
from config.models import SystemSettings

from . import accounts, search_assist, search_stats
from .models import Shop, ShopCustomer, ShopSearchEvent, ShopSearchQuery

URL = "/api/v1/shop/search/assist/"


class SearchWhoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.shop = Shop.objects.create(name="Web", slug="webshop", search_assist=Shop.SEARCH_RULES,
                                        accounts_enabled=True)
        key = APIKey.objects.create(name="site", shop=self.shop, scopes=["products:read"])
        self.c = APIClient()
        self.c.credentials(HTTP_AUTHORIZATION=f"Token {key.key}")
        self.buyer = ShopCustomer.objects.create(shop=self.shop, email="einkauf@firma.de", company="Firma GmbH",
                                                 email_verified_at=timezone.now(), is_active=True)
        self.raw, _s = accounts.start_session(self.buyer)

    def search(self, q, n="0", **headers):
        r = self.c.get(URL, {"q": q, "n": n, "lang": "de"}, **headers)
        self.assertEqual(r.status_code, 200, r.content)

    def test_customer_guest_and_counts(self):
        self.search("antenne 868", "3", HTTP_X_CUSTOMER_SESSION=self.raw, HTTP_X_VISITOR="ab" * 16)
        self.search("ft220403", "0", HTTP_X_VISITOR="cd" * 16)
        self.search("ft220403", "0", HTTP_X_VISITOR="cd" * 16)
        self.search("kabel", "2", HTTP_X_CUSTOMER_SESSION="kaputt", HTTP_X_VISITOR="nicht-hex")
        ev = list(ShopSearchEvent.objects.order_by("pk"))
        self.assertEqual(len(ev), 4)
        self.assertEqual((ev[0].customer, ev[0].visitor, ev[0].lang), (self.buyer, "", "de"))   # покупець — без відбитку
        self.assertEqual((ev[1].customer, ev[1].visitor), (None, "cd" * 8))
        self.assertEqual((ev[3].customer, ev[3].visitor), (None, ""))                         # чуже — нікого
        self.assertEqual(ShopSearchQuery.objects.get(query="ft220403").searches, 2)           # лічильники — як були
        st = search_stats.stats(self.shop, 30)
        self.assertEqual((st["total"], st["zero"], st["logged"], st["accounts"], st["guest_visits"]), (4, 2, 1, 1, 1))
        self.assertEqual(st["people"][0]["c"], self.buyer)
        self.assertEqual(st["people"][0]["queries"][0]["query"], "antenne 868")
        self.assertEqual([q["query"] for q in st["visits"][0]["queries"]], ["ft220403"])      # повтор підряд — один раз
        self.assertEqual(st["top_zero"][0]["query"], "ft220403")
        self.assertEqual(search_stats.who_counts([(self.shop.pk, "ft220403")]), {(self.shop.pk, "ft220403"): (0, 1)})

    def test_accounts_off_no_customer(self):
        Shop.objects.filter(pk=self.shop.pk).update(accounts_enabled=False)
        self.search("antenne", "1", HTTP_X_CUSTOMER_SESSION=self.raw)
        self.assertIsNone(ShopSearchEvent.objects.get().customer)

    def test_old_events_cleaned(self):
        ShopSearchEvent.objects.create(id=search_assist.EVENT_CLEANUP * 10 - 1, shop=self.shop, query="alt",
                                       created_at=timezone.now() - timezone.timedelta(days=search_assist.EVENT_DAYS + 5))
        search_assist.record(self.shop, "neu", 1)                          # pk кратний EVENT_CLEANUP — прибирання
        self.assertFalse(ShopSearchEvent.objects.filter(query="alt").exists())

    def test_admin_pages(self):
        admin = User.objects.create_superuser("slava", "s@x.y", "p")
        self.client.force_login(admin)
        self.search("antenne 868", "3", HTTP_X_CUSTOMER_SESSION=self.raw)
        self.search("ft220403", "0", HTTP_X_VISITOR="cd" * 16)
        page = self.client.get("/admin/shop/shopsearchquery/stats/?days=7").content.decode()
        self.assertIn("Firma GmbH", page)
        self.assertIn("гість cdcdcd", page)
        self.assertIn("ft220403", page)
        lst = self.client.get("/admin/shop/shopsearchquery/").content.decode()
        self.assertIn("📊 Статистика пошуку", lst)
        self.assertIn("👤 1", lst)                                           # колонка «Хто шукав»
        ev = self.client.get("/admin/shop/shopsearchevent/", {"query": "ft220403"})
        self.assertEqual(ev.status_code, 200)
        self.assertContains(ev, "гість cdcdcd")
        self.assertNotContains(ev, "Firma GmbH")
        card = self.client.get(f"/admin/shop/shopcustomer/{self.buyer.pk}/change/").content.decode()
        self.assertIn("🔎 Що шукав на сайті", card)
        self.assertIn("antenne 868", card)
