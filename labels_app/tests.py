import io
import json
import shutil
import tempfile
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from bots.models import DigiKeyConfig, DigiKeyListing
from inventory.models import Product
from labels_app import mark, order_label, product_label
from labels_app import views as label_views
from labels_app.models import LabelText
from sales.models import SalesOrder, SalesSettings


def old_label(pn, lines, year=2024, qty=3, barcode=None, qr=None):
    """Старий .dymo у форматі наших етикеток (той самий макет, лише інші тексти)."""
    data = {"pn": pn, "qty": qty, "year": year, "lines": [("", l) for l in lines]}
    xml = product_label.render(data)
    if barcode:
        xml = xml.replace(f"<DataString>{pn}</DataString>\n            </MultiDataString>",
                          f"<DataString>{barcode}</DataString>\n            </MultiDataString>")
    if qr:
        xml = xml.replace(f"<DataString>{pn}</DataString>", f"<DataString>{qr}</DataString>", 1)
    return xml


class AntennaLabelTests(TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.year = timezone.localdate().year
        self.product = Product.objects.create(
            sku="AN220213-01C", name="Антена UWB", name_export="Multi-purpose UWB PCB antenna", category="antenna",
            tech_attributes={"Frequency Range": "370MHz ~ 6GHz", "Termination": "SMA Female", "hts": "8529"})
        cfg = DigiKeyConfig.get()
        cfg.marketplace_supplier_id = "3228"
        cfg.save()

    def listing(self, **kw):
        values = dict(product=self.product, dk_title="UWB PCB Antenna", dk_description="UWB antenna.",
                      dk_product_id="uuid-1", sync_status="published",
                      dk_attributes={"Frequency Range": "370MHz ~ 6GHz", "Termination": "SMA Female"})
        values.update(kw)
        return DigiKeyListing.objects.create(**values)

    def write(self, name, xml):
        (self.dir / name).write_text(xml, encoding="utf-8")

    # ── шаблон ────────────────────────────────────────────────────────────────

    def test_render_fills_every_marked_field(self):
        self.listing()
        order = SalesOrder.objects.create(source="digikey", order_number="102437554")
        data = product_label.build("AN220213-01C", 2, order=order)
        xml = product_label.render(data)
        root = ET.fromstring(xml.encode("utf-8"))
        texts = [t.text for t in root.iter("Text")]
        self.assertIn("P/N: AN220213-01C", texts)
        self.assertIn("QTY: 2 PCS", texts)
        self.assertIn("Digi-Key P/N: 3228-AN220213-01C-ND.", texts)
        self.assertIn("Multi-purpose UWB PCB antenna.", texts)
        self.assertIn("Frequency range: 0.370...6 GHz.", texts)
        self.assertIn("Connector type: SMA Female.", texts)
        self.assertIn(f"Copyright © 2009 - {self.year} Sevskiy GmbH. ", texts)
        self.assertEqual([d.text for d in root.iter("DataString") if d.text], ["AN220213-01C", "AN220213-01C"])
        self.assertEqual(root.find(".//QRCodeObject/TextDataHolder/Value").text, "AN220213-01C")
        self.assertNotIn("{{", xml)
        self.assertNotIn("<!--", xml)

    def test_render_escapes_xml(self):
        data = {"pn": "AN1", "qty": 1, "year": 2026, "lines": [("Frequency: ", "2400...2500 & 4750…7500 MHz.")]}
        root = ET.fromstring(product_label.render(data).encode("utf-8"))
        self.assertIn("Frequency: 2400...2500 & 4750…7500 MHz.", [t.text for t in root.iter("Text")])

    # ── старий файл ──────────────────────────────────────────────────────────

    def test_read_file_parses_our_label_layout(self):
        self.write("AN250202-01P_noDGkey.dymo", old_label("AN250202-01P", [
            "Bands: UMTS, ISM2400, Wi-Fi 5/6 GHz, ISM5800.",
            "Frequency:  1920...2170, 2400...2500,", "5150…7125 MHz.", "Connector type: SMA male"]))
        f = product_label.read_file("AN250202-01P")
        self.assertEqual(f["description"], "Bands: UMTS, ISM2400, Wi-Fi 5/6 GHz, ISM5800")
        self.assertEqual(f["frequency"], "1920...2170, 2400...2500, 5150…7125 MHz")
        self.assertEqual(f["connector"], "SMA male")
        self.assertEqual((f["year"], f["qty"], f["pn"]), (2024, 3, "AN250202-01P"))

    def test_read_file_digikey_line_variants(self):
        for line in ("Digi-Key P/N: 3228-AN1-ND.", "Digi Key P/N:3228-AN1-ND.", "DigiKey P/N: 3228-AN1-ND.",
                     "Digi-Key PIN: 3228-AN1-ND.", "P/N: 3228-AN1-ND."):
            self.write("AN100001.dymo", old_label("AN100001", [line, "Some antenna."]))
            f = product_label.read_file("AN100001")
            self.assertEqual(f["digikey_pn"], "3228-AN1-ND", line)
            self.assertEqual(f["description"], "Some antenna", line)

    def test_old_file_mistakes_are_reported_and_fixed(self):
        self.write("AN220213-01C.dymo", old_label("AN220203-02A", [
            "Digi-Key P/N: 3228-AN220203-02A-ND.", "Multi-purpose UWB PCB antenna."], year=2024, qr="AN110504-02C"))
        self.listing()
        data = product_label.build("AN220213-01C", 1)
        texts = " | ".join(i["text"] for i in data["issues"] if i["level"] == "info")
        self.assertIn("P/N: AN220203-02A", texts)
        self.assertIn("QR: AN110504-02C", texts)
        self.assertIn("Digi-Key P/N 3228-AN220203-02A-ND", texts)
        self.assertIn(f"рік 2024 — на новій етикетці {self.year}", texts)
        xml = product_label.render(data)
        self.assertNotIn("AN220203-02A", xml)
        self.assertNotIn("AN110504-02C", xml)

    def test_file_is_fallback_when_stock_and_digikey_are_empty(self):
        self.product.name_export = ""
        self.product.tech_attributes = {}
        self.product.save()
        self.write("AN220213-01C.dymo", old_label("AN220213-01C", [
            "Multi-purpose UWB PCB antenna.", "Frequency range: 0.370...6 GHz.", "Connector type: SMA female."]))
        fields = product_label.build("AN220213-01C")["fields"]
        self.assertEqual(fields["frequency"]["value"], "0.370...6 GHz")
        self.assertEqual(fields["frequency"]["source"], "file")
        self.assertEqual(fields["description"]["value"], "Multi-purpose UWB PCB antenna")

    # ── джерела ───────────────────────────────────────────────────────────────

    def test_stock_first_then_digikey(self):
        self.listing(dk_attributes={"Frequency Range": "400MHz ~ 6GHz"})
        data = product_label.build("AN220213-01C")
        fields = data["fields"]
        self.assertEqual((fields["description"]["value"], fields["description"]["source"]),
                         ("Multi-purpose UWB PCB antenna", "stock"))
        self.assertEqual(fields["frequency"]["value"], "0.370...6 GHz")
        self.assertTrue(any("🔷 DigiKey «0.400...6 GHz»" in i["text"] for i in data["issues"] if i["level"] == "warn"))

    def test_frequency_in_one_unit(self):
        for raw, label in (("600MHz ~ 7.2GHz", "0.600...7.2 GHz"), ("370MHz ~ 6GHz", "0.370...6 GHz"),
                           ("2.4GHz ~ 2.5GHz", "2.4...2.5 GHz"), ("824 ~ 960MHz", "824...960 MHz"),
                           ("698MHz ~ 960MHz, 1.71GHz ~ 2.7GHz", "698...960 MHz, 1.71...2.7 GHz"),
                           ("433MHz, 866MHz, 5.5GHz", "433MHz, 866MHz, 5.5GHz")):
            self.assertEqual(product_label._fmt_frequency(raw), label, raw)

    def test_mixed_units_in_old_file_are_flagged(self):
        self.product.tech_attributes = {}
        self.product.save()
        self.write("AN220213-01C.dymo", old_label("AN220213-01C", [
            "Multi-purpose UWB PCB antenna.", "Frequency range: 0.6 MHz ... 10 GHz."]))
        issues = product_label.build("AN220213-01C")["issues"]
        self.assertTrue(any("різні одиниці" in i["text"] for i in issues))

    def test_part_number_is_not_a_description(self):
        self.product.name_export = "3228-AN220213-01C-ND"
        self.product.name = "AN220213-01C"
        self.product.save()
        self.listing(dk_title="3228-AN220213-01C-ND", dk_description="Multi-purpose UWB PCB antenna. 370 MHz.")
        self.assertEqual(product_label.build("AN220213-01C")["fields"]["description"]["value"], "Multi-purpose UWB PCB antenna")

    def test_cyrillic_stock_name_is_skipped_for_digikey_title(self):
        self.product.name_export = ""
        self.product.save()
        self.listing()
        self.assertEqual(product_label.build("AN220213-01C")["fields"]["description"]["value"], "UWB PCB Antenna")

    def test_missing_description_blocks_print(self):
        self.product.name_export = ""
        self.product.save()
        data = product_label.build("AN220213-01C")
        self.assertFalse(data["can_print"])

    def test_five_lines_print_with_a_smaller_font(self):
        """Понад 4 рядки над Copyright — DYMO зменшує шрифт блоку (AlwaysFit); понад 6 — помилка (CustomFieldTests)."""
        self.listing()
        long = "ISM, RFID, IoT (Sigfox, LoRa), LP-WAN, Bluetooth, Wi-Fi 2.4/5GHz, 5G NR, LTE"
        data = product_label.build("AN220213-01C", order=SalesOrder.objects.create(source="digikey", order_number="1"),
                             edits={"description": long})
        self.assertEqual(len(data["lines"]), 5)
        self.assertTrue(data["can_print"] and data["fit"])
        plain = product_label.build("AN220213-01C", show_dk=False, edits={"description": long})
        self.assertTrue(plain["can_print"])
        self.assertFalse(plain["fit"])

        def fit_modes(d):
            root = ET.fromstring(product_label.render(d).encode("utf-8"))
            block = next(o for o in root.iter("TextObject") if o.findtext("Name") == "ITextObject1")
            return [f.text for f in block.iter("FitMode")]
        self.assertEqual(fit_modes(data), ["AlwaysFit", "AlwaysFit"])
        self.assertEqual(fit_modes(plain), ["None", "None"])

    # ── Digi-Key P/N ──────────────────────────────────────────────────────────

    def test_digikey_line_follows_order_source(self):
        self.listing(dk_supplier_sku="AN220213-01C-160-MHF1")
        dk = product_label.build("AN220213-01C", order=SalesOrder.objects.create(source="digikey", order_number="1"))
        shop = product_label.build("AN220213-01C", order=SalesOrder.objects.create(source="webshop", order_number="2"))
        self.assertEqual(dk["digikey_pn"], "3228-AN220213-01C-160-MHF1-ND")
        self.assertTrue(dk["show_dk"])
        self.assertFalse(shop["show_dk"])
        self.assertTrue(product_label.build("AN220213-01C", show_dk=True)["show_dk"])   # галочка у вікні

    def test_draft_listing_has_no_digikey_pn(self):
        self.listing(dk_product_id="", sync_status="draft")
        data = product_label.build("AN220213-01C", show_dk=True)
        self.assertEqual(data["digikey_pn"], "")
        self.assertFalse(data["show_dk"])
        self.assertTrue(any("не опубліковано" in i["text"] for i in data["issues"]))

    def test_label_is_for_the_ordered_sku(self):
        """Скриншот 29.10: у замовленні AN220203-02A — Supplier SKU лістингу товару AN220214-01A;
        у налаштуваннях DigiKey — UUID постачальника Marketplace, а не 3228."""
        cfg = DigiKeyConfig.get()
        cfg.marketplace_supplier_id = "b6629887-3d7c-5cf9-adff-0d7fd9a1b2c3"
        cfg.save()
        other = Product.objects.create(
            sku="AN220214-01A", name="3228-AN220214-01A-ND", name_export="", category="antenna",
            tech_attributes={"Frequency Range": "600MHz ~ 7.2GHz", "Termination": "SMA Female"})
        DigiKeyListing.objects.create(product=other, dk_title="AN220203-02A", dk_description="", dk_product_id="u-2",
                                      dk_supplier_sku="AN220203-02A",
                                      dk_attributes={"Frequency Range": "600MHz ~ 7.2GHz"})
        self.write("AN220203-02A.dymo", old_label("AN220203-02A", [
            "Digi-Key P/N: 3228-AN220203-02A-ND.", "Multi-purpose UWB PCB antenna.",
            "Frequency range: 0.650...9 GHz.", "Connector type: SMA female."], year=2026))
        order = SalesOrder.objects.create(source="digikey", order_number="102437554")
        data = product_label.build("AN220203-02A", 5, order=order)
        self.assertEqual(data["pn"], "AN220203-02A")
        self.assertEqual(data["digikey_pn"], "3228-AN220203-02A-ND")
        self.assertEqual([p + v for p, v in data["lines"]], [
            "Digi-Key P/N: 3228-AN220203-02A-ND.", "Multi-purpose UWB PCB antenna.",
            "Frequency range: 0.650...9 GHz.", "Connector type: SMA female."])
        xml = product_label.render(data)
        self.assertNotIn("b6629887", xml)
        self.assertNotIn("AN220214-01A", xml)
        self.assertTrue(any("0.600...7.2 GHz" in i["text"] for i in data["issues"] if i["level"] == "warn"))

    def test_uuid_vendor_falls_back_to_other_labels(self):
        cfg = DigiKeyConfig.get()
        cfg.marketplace_supplier_id = "b6629887-3d7c-5cf9-adff-0d7fd9a1b2c3"
        cfg.save()
        self.listing()
        self.write("AN100001.dymo", old_label("AN100001", ["Digi-Key P/N: 3228-AN100001-ND.", "Some antenna."]))
        self.assertEqual(product_label.build("AN220213-01C")["digikey_pn"], "3228-AN220213-01C-ND")

    def test_digikey_pn_can_be_corrected_and_is_remembered(self):
        self.listing()
        data = product_label.build("AN220213-01C", edits={"digikey_pn": "3228-AN220203-02A-ND"})
        self.assertTrue(any("не артикула AN220213-01C" in i["text"] for i in data["issues"]))
        product_label.save("AN220213-01C", {"digikey_pn": "3228-AN220213-01C-X-ND"})
        self.assertEqual(LabelText.objects.get(sku="AN220213-01C").digikey_pn, "3228-AN220213-01C-X-ND")
        self.assertEqual(product_label.build("AN220213-01C")["digikey_pn"], "3228-AN220213-01C-X-ND")

    def test_checked_texts_belong_to_one_sku(self):
        self.listing(dk_supplier_sku="AN220213-01C-X")
        product_label.save("AN220213-01C-X", {"description": "Variant antenna"})
        self.assertEqual(product_label.build("AN220213-01C-X")["fields"]["description"]["value"], "Variant antenna")
        self.assertEqual(product_label.build("AN220213-01C")["fields"]["description"]["value"], "Multi-purpose UWB PCB antenna")
        self.assertEqual(LabelText.objects.get(sku="AN220213-01C-X").product, self.product)

    # ── перевірено людиною ────────────────────────────────────────────────────

    def test_save_then_ready_until_stock_changes(self):
        self.listing()
        self.assertFalse(product_label.build("AN220213-01C")["ready"])
        product_label.save("AN220213-01C", {"frequency": "0.37...6 GHz"}, user=User(username="slava"))
        text = LabelText.objects.get(sku="AN220213-01C")
        self.assertEqual((text.frequency, text.checked_by), ("0.37...6 GHz", "slava"))
        data = product_label.build("AN220213-01C")
        self.assertEqual(data["fields"]["frequency"]["source"], "saved")
        self.assertTrue(data["ready"])
        self.product.tech_attributes = {"Frequency Range": "300MHz ~ 6GHz", "Termination": "SMA Female"}
        self.product.save()
        data = product_label.build("AN220213-01C")
        self.assertFalse(data["ready"])
        self.assertTrue(any("під час перевірки було «0.370...6 GHz»" in i["text"] for i in data["issues"]))

    def test_deliberately_empty_connector_stays_empty(self):
        product_label.save("AN220213-01C", {"connector": ""})
        data = product_label.build("AN220213-01C")
        self.assertEqual(data["fields"]["connector"]["value"], "")
        self.assertFalse(any(p == "Connector type: " for p, _v in data["lines"]))
        self.assertTrue(data["ready"])


class LabelViewsTests(TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.user = User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.product = Product.objects.create(
            sku="AN220213-01C", name_export="Multi-purpose UWB PCB antenna",
            tech_attributes={"Frequency Range": "370MHz ~ 6GHz", "Termination": "SMA Female"})
        self.order = SalesOrder.objects.create(source="digikey", order_number="102437554")

    def test_status_marks_antennas_and_cables_as_generatable(self):
        (self.dir / "FT220407-01A.dymo").write_text("<x/>", encoding="utf-8")
        r = self.client.get("/labels/status/?skus=AN220213-01C,CA-MHF1-MC1.13-175-MHF4,FT220407-01A,XX-1")
        d = r.json()
        self.assertEqual((d["AN220213-01C"]["found"], d["AN220213-01C"]["generate"], d["AN220213-01C"]["file"]),
                         (True, "antenna", False))
        self.assertEqual(d["CA-MHF1-MC1.13-175-MHF4"]["generate"], "cable")
        self.assertEqual((d["FT220407-01A"]["found"], d["FT220407-01A"]["file"]), (True, True))
        # етикетка є для кожного артикула: файлу немає — з шаблону «інший товар»
        self.assertEqual((d["XX-1"]["found"], d["XX-1"]["file"], d["XX-1"]["generate"]), (True, False, "generic"))
        self.assertEqual(d["FT220407-01A"]["generate"], "filter")

    def test_check_save_and_download(self):
        r = self.client.get("/labels/product/check/", {"sku": "AN220213-01C", "qty": 2, "order": self.order.pk})
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertFalse(d["ready"])
        self.assertIn("/labels/product/AN220213-01C/?qty=2", d["url"])
        r = self.client.post("/labels/product/save/", json.dumps({
            "sku": "AN220213-01C", "qty": 2, "order": self.order.pk, "dk": 0,
            "description": "Multi-purpose UWB PCB antenna", "frequency": "0.370...6 GHz", "connector": "SMA female"}),
            content_type="application/json")
        d = r.json()
        self.assertTrue(d["ok"], d)
        self.assertTrue(d["ready"])
        self.assertIn("dk=0", d["url"])
        r = self.client.get(d["url"])
        self.assertEqual(r.status_code, 200)
        self.assertIn('filename="AN220213-01C.dymo"', r["Content-Disposition"])
        texts = [t.text for t in ET.fromstring(r.content).iter("Text")]
        self.assertIn("QTY: 2 PCS", texts)
        self.assertIn("Frequency range: 0.370...6 GHz.", texts)

    def test_save_refuses_label_with_errors(self):
        r = self.client.post("/labels/product/save/", json.dumps({"sku": "AN220213-01C", "description": ""}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(LabelText.objects.exists())
        self.assertEqual(self.client.get("/labels/product/AN220213-01C/?qty=0").status_code, 400)

    def test_save_needs_csrf(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        r = client.post("/labels/product/save/", json.dumps({"sku": "AN220213-01C"}), content_type="application/json")
        self.assertEqual(r.status_code, 403)
        r = client.post("/labels/antenna/save/", json.dumps({"sku": "AN220213-01C"}), content_type="application/json")
        self.assertEqual(r.status_code, 403)                               # стара адреса — та сама перевірка

    def test_order_card_buttons_follow_setting(self):
        from sales.models import SalesOrderLine
        SalesOrderLine.objects.create(order=self.order, product=self.product, sku_raw="AN220213-01C", qty=2)
        r = self.client.get(f"/admin/sales/salesorder/{self.order.pk}/change/")
        self.assertContains(r, 'data-svl="antenna"')
        self.assertContains(r, "🧩 з шаблону антени")
        self.assertContains(r, "SOURCE = 'generate'")
        settings_obj = SalesSettings.get()
        settings_obj.dymo_label_source = "file"
        settings_obj.save()
        r = self.client.get(f"/admin/sales/salesorder/{self.order.pk}/change/")
        self.assertContains(r, "SOURCE = 'file'")

    def test_direct_print_is_the_same_everywhere(self):
        """«🖨️ Надрукувати через DYMO» — одна функція (служба DYMO Connect) у списку, формі, картці товару, /labels/."""
        from sales.models import SalesOrderLine
        SalesOrderLine.objects.create(order=self.order, product=self.product, sku_raw="AN220213-01C", qty=2)
        filter_ = Product.objects.create(sku="FT220407-01A", name="Filter")
        (self.dir / "FT220407-01A.dymo").write_text("<x/>", encoding="utf-8")
        settings_obj = SalesSettings.get()
        settings_obj.dymo_open_mode = "print"
        settings_obj.save()
        pages = {
            "order list": "/admin/sales/salesorder/",
            "order form": f"/admin/sales/salesorder/{self.order.pk}/change/",
            "product card": f"/admin/inventory/product/{filter_.pk}/change/",
            "labels page": "/labels/",
        }
        with self.settings(LABELS_DIR=self.dir):                          # картка товару шукає файл сама
            for name, url in pages.items():
                r = self.client.get(url)
                self.assertContains(r, "DYMO_MODE = 'print'", msg_prefix=name)
                self.assertContains(r, "https://127.0.0.1:41951/DYMO/DLS/Printing/", msg_prefix=name)
                self.assertContains(r, "function sharpXml(xml)", msg_prefix=name)   # чіткий перегляд
                self.assertNotContains(r, "labelwriter.com", msg_prefix=name)   # старий скрипт DYMO Label Software
            r = self.client.get(pages["product card"])
        self.assertContains(r, 'data-svl="filter" data-sku="FT220407-01A"')   # фільтр: файл з бази або шаблон
        self.assertContains(self.client.get(pages["labels page"]), 'data-svl-act="direct"')


class OrderLabelTests(TestCase):
    """Етикетка замовлення: номер, країна й усі артикули з кількістю."""

    def setUp(self):
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.user = User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.order = SalesOrder.objects.create(source="digikey", order_number="102497269", addr_country="NZ")

    def add(self, sku, qty, sku_raw=None):
        from sales.models import SalesOrderLine
        product = Product.objects.get_or_create(sku=sku, defaults={"name": sku})[0]
        return SalesOrderLine.objects.create(order=self.order, product=product,
                                             sku_raw=sku if sku_raw is None else sku_raw, qty=qty)

    def test_label_lists_every_sku_with_quantity(self):
        for sku, qty in (("AN220214-01A", 5), ("AN220215-01A", 4), ("AN220213-01C", 2), ("AN220203-02A", 4)):
            self.add(sku, qty)
        data = order_label.build(self.order)
        self.assertEqual(data["country"], "NZ")
        self.assertEqual(data["font_size"], 12)
        self.assertEqual(data["lines"], ["1. AN220214-01A × 5", "2. AN220215-01A × 4", "3. AN220213-01C × 2", "4. AN220203-02A × 4"])
        xml = order_label.render(data)
        root = ET.fromstring(xml.encode("utf-8"))
        texts = [t.text for t in root.iter("Text")]
        self.assertIn("Order: 102497269", texts)
        self.assertIn("   NZ", texts)                # у рядку номера замовлення
        self.assertNotIn("Pos.", xml)
        first = "1. AN220214-01A × 5"
        self.assertIn(first, texts)
        self.assertEqual(root.find(".//BarcodeObject"), None)  # штрихкода немає
        for span in root.iter("TextSpan"):                    # артикули й країна — жирним
            if span.find("Text").text in ("   NZ", first):
                self.assertEqual(span.find("FontInfo/IsBold").text, "True")
        self.assertEqual(root.find(".//QRCodeObject"), None)
        self.assertEqual(root.find(".//ImageObject"), None)   # без логотипа
        line = root.find(".//TextObject[Name='ITextObject2']//LineTextSpan")
        self.assertEqual([t.text for t in line.iter("Text")], ["Order: 102497269", "   NZ"])
        self.assertNotIn("{{", xml)
        self.assertNotIn("Copyright", xml)

    def test_country_falls_back_to_shipment_and_region(self):
        self.order.addr_country = ""
        self.order.shipping_region = "Germany"
        self.order.save()
        self.assertEqual(order_label.country(self.order), "DE")
        from shipping.models import Carrier, Shipment
        Shipment.objects.create(order=self.order, recipient_country="at",
                                carrier=Carrier.objects.create(name="UPS", carrier_type="ups"))
        self.assertEqual(order_label.country(self.order), "AT")
        self.order.shipping_region = ""
        self.order.save()
        Shipment.objects.all().delete()
        self.assertEqual(order_label.country(self.order), "")

    def test_same_sku_is_summed_and_ordered_sku_is_used(self):
        self.add("AN220214-01A", 2, sku_raw="AN220203-02A")
        self.add("AN220213-01C", Decimal("1.5"))
        self.add("AN220203-02A", 3)
        self.assertEqual(order_label.build(self.order)["items"], [("AN220203-02A", "5"), ("AN220213-01C", "1.5")])

    def test_many_lines_go_to_columns_and_smaller_font(self):
        rows = [(f"AN2202{n:02d}-01A", 1) for n in range(12)]
        size, lines = order_label.layout(rows)
        self.assertLess(size, 10)
        self.assertLess(len(lines), 12)
        self.assertTrue(all(len(line.split("   ")) >= 2 for line in lines[:-1]))
        size, lines = order_label.layout([(f"AN2202{n:03d}-01A-LONG", 1) for n in range(200)])
        self.assertEqual(size, 6)
        self.assertRegex(lines[-1], r"\+\d+ more")

    def test_long_line_gets_smaller_font_to_fit_width(self):
        """Рядок, ширший за блок, раніше лишався 12 pt і обрізався: тепер шрифт менший."""
        rows = [("CA-SMA-MALE-RG316-DOUBLE-SHIELD-1500MM", 10)]
        size, lines = order_label.layout(rows)
        self.assertLess(size, 12)
        self.assertLessEqual(len(lines[0]), order_label._per_line(order_label.TEXT_W, size))

    def test_download_and_buttons(self):
        self.add("AN220214-01A", 5)
        r = self.client.get(f"/labels/order/{self.order.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertIn('filename="Order-102497269.dymo"', r["Content-Disposition"])
        ET.fromstring(r.content)
        r = self.client.get(f"/admin/sales/salesorder/{self.order.pk}/change/")
        self.assertContains(r, 'data-svl="order"')
        self.assertContains(r, "Номер замовлення, країна доставки й усі артикули з кількістю")
        r = self.client.get("/admin/sales/salesorder/")          # картки рендеряться завжди, перемикає JS
        self.assertContains(r, f'data-svl="order" data-order="{self.order.pk}" data-sku="102497269"')
        self.assertContains(r, "Етикетка замовлення: номер, країна доставки й усі артикули з кількістю")

    def test_order_label_tooltips_do_not_promise_a_barcode(self):
        """На етикетці замовлення штрихкода немає — підказки кнопок його не обіцяють."""
        self.add("AN220214-01A", 5)
        for url in (f"/admin/sales/salesorder/{self.order.pk}/change/", "/admin/sales/salesorder/"):
            html = self.client.get(url).content.decode()
            buttons = html.split('data-svl="order"')[1:]
            self.assertTrue(buttons, url)
            for chunk in buttons:
                button = chunk[:chunk.index(">")]
                self.assertIn("title=", button, url)
                self.assertNotIn("штрихкод", button, url)

    def test_order_without_lines(self):
        self.assertEqual(self.client.get(f"/labels/order/{self.order.pk}/").status_code, 400)
        self.assertEqual(self.client.get("/labels/order/999999/").status_code, 404)


class LabelSettingsTests(TestCase):
    """«Продажі → Налаштування → 🏷️ Етикетки DYMO»: що вікно етикетки антени бере за замовчуванням."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.product = Product.objects.create(
            sku="AN220214-01A", name_export="Multi-purpose UWB PCB antenna", category="antenna",
            tech_attributes={"Frequency Range": "600MHz ~ 7.2GHz", "Termination": "SMA-Female"})
        DigiKeyListing.objects.create(product=self.product, dk_title="RF ANT Omni 0.6-8GHz 5G/LTE SMA",
                                      dk_description="", dk_product_id="u-1")
        cfg = DigiKeyConfig.get()
        cfg.marketplace_supplier_id = "3228"
        cfg.save()
        (self.dir / "AN220214-01A.dymo").write_text(old_label("AN220214-01A", [
            "Multi-purpose UWB PCB antenna.", "Frequency range: 0.650...9 GHz.", "Connector type: SMA female."]),
            encoding="utf-8")
        self.settings = SalesSettings.get()

    def use(self, **values):
        for name, value in values.items():
            setattr(self.settings, name, value)
        self.settings.save()

    def test_old_label_first(self):
        self.assertEqual(product_label.build("AN220214-01A")["fields"]["frequency"]["value"], "0.600...7.2 GHz")
        self.use(antenna_label_sources="file")
        fields = product_label.build("AN220214-01A")["fields"]
        self.assertEqual((fields["frequency"]["value"], fields["frequency"]["source"]), ("0.650...9 GHz", "file"))
        self.assertEqual(fields["connector"]["value"], "SMA female")

    def test_digikey_first(self):
        self.use(antenna_label_sources="digikey")
        self.assertEqual(product_label.build("AN220214-01A")["fields"]["description"]["value"], "RF ANT Omni 0.6-8GHz 5G/LTE SMA")

    def test_digikey_line_default(self):
        shop = SalesOrder.objects.create(source="webshop", order_number="W1")
        self.assertFalse(product_label.build("AN220214-01A", order=shop)["show_dk"])
        self.use(antenna_label_digikey="always")
        self.assertTrue(product_label.build("AN220214-01A", order=shop)["show_dk"])
        self.use(antenna_label_digikey="never")
        digikey = SalesOrder.objects.create(source="digikey", order_number="D1")
        self.assertFalse(product_label.build("AN220214-01A", order=digikey)["show_dk"])
        self.assertTrue(product_label.build("AN220214-01A", order=digikey, show_dk=True)["show_dk"])  # галочка у вікні

    def test_window_mode(self):
        self.assertFalse(product_label.build("AN220214-01A")["ready"])          # перший раз — вікно
        self.use(antenna_label_window="errors")
        self.assertTrue(product_label.build("AN220214-01A")["ready"])           # попередження друк не зупиняють
        product_label.save("AN220214-01A", {})
        self.use(antenna_label_window="always")
        self.assertFalse(product_label.build("AN220214-01A")["ready"])

    def test_confirmed_mixed_units_do_not_reopen_the_window(self):
        """Скриншот 29.10: збережено «600MHz...7.2GHz» до того, як частота стала в одних одиницях."""
        LabelText.objects.create(sku="AN220214-01A", product=self.product, description="Multi-purpose UWB PCB antenna",
                                 frequency="600MHz...7.2GHz", connector="SMA-Female", digikey_pn="",
                                 seen={"description": "Multi-purpose UWB PCB antenna", "frequency": "600MHz...7.2GHz",
                                       "connector": "SMA-Female", "digikey_pn": ""}, checked_at=timezone.now())
        data = product_label.build("AN220214-01A")
        self.assertEqual(data["fields"]["frequency"]["value"], "600MHz...7.2GHz")
        mixed = [i for i in data["issues"] if "різні одиниці" in i["text"]]
        self.assertEqual([i["level"] for i in mixed], ["info"])
        self.assertTrue(data["ready"], data["issues"])

    def test_settings_page_has_label_block(self):
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True))
        r = self.client.get(f"/admin/sales/salessettings/{self.settings.pk}/change/")
        self.assertContains(r, "🏷️ Етикетки DYMO")
        self.assertContains(r, "id_antenna_label_window")
        self.assertContains(r, "id_dymo_print_preview")
        self.assertContains(r, "id_dymo_origin_mark")

    def test_print_option_names_dymo_connect(self):
        """Друк іде через службу DYMO Connect — підпис варіанта без старої DYMO Label Software; значення те саме."""
        self.assertEqual(SalesSettings.DymoOpenMode.PRINT.value, "print")
        label = SalesSettings.DymoOpenMode.PRINT.label
        self.assertIn("DYMO Connect", label)
        field = SalesSettings._meta.get_field("dymo_open_mode")
        for text in (label, field.help_text):
            self.assertNotIn("DYMO Label Software", text)
            self.assertNotIn("localhost", text)
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True))
        r = self.client.get(f"/admin/sales/salessettings/{self.settings.pk}/change/")
        self.assertContains(r, '<option value="print">🖨️ Друкувати на DYMO (служба DYMO Connect на цьому ПК)</option>',
                            html=True)
        self.assertNotContains(r, "DYMO Label Software")


class OriginMarkTests(TestCase):
    """Позначка походження в куті етикетки: A — з шаблону, B — файл з бази, E — поправлено вручну."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True))
        self.product = Product.objects.create(
            sku="AN220213-01C", name_export="Multi-purpose UWB PCB antenna",
            tech_attributes={"Frequency Range": "370MHz ~ 6GHz", "Termination": "SMA Female"})
        self.today = timezone.localdate().strftime("%d.%m.%y")

    def marks(self, xml):
        root = ET.fromstring(xml)
        return [o for o in root.iter("TextObject") if o.findtext("Name") == mark.NAME]

    def mark_text(self, xml):
        found = self.marks(xml)
        self.assertEqual(len(found), 1)
        return next(found[0].iter("Text")).text

    def test_stamp_is_in_the_free_strip_and_replaced_not_doubled(self):
        xml = product_label.render({"pn": "AN1", "qty": 1, "year": 2026, "lines": [("", "Antenna.")]})
        once = mark.stamp(xml, "auto", on=True)
        self.assertEqual(self.mark_text(once), "A " + self.today)
        obj = self.marks(once)[0]
        x = float(obj.find("ObjectLayout/DYMOPoint/X").text)
        self.assertGreater(x, 3.363)                         # праворуч від усіх об'єктів наших макетів
        self.assertAlmostEqual(x + float(obj.find("ObjectLayout/Size/Width").text), 0.2233333 + 3.203333, places=3)
        twice = mark.stamp(once, "file", on=True)
        self.assertEqual(self.mark_text(twice), "B " + self.today)
        self.assertEqual(self.marks(mark.stamp(twice, "file", on=False)), [])
        self.assertEqual(mark.stamp("<DieCutLabel/>", "file", on=True), "<DieCutLabel/>")   # старий формат — як є

    def test_every_label_gets_its_mark(self):
        (self.dir / "FT220407-01A.dymo").write_text(
            product_label.render({"pn": "FT220407-01A", "qty": 3, "year": 2025, "lines": []}), encoding="utf-8")
        r = self.client.get("/labels/serve/FT220407-01A/?qty=5")
        self.assertEqual(self.mark_text(r.content), "B " + self.today)
        self.assertIn("QTY: 5 PCS", r.content.decode())
        r = self.client.get("/labels/serve/FT220407-01A/?qty=5&origin=auto")    # кабель, щойно з шаблону
        self.assertEqual(self.mark_text(r.content), "A " + self.today)
        r = self.client.get("/labels/product/AN220213-01C/?qty=2")
        self.assertEqual(self.mark_text(r.content), "A " + self.today)
        order = SalesOrder.objects.create(source="digikey", order_number="102497269")
        from sales.models import SalesOrderLine
        SalesOrderLine.objects.create(order=order, product=self.product, sku_raw="AN220213-01C", qty=2)
        r = self.client.get(f"/labels/order/{order.pk}/")
        self.assertEqual(self.mark_text(r.content), "A " + self.today)
        ss = SalesSettings.get()
        ss.dymo_origin_mark = False
        ss.save()
        self.assertEqual(self.marks(self.client.get("/labels/serve/FT220407-01A/").content), [])
        self.assertEqual(self.marks(self.client.get("/labels/product/AN220213-01C/?qty=2").content), [])

    def test_antenna_text_typed_by_a_person_is_marked_e(self):
        product_label.save("AN220213-01C", {"description": "Multi-purpose UWB PCB antenna", "frequency": "0.370...6 GHz",
                                      "connector": "SMA Female"})
        self.assertEqual(product_label.build("AN220213-01C")["origin"], "auto")      # перевірено, але як на складі
        product_label.save("AN220213-01C", {"description": "UWB antenna, special batch"})
        self.assertEqual(product_label.build("AN220213-01C")["origin"], "edited")
        r = self.client.get("/labels/product/AN220213-01C/?qty=2")
        self.assertEqual(self.mark_text(r.content), "E " + self.today)

    def test_preview_setting_reaches_every_page(self):
        ss = SalesSettings.get()
        self.assertEqual((ss.dymo_print_preview, ss.dymo_origin_mark), ("preview", True))
        self.assertIn("PREVIEW = 'preview' !== 'direct'", self.client.get("/labels/").content.decode())
        ss.dymo_print_preview = "direct"
        ss.save()
        order = SalesOrder.objects.create(source="digikey", order_number="102437554")
        from sales.models import SalesOrderLine
        SalesOrderLine.objects.create(order=order, product=self.product, sku_raw="AN220213-01C", qty=2)
        for url in ("/labels/", "/admin/sales/salesorder/", f"/admin/sales/salesorder/{order.pk}/change/"):
            self.assertContains(self.client.get(url), "PREVIEW = 'direct' !== 'direct'", msg_prefix=url)


def loose_label(*lines):
    """.dymo іншого макета (без Copyright), як старі «ohne Logo» фільтри й адаптери."""
    objects = "".join(f"<TextObject><Name>T{i}</Name><FormattedText><LineTextSpan><TextSpan><Text>{line}</Text>"
                      f"</TextSpan></LineTextSpan></FormattedText></TextObject>" for i, line in enumerate(lines))
    return f"<DesktopLabel><DYMOLabel><DynamicLayoutManager><LabelObjects>{objects}</LabelObjects>" \
           f"</DynamicLayoutManager></DYMOLabel></DesktopLabel>"


class ProductKindTests(TestCase):
    """Один рушій етикеток з шаблону: фільтри (FT…) й інші товари — як антени; файлу немає — з шаблону."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True))
        self.filter = Product.objects.create(
            sku="FT220407-01A", name="Фільтр 2.7–3.65 ГГц", name_export="SMA band pass filter", category="rf_filter",
            tech_attributes={"Pass Band": "2.7GHz ~ 3.65GHz", "Filter Type": "Band Pass", "Termination": "SMA Female"})
        self.adapter = Product.objects.create(sku="AD-FME-M1", name_export="RF adapter RP FME female to U.FL, bulkhead",
                                              category="adapter")

    def test_kind_of(self):
        cases = [("AN220213-01C", ""), ("FT220407-01A", ""), ("X1", "RF Filters"), ("X2", "Antennas"),
                 ("CA-MHF1-MC1.13-175-MHF4", ""), ("CA-???", ""), ("AD-FME-M1", "adapter"), ("", "")]
        self.assertEqual([product_label.kind_of(sku, category) for sku, category in cases],
                         ["antenna", "filter", "filter", "antenna", "cable", "generic", "generic", ""])

    def test_filter_label_like_antenna(self):
        d = product_label.build("FT220407-01A", 3)
        self.assertEqual((d["kind"], d["kind_title"]), ("filter", "фільтра"))
        self.assertTrue(d["can_print"], d["issues"])
        self.assertEqual(d["lines"], [("", "SMA band pass filter."), ("Pass band: ", "2.7...3.65 GHz."),
                                      ("Connector type: ", "SMA Female.")])
        texts = [t.text for t in ET.fromstring(product_label.render(d)).iter("Text")]
        for text in ("P/N: FT220407-01A", "QTY: 3 PCS", "Pass band: 2.7...3.65 GHz.",
                     f"Copyright © 2009 - {timezone.localdate().year} Sevskiy GmbH. "):
            self.assertIn(text, texts)
        self.filter.tech_attributes = {"Stop Band": "680MHz ~ 915MHz", "Filter Type": "Band Stop"}
        self.filter.save()
        d = product_label.build("FT220407-01A")
        self.assertIn(("Stop band: ", "680...915 MHz."), d["lines"])
        levels = {i["text"].split(" — ")[0]: i["level"] for i in d["issues"]}
        self.assertEqual(levels.get("Немає роз'єму"), "info")              # у фільтра роз'єм — за бажанням
        self.filter.tech_attributes = {}
        self.filter.save()
        levels = {i["text"].split(" — ")[0]: i["level"] for i in product_label.build("FT220407-01A")["issues"]}
        self.assertEqual(levels.get("Немає частоти"), "warn")               # а смуга — обов'язково

    def test_old_filter_files_are_read(self):
        (self.dir / "FT220407-01A.dymo").write_text(old_label("FT220407-01A", ["Description: RF filter SMA."]),
                                                    encoding="utf-8")
        self.assertEqual(product_label.read_file("FT220407-01A")["description"], "RF filter SMA")
        (self.dir / "FT220413-01A -ohne Logo.dymo").write_text(loose_label(
            "Description: SMA Band Pass Filter.", "Pass band: 4600 to 6000 MHz.", "P/N: 220413", "QTY: 1 PCS"),
            encoding="utf-8")
        old = product_label.read_file("FT220413-01A")
        self.assertEqual((old["standard"], old["description"], old["frequency"], old["band"]),
                         (False, "SMA Band Pass Filter", "4600...6000 MHz", "pass"))
        d = product_label.build("FT220413-01A")                         # товару немає — дані зі старого файлу
        self.assertEqual(d["kind"], "filter")
        self.assertTrue(d["can_print"], d["issues"])
        self.assertIn(("Pass band: ", "4600...6000 MHz."), d["lines"])

    def test_generic_product(self):
        d = product_label.build("AD-FME-M1", 2)
        self.assertEqual(d["kind"], "generic")
        self.assertTrue(d["can_print"], d["issues"])
        self.assertEqual(d["lines"], [("", "RF adapter RP FME female to U.FL, bulkhead.")])
        self.assertFalse([i for i in d["issues"] if i["level"] in ("warn", "error")], d["issues"])
        long_text = "Universal RF adapter " + " ".join(["SMA female to U.FL"] * 5)        # 3 рядки — можна
        self.assertTrue(product_label.build("AD-FME-M1", edits={"description": long_text})["can_print"])
        too_long = " ".join(["Universal RF adapter SMA female to U.FL"] * 4)
        self.assertFalse(product_label.build("AD-FME-M1", edits={"description": too_long})["can_print"])
        # товару немає на складі, лише файл іншого макета (як AD-FME-…) — опис з його текстів
        (self.dir / "AD-OLD-1.dymo").write_text(loose_label(
            "RF adapter", "Qty: 1 PCS", "RP FME Female to U.FL (base) RF, bulkhead", "P/N: AD-OLD-1 B7/16"),
            encoding="utf-8")
        d = product_label.build("AD-OLD-1")
        self.assertEqual(d["fields"]["description"]["value"], "RF adapter RP FME Female to U.FL (base) RF, bulkhead")
        self.assertTrue(d["can_print"], d["issues"])

    def test_general_rule_template_or_file(self):
        from labels_app.views import uses_template
        self.assertEqual([uses_template(kind, has_file, source) for kind, has_file, source in (
            ("generic", False, "generate"), ("generic", True, "generate"), ("filter", True, "generate"),
            ("filter", True, "file"), ("filter", False, "file"), ("antenna", True, "generate"), ("", False, "generate"))],
            [True, False, True, False, True, True, False])

    def test_every_product_has_a_print_button(self):
        r = self.client.get("/admin/inventory/product/")
        self.assertContains(r, 'data-svl="generic" data-sku="AD-FME-M1"')
        self.assertContains(r, 'data-svl="filter" data-sku="FT220407-01A"')
        self.assertContains(r, "PREVIEW = 'preview' !== 'direct'")        # спільний друк: перегляд, копії, позначка
        order = SalesOrder.objects.create(source="digikey", order_number="102437554")
        from sales.models import SalesOrderLine
        SalesOrderLine.objects.create(order=order, product=self.adapter, sku_raw="AD-FME-M1", qty=2)
        r = self.client.get(f"/admin/sales/salesorder/{order.pk}/change/")
        self.assertContains(r, 'data-svl="generic" data-sku="AD-FME-M1"')
        self.assertContains(r, "🧩 з шаблону товару")
        r = self.client.get("/labels/product/AD-FME-M1/?qty=2")
        self.assertEqual(r.status_code, 200)
        texts = [t.text for t in ET.fromstring(r.content).iter("Text")]
        self.assertIn("RF adapter RP FME female to U.FL, bulkhead.", texts)
        self.assertIn("QTY: 2 PCS", texts)
        r = self.client.get("/labels/product/check/", {"sku": "FT220407-01A"})
        self.assertEqual((r.json()["kind_title"], r.json()["field_names"]["frequency"]),
                         ("фільтра", "Смуга (Pass / Stop band)"))

    def test_order_list_marks_labels_without_file(self):
        """Список замовлень: кнопка етикетки, якої немає в базі (буде з шаблону), — 🧩 і інший колір."""
        from django.contrib.admin.sites import site
        from sales.models import SalesOrderLine
        (self.dir / "FT220407-01A.dymo").write_text(old_label("FT220407-01A", ["RF filter SMA."]), encoding="utf-8")
        order = SalesOrder.objects.create(source="digikey", order_number="102437554")
        SalesOrderLine.objects.create(order=order, product=self.adapter, sku_raw="AD-FME-M1", qty=2)
        SalesOrderLine.objects.create(order=order, product=self.filter, sku_raw="FT220407-01A", qty=1)
        with self.settings(LABELS_DIR=self.dir):                          # колонка шукає файли сама
            html = site._registry[SalesOrder].label_buttons_list(order)
        no_file = html[html.index('data-sku="AD-FME-M1"'):].split("</button>")[0]
        with_file = html[html.index('data-sku="FT220407-01A"'):].split("</button>")[0]
        self.assertIn("🧩 з шаблону — файлу в базі немає", no_file)
        self.assertIn("AD-FME-M1 🧩", no_file)
        self.assertIn("📄 файл з бази", with_file)
        self.assertNotIn("🧩", with_file)
        r = self.client.get("/admin/sales/salesorder/")                  # картки: кнопки будує JS з /labels/status/
        self.assertContains(r, "if (_tmpl) a.classList.add('sv-lbl-tmpl');")
        status = self.client.get("/labels/status/?skus=AD-FME-M1").json()["AD-FME-M1"]
        self.assertEqual((status["found"], status["file"]), (True, False))


def _png(color=(30, 60, 140)):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(out, "PNG")
    return out.getvalue()


class OrderLabelPhotoTests(TestCase):
    """Фото артикулів на етикетці замовлення: праворуч від списку, до 4 позицій, налаштування й «для цього друку»."""

    def setUp(self):
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True))
        self.order = SalesOrder.objects.create(source="digikey", order_number="102635355", addr_country="SE")
        self.styles = []
        def fake(p, style="outline"):
            self.styles.append(style)
            return _png() if p is not None and p.image_url else None
        photo = mock.patch.object(order_label, "label_photo", side_effect=fake)
        photo.start()
        self.addCleanup(photo.stop)

    def add(self, sku, qty=1, image=True):
        from sales.models import SalesOrderLine
        product = Product.objects.create(sku=sku, name=sku,
                                         image_url=f"https://example.com/{sku}.jpg" if image else "")
        SalesOrderLine.objects.create(order=self.order, product=product, sku_raw=sku, qty=qty)

    def objects(self, data):
        root = ET.fromstring(order_label.render(data).encode("utf-8"))
        images = [o for o in root.iter("ImageObject")]
        numbers = [o for o in root.iter("TextObject") if o.findtext("Name").startswith("MinervaPhotoNo")]
        width = float(root.find(".//TextObject[Name='ITextObject1']/ObjectLayout/Size/Width").text)
        return images, numbers, width

    def test_one_photo_beside_the_list(self):
        self.add("AN220201-04A")
        data = order_label.build(self.order, photos=True)
        self.assertEqual(data["photo_info"], {"on": True, "shown": 1, "available": 1, "positions": 1, "max": 4,
                                              "too_long": False, "style": "outline"})
        images, numbers, width = self.objects(data)
        self.assertEqual([o.findtext("Name") for o in images], ["MinervaPhoto1"])
        self.assertEqual(numbers, [])                                   # одне фото — без номера
        self.assertAlmostEqual(width, order_label.TEXT_W - order_label.TEXT_H - order_label.PHOTO_GAP, places=3)
        x = float(images[0].find("ObjectLayout/DYMOPoint/X").text)
        w = float(images[0].find("ObjectLayout/Size/Width").text)
        self.assertAlmostEqual(x + w + order_label.PHOTO_PAD, order_label.LIST_X + order_label.TEXT_W, places=3)
        self.assertEqual(data["lines"], ["1. AN220201-04A × 1"])
        self.assertEqual(data["font_size"], 12)                         # список у вужчому блоці не дрібнішає

    def test_four_photos_in_a_grid_with_numbers_and_skip_missing(self):
        for n in range(4):
            self.add(f"AN2202{n:02d}-01A", image=n != 2)
        data = order_label.build(self.order, photos=True)
        images, numbers, _w = self.objects(data)
        self.assertEqual([o.findtext("Name") for o in images], ["MinervaPhoto1", "MinervaPhoto2", "MinervaPhoto4"])
        self.assertEqual([next(o.iter("Text")).text for o in numbers], ["1", "2", "4"])
        self.assertEqual((data["photo_info"]["shown"], data["photo_info"]["available"]), (3, 3))

    def fits(self, data):
        """Кожен рядок вміщується в ширину списку тим шрифтом, яким його друкуємо."""
        per_line = order_label._per_line(data["text_w"], data["font_size"])
        return all(len(line) <= per_line for line in data["lines"])

    def test_long_skus_beside_photos_get_smaller_font_not_cut(self):
        """Три кабелі з фото (2 × 2): список удвічі вужчий — шрифт менший, а не обрізаний артикул."""
        for sku in ("CA-MHF4-MC1.13-150", "CA-MHF4-MC1.13-075", "CA-MHF4-MC1.13-100"):
            self.add(sku)
        data = order_label.build(self.order, photos=True)
        self.assertEqual(len(data["photos"]), 3)
        self.assertLess(data["font_size"], 12)                          # було 12 і «…-15» обрізано
        self.assertTrue(self.fits(data), data)
        self.assertFalse(data["photo_info"]["too_long"])

    def test_too_long_skus_go_without_photos(self):
        for n in range(3):
            self.add(f"CA-SMA-MALE-RG316-DOUBLE-SHIELD-{n:02d}-1500MM")
        data = order_label.build(self.order, photos=True)
        self.assertEqual((data["photos"], data["text_w"]), ([], order_label.TEXT_W))
        self.assertTrue(data["photo_info"]["too_long"])
        self.assertTrue(self.fits(data), data)

    def test_no_photos_over_four_positions_or_when_off(self):
        for n in range(5):
            self.add(f"AN2202{n:02d}-01A")
        data = order_label.build(self.order, photos=True)
        self.assertEqual((data["photos"], data["text_w"]), ([], order_label.TEXT_W))
        self.assertEqual(data["photo_info"]["positions"], 5)
        self.order.lines.all().delete()
        self.add("AN220201-04A")
        self.assertEqual(order_label.build(self.order, photos=False)["photos"], [])
        ss = SalesSettings.get()
        self.assertTrue(ss.order_label_photos)                         # за замовчуванням — так
        self.assertEqual(len(order_label.build(self.order)["photos"]), 1)
        ss.order_label_photos = False
        ss.save()
        self.assertEqual(order_label.build(self.order)["photos"], [])

    def test_view_param_and_header_for_preview(self):
        self.add("AN220201-04A")
        ss = SalesSettings.get()
        ss.order_label_photos = False
        ss.save()
        r = self.client.get(f"/labels/order/{self.order.pk}/")
        self.assertNotIn(b"<ImageObject>", r.content)
        self.assertEqual(json.loads(r["X-Minerva-Photos"]),
                         {"on": False, "shown": 0, "available": 1, "positions": 1, "max": 4, "too_long": False,
                          "style": "outline"})
        r = self.client.get(f"/labels/order/{self.order.pk}/?photos=1")    # лише для цього друку
        self.assertIn(b"<Name>MinervaPhoto1</Name>", r.content)
        self.assertTrue(json.loads(r["X-Minerva-Photos"])["on"])
        self.assertNotIn(b"<!--", r.content)                           # коментарів DYMO не приймає
        page = self.client.get(f"/admin/sales/salesorder/{self.order.pk}/change/")
        self.assertContains(page, "X-Minerva-Photos")                  # вікно перегляду читає заголовок
        self.assertContains(page, "🖼 Фото артикулів")
        self.assertContains(page, "name=\"svl-style\"")                 # «✏️ Контур / ◐ Сіре» для цього друку

    def test_photo_style_setting_and_param(self):
        self.add("AN220201-04A")
        self.assertEqual(order_label.build(self.order, photos=True)["photo_info"]["style"], "outline")
        self.assertEqual(self.styles[-1], "outline")                    # за замовчуванням — контур
        ss = SalesSettings.get()
        ss.order_label_photo_style = "gray"
        ss.save()
        self.assertEqual(order_label.build(self.order, photos=True)["photo_info"]["style"], "gray")
        r = self.client.get(f"/labels/order/{self.order.pk}/?photos=1&style=outline")
        self.assertEqual((json.loads(r["X-Minerva-Photos"])["style"], self.styles[-1]), ("outline", "outline"))
        r = self.client.get(f"/labels/order/{self.order.pk}/?photos=1&style=bogus")    # невідоме — як у налаштуваннях
        self.assertEqual(json.loads(r["X-Minerva-Photos"])["style"], "gray")

    def test_list_text_is_fitted_by_dymo(self):
        """Список — AlwaysFit: якщо текст не вміщується (метрики шрифту DYMO, «✏️ Правки»), DYMO сам зменшує його;
        висота рівно під рядки — більшим за підібраний розмір він не стане."""
        for sku in ("CA-MHF4-MC1.13-150", "CA-MHF4-MC1.13-075"):
            self.add(sku)
        data = order_label.build(self.order, photos=True)
        root = ET.fromstring(order_label.render(data).encode("utf-8"))
        obj = root.find(".//TextObject[Name='ITextObject1']")
        self.assertEqual([e.text for e in obj.iter("FitMode")], ["AlwaysFit", "AlwaysFit"])
        height = float(obj.find("ObjectLayout/Size/Height").text)
        self.assertAlmostEqual(height, 2 * order_label.LINE_EM * data["font_size"] / 72, places=3)
        self.assertAlmostEqual(float(obj.find("ObjectLayout/Size/Width").text), data["text_w"], places=3)


class OrderLabelPhotoFileTests(TestCase):
    """label_photo: фото з картки → PNG (контур або сіре) з білим фоном, кеш, недоступне — None."""

    def setUp(self):
        self.media = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = self.settings(MEDIA_ROOT=str(self.media))
        override.enable()
        self.addCleanup(override.disable)

    def test_outline_draws_rims_not_fill(self):
        """Контур: велика темна площа — лише обвідка (середина біла), тонкий темний дріт — суцільний, фон білий."""
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (480, 480), (246, 246, 246))
        draw = ImageDraw.Draw(im)
        draw.rectangle((60, 60, 300, 300), fill=(15, 15, 15))           # корпус — велика темна площа
        draw.line((360, 40, 360, 440), fill=(15, 15, 15), width=4)      # дріт — 2 px на 240
        out = io.BytesIO()
        im.save(out, "PNG")
        with Image.open(io.BytesIO(order_label._prepare(out.getvalue(), "outline"))) as got:
            self.assertEqual(got.size, (240, 240))
            self.assertEqual(got.getpixel((90, 90)), 255)               # середина корпусу — не залита
            self.assertEqual(got.getpixel((31, 90)), 0)                 # обвідка
            self.assertEqual(got.getpixel((180, 120)), 0)               # дріт — суцільна лінія
            self.assertEqual(got.getpixel((10, 10)), 255)               # фон
            black = sum(1 for v in got.getdata() if v < 128) / (240 * 240)
            self.assertLess(black, 0.15)                                # не пляма: корпус — ~25 % площі

    def test_prepares_and_caches(self):
        from PIL import Image, ImageDraw
        from django.core.files.base import ContentFile
        im = Image.new("RGB", (900, 600), (244, 244, 244))
        ImageDraw.Draw(im).rectangle((300, 200, 600, 400), fill=(20, 110, 60))
        out = io.BytesIO()
        im.save(out, "JPEG")
        product = Product.objects.create(sku="AN220201-04A", name="x")
        product.image.save("a.jpg", ContentFile(out.getvalue()), save=True)
        png = order_label.label_photo(product, "gray")
        with Image.open(io.BytesIO(png)) as got:
            self.assertEqual(got.format, "PNG")
            self.assertEqual(got.mode, "L")
            self.assertLessEqual(max(got.size), order_label.PHOTO_PX)
            self.assertEqual(got.getpixel((2, 2)), 255)                 # світлий фон — чисто білий
            self.assertLess(got.getpixel((got.size[0] // 2, got.size[1] // 2)), 128)
        from inventory import thumbs
        with mock.patch.object(thumbs, "_source_bytes", side_effect=AssertionError("кеш не спрацював")):
            self.assertEqual(order_label.label_photo(product, "gray"), png)
        self.assertNotEqual(order_label.label_photo(product), png)      # контур — свій кеш
        self.assertIsNone(order_label.label_photo(Product.objects.create(sku="NOPHOTO", name="y")))
        broken = Product.objects.create(sku="BROKEN", name="z", image_url="https://example.com/x.jpg")
        with mock.patch.object(thumbs, "_source_bytes", side_effect=OSError("network")) as fetch:
            self.assertIsNone(order_label.label_photo(broken))
            self.assertIsNone(order_label.label_photo(broken))          # невдача запам'ятована
            self.assertEqual(fetch.call_count, 1)


class CustomFieldTests(TestCase):
    """✍️ Свої поля етикетки (LabelField): для артикула, артикула для клієнта, усіх товарів клієнта."""

    def setUp(self):
        from crm.models import Customer
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(label_views, "LABELS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        from config.models import SystemSettings
        ss = SystemSettings.objects.get_or_create(pk=1)[0]
        ss.is_onboarding_complete = True
        ss.save()
        self.user = User.objects.create_user("staff", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.product = Product.objects.create(
            sku="AN110206-01S", name_export="Internal PCB Antenna for LTE Applications", category="antenna")
        self.brita = Customer.objects.create(name="Max", company="BRITA SE", email="max@brita.example")
        self.other = Customer.objects.create(name="Anna", company="Other GmbH", email="anna@other.example")
        self.order = SalesOrder.objects.create(source="other", order_number="BR-2026-06", email="max@brita.example",
                                               order_date=timezone.localdate().replace(day=2))
        self.foreign = SalesOrder.objects.create(source="other", order_number="OT-1", email="anna@other.example")
        # сигнал CRM міг створити свого клієнта за email — прив'язуємо замовлення до потрібних
        SalesOrder.objects.filter(pk=self.order.pk).update(customer_key=self.brita.external_key)
        SalesOrder.objects.filter(pk=self.foreign.pk).update(customer_key=self.other.external_key)
        self.order.refresh_from_db()
        self.foreign.refresh_from_db()

    def field(self, **kw):
        from labels_app.models import LabelField
        return LabelField.objects.create(**{"sku": "AN110206-01S", "value": "x", **kw})

    def texts(self, data):
        return [prefix + value for prefix, value in data["lines"]]

    def test_article_field_goes_after_the_automatic_lines(self):
        self.field(value="To be soldered to the main PCB.")
        data = product_label.build("AN110206-01S", 200)
        self.assertEqual(self.texts(data), ["Internal PCB Antenna for LTE Applications.",
                                            "To be soldered to the main PCB."])
        self.assertEqual(data["line_kinds"], ["", "custom"])
        self.assertEqual(data["origin"], "edited")
        self.assertEqual(data["custom"][0]["scope"], "sku")
        root = ET.fromstring(product_label.render(data).encode("utf-8"))
        self.assertIn("To be soldered to the main PCB.", [t.text for t in root.iter("Text")])

    def test_start_place_and_name_prefix(self):
        self.field(name="Customer P/N", value="4711", place="start")
        data = product_label.build("AN110206-01S", 1)
        self.assertEqual(self.texts(data)[0], "Customer P/N: 4711")

    def test_customer_fields_only_on_that_customers_orders(self):
        self.field(name="BRITA Mat.-Nr.", value="123456", customer=self.brita)
        self.field(sku="", name="PO", value="{order}", customer=self.brita)
        mine = product_label.build("AN110206-01S", 1, order=self.order)
        self.assertIn("BRITA Mat.-Nr.: 123456", self.texts(mine))
        self.assertIn("PO: BR-2026-06", self.texts(mine))
        self.assertEqual({c["scope"] for c in mine["custom"]}, {"sku_customer", "customer"})
        self.assertEqual(mine["customer"]["name"], "BRITA SE")
        for data in (product_label.build("AN110206-01S", 1, order=self.foreign), product_label.build("AN110206-01S", 1)):
            self.assertEqual(data["custom"], [])
            self.assertNotIn("PO: BR-2026-06", self.texts(data))

    def test_placeholders_are_filled_and_checked(self):
        self.field(value="{customer} · {qty} pcs · {date} · {pn} · {order_date}")
        data = product_label.build("AN110206-01S", 200, order=self.order)
        today = timezone.localdate()
        self.assertEqual(data["custom"][0]["text"],
                         f"BRITA SE · 200 pcs · {today:%d.%m.%Y} · AN110206-01S · {self.order.order_date:%d.%m.%Y}")
        self.field(value="PO {po} / {order}")
        data = product_label.build("AN110206-01S", 1)
        warns = " | ".join(i["text"] for i in data["issues"] if i["level"] == "warn")
        self.assertIn("{po} — такої підстановки немає", warns)
        self.assertIn("{order} — порожньо (етикетка не із замовлення)", warns)

    def test_long_value_wraps_into_lines(self):
        self.field(value="Store dry and away from direct sunlight, keep the antenna in its bag until assembly")
        data = product_label.build("AN110206-01S", 1)
        custom = [line for line, kind in zip(self.texts(data), data["line_kinds"]) if kind == "custom"]
        self.assertEqual(len(custom), 2)
        self.assertTrue(all(len(line) <= product_label.LINE_MAX for line in custom))

    def test_more_than_four_lines_shrink_text_more_than_six_block(self):
        for i in range(3):
            self.field(value=f"Line {i}", position=i)
        data = product_label.build("AN110206-01S", 1)           # опис + 3 своїх = 4: як було
        self.assertFalse(data["fit"])
        self.field(value="Line 3", position=3)
        data = product_label.build("AN110206-01S", 1)           # 5 рядків — DYMO зменшить шрифт
        self.assertTrue(data["fit"] and data["can_print"])
        self.assertEqual(data["font"], 6.9)
        self.assertTrue(any("зменшить шрифт" in i["text"] for i in data["issues"] if i["level"] == "info"))
        root = ET.fromstring(product_label.render(data).encode("utf-8"))
        block = next(o for o in root.iter("TextObject") if o.findtext("Name") == "ITextObject1")
        self.assertEqual([f.text for f in block.iter("FitMode")], ["AlwaysFit", "AlwaysFit"])
        others = [o for o in root.iter("TextObject") if o.findtext("Name") != "ITextObject1"]
        self.assertTrue(all(f.text == "AlwaysFit" for o in others for f in o.iter("FitMode")))
        for i in (4, 5):
            self.field(value=f"Line {i}", position=i)
        data = product_label.build("AN110206-01S", 1)           # 7 рядків — не вміщується
        self.assertFalse(data["can_print"])

    def test_clean_fields_without_customer_keeps_only_article_scope(self):
        raw = [{"name": " Lot: ", "value": "  A  1 ", "scope": "customer", "place": "start", "id": "5"},
               {"name": "", "value": ""}, "bad", {"value": "x", "place": "middle"}]
        self.assertEqual(product_label.clean_fields(raw), [
            {"id": 5, "name": "Lot", "value": "A 1", "place": "start", "scope": "sku"},
            {"id": None, "name": "", "value": "x", "place": "end", "scope": "sku"}])
        self.assertEqual(len(product_label.clean_fields([{"value": str(i)} for i in range(10)])),
                         product_label.CUSTOM_MAX)

    def test_field_needs_article_or_customer(self):
        from django.db import IntegrityError, transaction
        from labels_app.models import LabelField
        with self.assertRaises(IntegrityError), transaction.atomic():
            LabelField.objects.create(sku="", value="x")

    def test_check_shows_unsaved_fields_and_save_keeps_them(self):
        from labels_app.models import LabelField
        custom = [{"name": "", "value": "To be soldered to the main PCB.", "scope": "sku", "place": "end"},
                  {"name": "PO", "value": "{order}", "scope": "customer", "place": "start"}]
        r = self.client.get("/labels/product/check/", {"sku": "AN110206-01S", "qty": 200, "order": self.order.pk,
                                                       "custom": json.dumps(custom)})
        d = r.json()
        self.assertEqual(d["lines"][0], ["", "PO: BR-2026-06"])
        self.assertFalse(d["ready"])
        self.assertFalse(LabelField.objects.exists())
        r = self.client.post("/labels/product/save/", json.dumps(
            {"sku": "AN110206-01S", "qty": 200, "order": self.order.pk, "custom": custom}), content_type="application/json")
        self.assertTrue(r.json()["ok"], r.content)
        fields = {(f.sku, f.customer_id, f.value) for f in LabelField.objects.all()}
        self.assertEqual(fields, {("AN110206-01S", None, "To be soldered to the main PCB."),
                                  ("", self.brita.pk, "{order}")})
        # файл етикетки — з тими самими рядками без вікна
        xml = self.client.get(f"/labels/product/AN110206-01S/?qty=200&order={self.order.pk}").content.decode("utf-8")
        self.assertIn("<Text>PO: BR-2026-06</Text>", xml)
        self.assertIn("<Text>To be soldered to the main PCB.</Text>", xml)
        # прибрали поле у вікні — його немає й у базі; поле іншого клієнта не зачіпається
        foreign = LabelField.objects.create(sku="", customer=self.other, value="Other")
        saved = r.json()["custom"]
        keep = [dict(c) for c in saved if c["scope"] == "sku"]
        self.client.post("/labels/product/save/", json.dumps(
            {"sku": "AN110206-01S", "qty": 200, "order": self.order.pk, "custom": keep}), content_type="application/json")
        self.assertEqual(set(LabelField.objects.values_list("value", flat=True)),
                         {"To be soldered to the main PCB.", "Other"})
        self.assertTrue(LabelField.objects.filter(pk=foreign.pk).exists())

    def test_customer_comes_from_the_order_not_from_the_window(self):
        from labels_app.models import LabelField
        custom = [{"value": "Lot 7", "scope": "customer"}]
        r = self.client.post("/labels/product/save/", json.dumps(
            {"sku": "AN110206-01S", "qty": 1, "custom": custom}), content_type="application/json")
        self.assertTrue(r.json()["ok"])
        f = LabelField.objects.get()
        self.assertEqual((f.sku, f.customer_id), ("AN110206-01S", None))

    def test_saving_without_custom_keeps_stored_fields(self):
        from labels_app.models import LabelField
        self.field(value="Keep me")
        r = self.client.post("/labels/product/save/", json.dumps({"sku": "AN110206-01S", "qty": 1}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(list(LabelField.objects.values_list("value", flat=True)), ["Keep me"])
