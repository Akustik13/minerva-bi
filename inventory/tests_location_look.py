"""📍 Склад: код сам з назви, тип «Плати (PCB)», значок і колір мітки (inventory/location_look.py, admin_locations).

    python manage.py test inventory.tests_location_look --settings=tabele.settings_test
"""
from django.contrib.auth.models import User
from django.test import TestCase

from inventory import location_look
from inventory.models import InventoryTransaction, Location, Product
from inventory.services import stock


def _admin(client):
    from config.models import SystemSettings
    SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
    client.force_login(User.objects.create_superuser("adm", "a@x.y", "p"))
    return client


class CodeTests(TestCase):
    def test_slug(self):
        self.assertEqual(location_look.slug("Плати"), "PLATY")
        self.assertEqual(location_look.slug("Склад компонентів"), "SKLAD-KOMPONENTIV")
        self.assertEqual(location_look.slug("  PCB  boards #2 "), "PCB-BOARDS-2")
        self.assertEqual(location_look.slug("Дуже довга назва складу з платами"), "DUZHE-DOVHA-NAZVA")
        self.assertLessEqual(len(location_look.slug("Ааааааааааааааааааааааааааааааа")), location_look.CODE_MAX)
        self.assertEqual(location_look.slug("—"), "")

    def test_empty_code_is_made_from_name_without_repeat(self):
        a = Location.objects.create(name="Плати", location_type=Location.LocationType.PCB)
        b = Location.objects.create(name="плати", location_type=Location.LocationType.PCB)
        c = Location.objects.create(location_type=Location.LocationType.PCB)
        self.assertEqual((a.code, b.code, c.code), ("PLATY", "PLATY-2", "PCB"))
        a.name = "Інша назва"
        a.save()
        a.refresh_from_db()
        self.assertEqual(a.code, "PLATY")                                   # код не змінюється сам

    def test_pcb_takes_any_kind(self):
        loc = Location.objects.create(code="PCB", location_type=Location.LocationType.PCB)
        comp = Product.objects.create(sku="PCB-C", kind=Product.Kind.COMPONENT)
        fin = Product.objects.create(sku="PCB-F", kind=Product.Kind.FINISHED)
        for p in (comp, fin):
            tx, created = stock.create_movement(product=p, tx_type=InventoryTransaction.TxType.INCOMING, qty=5,
                                                location=loc, external_key=f"t-{p.sku}")
            self.assertTrue(created)
        self.assertIn("pcb", Location.MIXED_TYPES)


class LookTests(TestCase):
    def test_type_defaults_and_own(self):
        loc = Location.objects.create(code="PCB", location_type=Location.LocationType.PCB)
        self.assertEqual(location_look.look(loc), location_look.TYPE_LOOK["pcb"])
        loc.icon, loc.color = "📡", "#C62828"
        self.assertEqual(location_look.look(loc), ("📡", "#c62828"))
        loc.icon, loc.color = "<b>", "red"                                   # невідоме — як у типу
        self.assertEqual(location_look.look(loc), location_look.TYPE_LOOK["pcb"])

    def test_badge_by_code_follows_changes(self):
        loc = Location.objects.create(code="PCB", name="Плати", location_type=Location.LocationType.PCB)
        html = str(location_look.badge_code("PCB"))
        self.assertIn("🟩", html)
        self.assertIn("#00897b", html)
        loc.icon = "📡"
        loc.save()                                                           # сигнал скидає кеш міток
        self.assertIn("📡", str(location_look.badge_code("PCB")))
        self.assertIn("NOPE", str(location_look.badge_code("NOPE")))
        self.assertEqual(location_look.badge_code(""), "—")


class AdminTests(TestCase):
    def setUp(self):
        _admin(self.client)

    def test_add_without_code(self):
        r = self.client.post("/admin/inventory/location/add/", {
            "name": "Плати", "code": "", "location_type": "pcb", "icon": "", "color": "", "is_active": "on"})
        self.assertEqual(r.status_code, 302)
        loc = Location.objects.get(name="Плати")
        self.assertEqual((loc.code, loc.icon, loc.color), ("PLATY", "", ""))

    def test_bad_values_and_taken_code(self):
        Location.objects.create(code="MAIN")
        r = self.client.post("/admin/inventory/location/add/", {
            "name": "X", "code": "main", "location_type": "other", "icon": "AB", "color": "blue", "is_active": "on"})
        self.assertEqual(r.status_code, 200)
        errors = r.context["adminform"].form.errors
        self.assertIn("code", errors)
        self.assertIn("icon", errors)
        self.assertIn("color", errors)

    def test_pages_show_badges(self):
        loc = Location.objects.create(code="PCB", name="Плати", location_type="pcb", color="#6a1b9a")
        html = self.client.get("/admin/inventory/location/").content.decode()
        self.assertIn("#6a1b9a", html)
        self.assertIn("mv-cat-badge", html)
        html = self.client.get("/admin/inventory/location/add/?location_type=pcb&name=Плати").content.decode()
        self.assertIn('id="loc-look"', html)
        self.assertIn("pcb-reset", html)                                     # «↺ Як у типу складу»
        p = Product.objects.create(sku="AN1", kind=Product.Kind.FINISHED)
        stock.create_movement(product=p, tx_type=InventoryTransaction.TxType.INCOMING, qty=3, location=loc,
                              external_key="t-an1")
        html = self.client.get("/admin/inventory/inventorytransaction/").content.decode()
        self.assertIn("#6a1b9a", html)
        html = self.client.get(f"/admin/inventory/location/{loc.pk}/stock/").content.decode()
        self.assertIn("#6a1b9a", html)
