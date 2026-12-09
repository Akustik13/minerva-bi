"""🧭 Замовлення JLCPCB по кроках (jlcpcb/services/wizard.py, parts.py, parts_api.py, admin_wizard.py):
деталі JLCPCB з сайту й Open API, підбір і 🔁 заміни, вибір людини, Gerber → ціна → замовлення плати (один раз),
прив'язка замовлення з сайту, пакет для jlcpcb.com, права сторінки. JLCPCB і сайт jlcpcb.com — фейки."""
import io
import json
import shutil
import tempfile
import zipfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from jlcpcb.models import JLCConfig, JLCDraft, JLCDraftLine, JLCOrder, JLCOrderLine, JLCPartChoice
from jlcpcb.services import parts, parts_api, wizard
from jlcpcb.services.api import JLCAPIError

REAL_CLIENT = parts_api.Client


def site_row(code, mpn, brand, pkg, desc, stock, price, lib="base", alt="", buy="1", category="Resistors"):
    return {"componentCode": code, "componentModelEn": mpn, "componentBrandEn": brand,
            "componentSpecificationEn": pkg, "describe": desc, "componentLibraryType": lib, "stockCount": stock,
            "componentPrices": [{"startNumber": 1, "productPrice": price},
                                {"startNumber": 100, "productPrice": round(price * 0.8, 6)}],
            "minPurchaseNum": 1, "lossNumber": 0, "urlSuffix": f"x_{code}", "componentAlternativesCode": alt,
            "attributes": [{"attribute_name_en": "Package", "attribute_value_name": pkg}],
            "isBuyComponent": buy, "firstSortName": category, "lcscGoodsUrl": "", "dataManualOfficialLink": ""}


STOCK = [
    site_row("C25804", "0402WGF1002TCE", "UNI-ROYAL", "0402", "10kΩ ±1% 62.5mW Thick Film Resistor 0402",
             1_000_000, 0.0005),
    site_row("C1525", "CL05B104KO5NNNC", "Samsung", "0402", "100nF ±10% 16V X7R 0402 Capacitor", 50_000, 0.001,
             category="Capacitors"),
    site_row("C8734", "STM32F103C8T6", "ST", "LQFP-48", "ARM MCU 72MHz 64KB Flash LQFP-48", 5, 3.2, lib="expand",
             alt="C99999", category="Microcontrollers"),
]
PRESALE = [site_row("C77777", "GRM155R71C104KA88D", "Murata", "0402", "100nF ±10% 16V X7R 0402 Capacitor", 0,
                    0.002, lib="expand", category="Capacitors")]
OFFICIAL = {"C99999": {"componentCode": "C99999", "componentModel": "APM32F103C8T6", "componentBrand": "Geehy",
                       "componentSpecification": "LQFP-48", "description": "ARM MCU 72MHz 64KB Flash LQFP-48",
                       "libraryType": "expand", "stockCount": 3000, "solderJointCount": 48,
                       "priceRanges": [{"startQuantity": 1, "unitPrice": 1.9}]}}


class FakeSite:
    def __init__(self):
        self.calls = []

    def __call__(self, body):
        self.calls.append(body)
        words = str(body["keyword"]).lower().split()
        rows = PRESALE if body.get("presaleType") == "buy" else STOCK
        hit = [r for r in rows if all(w in " ".join(str(v) for v in (r["componentCode"], r["componentModelEn"],
                                                                     r["describe"])).lower() for w in words)]
        return {"componentPageInfo": {"list": hit}}


class FakeJLC:
    """JLCPCB Open API: Gerber, ціна, замовлення, деталі за C-номером, My Parts, JPay."""
    EP_JPAY_BALANCE = wizard.JLCAPIClient.EP_JPAY_BALANCE

    def __init__(self, fail_order=None):
        self.orders, self.uploads, self.fail_order = [], 0, fail_order

    def upload_gerber(self, path, file_name=None):
        self.uploads += 1
        return f"fk-{self.uploads}"

    def get_pcb_audit(self, key):
        return {"data": {"layer": 4, "width": 50.5, "length": 40}}

    def calculate_quote(self, file_key, pcb_param, achieve_date=None, country=None, post_code=None, **kw):
        return {"priceWithoutFreight": "12.40", "orderTotalWeight": 0.21,
                "shipList": [{"shippingMethod": "DHL", "shippingMethodName": "DHL Express", "freightCost": "18.95",
                              "deliveryDays": "3-5"},
                             {"shippingMethod": "GSP", "shippingMethodName": "Global Standard", "freightCost": "6.10"}],
                "achieveDateList": [{"achieveDate": 24, "fee": "8"},
                                    {"achieveName": "2 days", "achieveDate": 48, "achievePrice": "0",
                                     "achieveChecked": "checked"}],
                "pcbCostInfo": {"engineeringFee": "2.00"}}

    def create_pcb_order(self, file_key, pcb_param, shipping_address, shipping_method, achieve_date=None, **kw):
        if self.fail_order:
            raise self.fail_order
        self.orders.append({"file_key": file_key, "pcb": pcb_param, "addr": shipping_address,
                            "ship": shipping_method, "vat": kw.get("tax_vat_number")})
        return {"batchNum": "W2026120800000001", "orderId": "uuid-1"}

    def get_pcb_order(self, batch):
        return {"batchNum": batch}

    def _request(self, method, path, body=None, timeout=None, **kw):
        if path == parts_api.EP_DETAIL:
            return [OFFICIAL[c] for c in body["componentCodes"] if c in OFFICIAL]
        if path == parts_api.EP_PRIVATE:
            return [{"componentCode": "C1525", "jlcpcbParts": 150, "globalSourcingParts": 0, "consignedParts": 50,
                     "idleStock": 0, "componentModel": "CL05B104KO5NNNC"}] if body["currentPage"] == 1 else []
        if path == self.EP_JPAY_BALANCE:
            return {"accountBalance": "3.10", "freezeAmount": "0", "jpayAccountStatus": 1}
        raise JLCAPIError(f"unexpected {path}")


def gerber(name="LNA_rev_B.zip"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("board.GTL", "G04 top*")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="application/zip")


BOM = ("Comment,Designator,Footprint,LCSC,MPN\n"
       "10k,\"R1,R2\",0402,C25804,\n"
       "100nF,C1,0402,,GRM155R71C104KA88D\n"
       "MCU,U1,LQFP-48,,STM32F103C8T6\n"
       "LED,D1,0603,,\n").encode()
CPL = ("Designator,Mid X,Mid Y,Layer,Rotation\n"
       "R1,10mm,5mm,Top,0\nR2,12mm,5mm,Top,90\nC1,14mm,5mm,Top,-90\nU1,30mm,20mm,Top,0\nD1,2mm,2mm,Top,0\n").encode()


class Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        from core.shared_cache import cache
        from suppliers.services import jobs
        cache.clear()
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        over = override_settings(MEDIA_ROOT=self.media)
        over.enable()
        self.addCleanup(over.disable)
        self.jlc = FakeJLC()
        self.site = FakeSite()
        p = mock.patch.object(parts_api, "Client", lambda *a, **k: REAL_CLIENT(api=self.jlc, site=self.site,
                                                                            site_enabled=True))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wizard, "client_or_none", lambda: self.jlc)
        p.start()
        self.addCleanup(p.stop)
        old = jobs.BACKGROUND
        jobs.BACKGROUND = False
        self.addCleanup(setattr, jobs, "BACKGROUND", old)
        self.user = User.objects.create_superuser("slava", "s@x.y", "p")

    def draft(self, assembly=True, qty=10):
        d = wizard.new(self.user, "LNA")
        wizard.set_gerber(d, gerber())
        d.refresh_from_db()
        d.pcb_param = {**d.pcb_param, "qty": max(qty, 5)}
        d.save()
        if assembly:
            wizard.set_assembly_options(d, True, qty=qty)
            wizard.read_bom(d, SimpleUploadedFile("bom.csv", BOM))
            wizard.read_cpl(d, SimpleUploadedFile("cpl.csv", CPL))
            d.refresh_from_db()
        return d

    def line(self, d, refs):
        return d.lines.get(refs=refs)


class PartsAPITests(Base):
    def test_site_and_official_rows_become_one_shape(self):
        site = parts_api.normalize(STOCK[2])
        self.assertEqual((site["code"], site["mpn"], site["library"], site["stock"], site["alternative"]),
                         ("C8734", "STM32F103C8T6", "extended", 5, "C99999"))
        self.assertEqual(site["breaks"][0], [1, "3.2"])
        self.assertTrue(site["url"].startswith("https://jlcpcb.com/partdetail/"))
        off = parts_api.normalize(OFFICIAL["C99999"])
        self.assertEqual((off["code"], off["mpn"], off["joints"], off["stock"]), ("C99999", "APM32F103C8T6", 48, 3000))

    def test_details_official_then_site_and_cache(self):
        c = parts_api.Client()
        found = {p["code"]: p for p in c.details(["C99999", "C25804", "C0"])}
        self.assertEqual(set(found), {"C99999", "C25804"})
        n = len(self.site.calls)
        c.details(["C25804"])
        self.assertEqual(len(self.site.calls), n, "друге звернення — з кешу")

    def test_search_without_site_only_by_code(self):
        c = REAL_CLIENT(api=self.jlc, site=self.site, site_enabled=False)
        with self.assertRaises(parts_api.PartsAPIError):
            c.search("10k 0402")
        self.assertEqual([p["code"] for p in c.search("C99999")], ["C99999"])

    def test_my_parts(self):
        mine = parts_api.Client().my_parts()
        self.assertEqual(mine["C1525"]["total"], 200)


class MatchTests(Base):
    def test_match_by_code_mpn_and_states(self):
        d = self.draft()
        res = parts.match(d)
        r = self.line(d, "R1,R2")
        self.assertEqual((r.part_code, r.match), ("C25804", JLCDraftLine.FOUND))
        self.assertIn("C-номер з BOM", r.note)
        u = self.line(d, "U1")
        self.assertEqual((u.part_code, u.match), ("C8734", JLCDraftLine.LOW), "треба 10, на складі 5")
        c = self.line(d, "C1")
        self.assertEqual(c.match, JLCDraftLine.MISSING)
        self.assertEqual(res["low"], 1)
        d.refresh_from_db()
        self.assertEqual(d.step, "parts")

    def test_need_adds_loss_for_small_chips(self):
        d = self.draft(qty=10)
        parts.match(d)
        self.assertEqual(parts.need(self.line(d, "R1,R2")), 2 * 10 + parts.LOSS_DEFAULT)
        self.assertEqual(parts.need(self.line(d, "U1")), 10)

    def test_alternatives_jlc_hint_first_and_proposal_for_missing(self):
        d = self.draft()
        parts.match(d)
        u = self.line(d, "U1")
        res = parts.alternatives(u)
        self.assertEqual(res["parts"][0]["code"], "C99999")
        self.assertIn("jlc_alt", res["parts"][0]["origin"])
        u.refresh_from_db()
        self.assertEqual(u.match, JLCDraftLine.LOW, "наявна деталь не замінюється сама")
        c = self.line(d, "C1")
        with mock.patch("suppliers.services.mouser_alt.queries", return_value=["capacitor 100nF 0402"]):
            res = parts.alternatives(c, external=True, propose=True)
        codes = {p["code"]: p for p in res["parts"]}
        self.assertIn("C1525", codes)
        self.assertIn("C77777", codes, "JLCPCB докупить (presale buy)")
        self.assertIn("buy", codes["C77777"]["origin"])
        c.refresh_from_db()
        self.assertEqual(codes["C1525"]["verdict"], "same")
        self.assertEqual((c.match, c.part_code), (JLCDraftLine.CHECK, "C1525"), "✓ така сама в наявності — ❔")
        self.assertIn("Mouser", res["note"], "без ключа Mouser — пояснення, а не помилка")

    def test_choose_remembers_for_next_match(self):
        d = self.draft()
        parts.match(d)
        u = self.line(d, "U1")
        parts.alternatives(u)
        parts.choose(u, "C99999", self.user)
        u.refresh_from_db()
        self.assertEqual((u.part_code, u.match), ("C99999", JLCDraftLine.CHOSEN))
        self.assertIn("заміна для STM32F103C8T6", u.note)
        self.assertTrue(JLCPartChoice.objects.filter(key="m:" + parts.norm("STM32F103C8T6"),
                                                     part_code="C99999").exists())
        d2 = self.draft()
        parts.match(d2)
        self.assertEqual(self.line(d2, "U1").part_code, "C99999")
        with self.assertRaises(parts.PartsError):
            parts.choose(u, "STM32", self.user)

    def test_summary_purchase_and_fees(self):
        cfg = JLCConfig.get()
        d = self.draft()
        parts.match(d)
        parts.set_source(self.line(d, "C1"), JLCDraftLine.SRC_GLOBAL)
        parts.set_source(self.line(d, "D1"), JLCDraftLine.SRC_OWN)
        s = parts.summary(d)
        self.assertEqual(s["placed"], 4)
        self.assertEqual((s["global"], s["own"], s["extended"]), (1, 1, 1))
        self.assertEqual(s["fees"]["setup"], cfg.pcba_setup_fee)
        self.assertEqual(s["fees"]["extended"], cfg.pcba_extended_fee)
        self.assertEqual(s["assembly"], sum(s["fees"].values(), Decimal("0")))
        buy = parts.purchase(d)
        self.assertEqual([b["code"] for b in buy["jlc"]], ["C25804", "C8734"])
        self.assertEqual([b["refs"] for b in buy["global"]], ["C1"])
        self.assertEqual([b["refs"] for b in buy["own"]], ["D1"])

    def test_own_lines_to_mouser_estimate(self):
        d = self.draft()
        parts.set_source(self.line(d, "U1"), JLCDraftLine.SRC_OWN)
        est = parts.to_mouser(d, self.user)
        self.assertEqual([ln.mpn for ln in est.lines.all()], ["STM32F103C8T6"])


class WizardTests(Base):
    def test_gerber_reads_layers_and_size(self):
        d = wizard.new(self.user)
        res = wizard.set_gerber(d, gerber())
        d.refresh_from_db()
        self.assertEqual(res["found"], {"layer": 4, "width": 50.5, "length": 40})
        self.assertEqual((d.step, d.file_key, d.name, d.pcb_param["layer"]), ("pcb", "fk-1", "LNA_rev_B", 4))
        with self.assertRaises(wizard.WizardError):
            wizard.set_gerber(d, SimpleUploadedFile("x.zip", b"not a zip"))

    def test_pcb_options_checked(self):
        d = self.draft(assembly=False)
        errors = wizard.set_pcb(d, {"layer": "2", "qty": "10", "thickness": "0.4", "surfaceFinish": "1"})
        self.assertTrue(any("ENIG" in e for e in errors), "0,4 мм — лише ENIG (правило JLCPCB 2099)")
        self.assertTrue(wizard.set_pcb(d, {"layer": "2", "qty": "7"}), "кількість — лише зі списку JLCPCB")
        self.assertEqual(wizard.set_pcb(d, {"layer": "2", "qty": "10", "thickness": "1,0", "width": "50",
                                            "length": "40"}), [])
        d.refresh_from_db()
        self.assertEqual((d.step, d.pcb_param["qty"], d.pcb_param["thickness"]), ("assembly", 10, 1.0))

    def test_assembly_needs_two_boards_and_not_more_than_pcbs(self):
        d = self.draft(assembly=False)
        with self.assertRaises(wizard.WizardError):
            wizard.set_assembly_options(d, True, qty=1)
        with self.assertRaises(wizard.WizardError):
            wizard.set_assembly_options(d, True, qty=999)

    def test_bom_and_cpl_checked_together(self):
        d = self.draft()
        self.assertEqual(d.lines.count(), 4)
        self.assertEqual(d.cpl_check["refs_bom"], 5)
        self.assertEqual(d.cpl_check["problems"], [])

    def test_quote_and_view(self):
        d = self.draft(assembly=False)
        wizard.quote(d, country="de", post_code="10115", achieve_date="48")
        d.refresh_from_db()
        self.assertEqual((d.country, d.achieve_date, d.shipping_method, d.step), ("DE", 48, "DHL", "price"))
        v = wizard.quote_view(d)
        self.assertEqual((v["pcb"], v["ship_price"], v["total"]), (Decimal("12.40"), Decimal("18.95"),
                                                                   Decimal("31.35")))
        with self.assertRaises(wizard.WizardError):
            wizard.quote(d, country="Germany")

    def test_lost_file_key_uploads_again(self):
        d = self.draft(assembly=False)
        calls = []

        def calc(**kw):
            calls.append(kw["file_key"])
            if len(calls) == 1:
                raise JLCAPIError("2500 fileKey not found")
            return FakeJLC.calculate_quote(self.jlc, **kw)
        self.jlc.calculate_quote = calc
        wizard.quote(d)
        self.assertEqual(calls, ["fk-1", "fk-2"])

    def _order(self, d, **kw):
        addr = {"firstName": "Slava", "lastName": "P", "streetAddress": "Str. 1", "city": "Berlin",
                "province": "Berlin", "postalCode": "10115", "country": "de", "cellOrMobileNumber": "+49 1"}
        return wizard.place_order(d, self.user, address=addr, shipping_method=kw.get("ship", "DHL"),
                                  confirm=kw.get("confirm", True))

    def test_place_order_once(self):
        d = self.draft(assembly=False)
        wizard.quote(d)
        with self.assertRaises(wizard.WizardError):
            self._order(d, confirm=False)
        res = self._order(d)
        d.refresh_from_db()
        self.assertEqual((d.status, d.order.jlc_order_number), (JLCDraft.ORDERED, "W2026120800000001"))
        self.assertEqual(self.jlc.orders[0]["addr"]["country"], "DE")
        self.assertIn("autoConfirmProductionFile", self.jlc.orders[0]["pcb"])
        self.assertIn("W2026120800000001", res["message"])
        with self.assertRaises(wizard.WizardError):
            self._order(d)
        self.assertEqual(len(self.jlc.orders), 1, "другий клік — без другого замовлення")

    def test_place_order_refused_with_assembly(self):
        d = self.draft()
        with self.assertRaises(wizard.WizardError):
            self._order(d)
        self.assertEqual(JLCOrder.objects.count(), 0)

    def test_api_refusal_back_to_draft_with_hint(self):
        self.jlc.fail_order = JLCAPIError("1001 Insufficient prepaid balance")
        d = self.draft(assembly=False)
        with self.assertRaises(wizard.WizardError) as e:
            self._order(d)
        self.assertIn("JPay", str(e.exception))
        d.refresh_from_db()
        self.assertEqual(d.status, JLCDraft.DRAFT)

    def test_unknown_failure_keeps_reservation(self):
        self.jlc.fail_order = TimeoutError("read timed out")
        d = self.draft(assembly=False)
        with self.assertRaises(wizard.WizardError):
            self._order(d)
        d.refresh_from_db()
        self.assertEqual(d.status, JLCDraft.ORDERED, "невідомо, чи створено — не повторювати наосліп")
        self.assertIn("Невідомо", d.error)

    def test_link_order_and_auto_link(self):
        d = self.draft()
        with self.assertRaises(wizard.WizardError):
            wizard.link_order(d, "12345")
        order = JLCOrder.objects.create(jlc_order_id="W2026120800000009", jlc_order_number="W2026120800000009")
        wizard.link_order(d, "w2026120800000009")
        d.refresh_from_db()
        self.assertEqual((d.order, d.status), (order, JLCDraft.ORDERED))
        d2 = self.draft()
        other = JLCOrder.objects.create(jlc_order_id="W2026120800000010", jlc_order_number="W2026120800000010")
        JLCOrderLine.objects.create(order=other, file_name="LNA_rev_B_2L_FR4_1.6", quantity=10)
        self.assertEqual(wizard.auto_link(), 1)
        d2.refresh_from_db()
        self.assertEqual(d2.order, other)

    def test_site_package(self):
        d = self.draft()
        parts.match(d)
        name, data = wizard.site_package(d)
        self.assertTrue(name.endswith(".zip"))
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        self.assertIn("LNA_rev_B.zip", names)
        bom = next(n for n in names if n.endswith("_BOM_JLCPCB.csv"))
        text = z.read(bom).decode("utf-8-sig")
        self.assertIn("C25804", text)
        self.assertIn("C8734", text)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def act(self, d, **data):
        return self.client.post(reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]), data,
                                HTTP_ACCEPT="application/json")

    def test_new_page_and_create_with_gerber(self):
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_add"))
        self.assertContains(r, "Gerber плати")
        r = self.client.post(reverse("admin:jlcpcb_jlcdraft_add"), {"name": "", "gerber": gerber()})
        d = JLCDraft.objects.get()
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]), fetch_redirect_response=False)
        self.assertEqual((d.owner, d.file_key), (self.user, "fk-1"))

    def test_wizard_page_renders_every_step(self):
        d = self.draft()
        parts.match(d)
        parts.alternatives(self.line(d, "U1"))
        wizard.quote(d)
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertContains(r, "4. Компоненти")
        self.assertContains(r, "C25804")
        self.assertContains(r, "C99999")
        self.assertContains(r, "Пакет для сайту JLCPCB")
        self.assertContains(r, "Монтаж ≈")
        self.assertContains(r, 'id="s-order"')
        list_page = self.client.get(reverse("admin:jlcpcb_jlcdraft_changelist"))
        self.assertContains(list_page, "Нове замовлення по кроках")

    def test_pcb_only_page_shows_order_form(self):
        d = self.draft(assembly=False)
        wizard.quote(d)
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertContains(r, "Замовити в JLCPCB")
        self.assertContains(r, "Баланс JPay")

    def test_actions_post_only(self):
        d = self.draft(assembly=False)
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]), {"action": "rename", "name": "X"},
                            HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 405)
        r = self.act(d, action="rename", name="Нова назва")
        self.assertEqual(r.status_code, 200)
        d.refresh_from_db()
        self.assertEqual(d.name, "Нова назва")
        self.assertEqual(self.act(d, action="nope").status_code, 400)

    def test_match_job_choose_and_source_through_page(self):
        d = self.draft()
        r = self.act(d, action="match")
        job = r.json()["job"]
        st = self.client.get(reverse("admin:jlcpcb_jlcdraft_job", args=[d.pk, job])).json()
        self.assertEqual(st["status"], "done")
        u = self.line(d, "U1")
        found = self.client.get(reverse("admin:jlcpcb_jlcdraft_part_search", args=[d.pk]),
                                {"q": "LQFP-48", "line": u.pk}).json()
        self.assertTrue(found["ok"])
        self.assertIn("C8734", [p["code"] for p in found["parts"]])
        self.assertEqual(self.act(d, action="choose", line=u.pk, code="C8734").status_code, 200)
        self.assertEqual(self.act(d, action="source", line=u.pk, source="own").status_code, 200)
        u.refresh_from_db()
        self.assertEqual((u.match, u.source), (JLCDraftLine.LOW, "own"))

    def test_ordered_draft_cannot_change(self):
        d = self.draft(assembly=False)
        JLCDraft.objects.filter(pk=d.pk).update(status=JLCDraft.ORDERED)
        self.assertEqual(self.act(d, action="rename", name="X").status_code, 409)

    def test_viewer_sees_but_cannot_change(self):
        d = self.draft(assembly=False)
        viewer = User.objects.create_user("vera", "v@x.y", "p", is_staff=True)
        viewer.profile.role = "readonly"
        viewer.profile.allowed_modules = ["jlcpcb"]
        viewer.profile.save()
        self.client.force_login(viewer)
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Перейменувати")
        self.assertEqual(self.act(d, action="rename", name="X").status_code, 403)
        self.assertEqual(self.act(d, action="order", confirm="1").status_code, 403)
        d.refresh_from_db()
        self.assertEqual(d.name, "LNA")

    def test_package_download(self):
        d = self.draft()
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_package", args=[d.pk]))
        self.assertEqual(r["Content-Type"], "application/zip")
        self.assertIn("attachment", r["Content-Disposition"])


class AltAITests(Base):
    """🧠 AI-помічник у пошуку замін майстра: підказки під бібліотеку JLCPCB, відомі аналоги — у JLCPCB за MPN."""
    REPLY = {"lines": [{"n": 1, "kind": "capacitor", "params": {"farad": 1e-7, "volt": 16, "package": "0402"},
                        "equivalents": [{"mpn": "CL05B104KO5NNNC", "manufacturer": "Samsung"},
                                        {"mpn": "MADE-UP-1", "manufacturer": "Nobody"}],
                        "queries": [], "note": "100 нФ 16 В X7R 0402"}]}

    def ai_call(self, reply=None):
        return mock.patch("suppliers.services.ai.call",
                          return_value=(json.dumps(reply or self.REPLY), Decimal("0.0021")))

    def test_ai_equivalents_found_in_jlcpcb(self):
        d = self.draft()
        parts.match(d)
        c = self.line(d, "C1")
        with self.ai_call() as call, mock.patch("suppliers.services.mouser_alt.queries", return_value=[]):
            res = parts.alternatives(c, ai=True, user=self.user, propose=False)
        self.assertIn("LCSC", call.call_args[0][0], "промпт — під склад JLCPCB")
        self.assertTrue(res["ai"]["used"])
        self.assertEqual(res["ai"]["cost"], "0.0021")
        self.assertEqual([e["found"] for e in res["ai"]["equivalents"]], [True, False])
        codes = {p["code"]: p for p in res["parts"]}
        self.assertIn("ai", codes["C1525"]["origin"])
        self.assertTrue(any(w["key"] == "volt" for w in res["want"]), "параметри від AI — у порівнянні")

    def test_batch_asks_ai_once_and_page_shows_checkbox(self):
        from suppliers.services import mouser_alt
        d = self.draft()
        parts.match(d)
        reply = {"lines": [{"n": i, "kind": None, "params": {}, "equivalents": [], "queries": []} for i in (1, 2, 3)]}
        with self.ai_call(reply) as call, mock.patch.object(mouser_alt, "ai_ready", return_value=True):
            parts.start_alternatives(d, self.user, ai=True)
        self.assertEqual(call.call_count, 1)
        self.client.force_login(self.user)
        with mock.patch.object(mouser_alt, "ai_ready", return_value=True):
            r = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
            self.assertContains(r, 'name="ai" value="1"')
            with mock.patch.object(parts, "start_alternatives", return_value="j1") as start:
                self.client.post(reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]), {"action": "alt", "ai": "1"},
                                 HTTP_ACCEPT="application/json")
            self.assertTrue(start.call_args.kwargs["ai"])
        with mock.patch.object(mouser_alt, "ai_ready", return_value=False):
            r = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertNotContains(r, 'name="ai" value="1"')
