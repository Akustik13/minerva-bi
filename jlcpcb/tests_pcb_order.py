"""🟩 Нове замовлення плати (admin_gerber.py), 🔁 повторне замовлення й ✖ скасування (services/reorder.py),
🖼 картинки плати (services/previews.py), трек-номер V2 (services/tracking.py), параметри й ціна (pcb_options.py,
calc.py), коди помилок (jlc_errors.py), 🧪 перевірка замовлення плати (selftest.py). JLCPCB — фейк, без мережі."""
import base64
import io
import json
import os
import time
import zipfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from jlcpcb.models import JLCConfig, JLCDraft, JLCOrder
from jlcpcb.services import (calc, jlc_errors, own_gerber, pcb_options, pcb_pictures, previews, reorder,
                             selftest, tracking, wizard)
from jlcpcb.services.api import KEEP_RAW_KEYS, JLCAPIError, fetch_order_raw, merge_raw
from jlcpcb.tests_wizard import Base, FakeJLC, gerber

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
PNG_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()
ADDRESS = {"firstName": "Slava", "lastName": "P", "streetAddress": "Str. 1", "city": "Berlin",
           "province": "Berlin", "postalCode": "10115", "country": "DE", "cellOrMobileNumber": "+49 1"}


def gerber_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("board.GTL", "G04 top*")
    return buf.getvalue()


def calc_answer(checked=True) -> dict:
    """Відповідь calculate з назвами полів за документацією JLCPCB (checked — JLCPCB позначив строк, з яким рахував)."""
    answer = {
        "priceWithoutFreight": "12.40", "orderTotalWeight": 210,
        "pcbCostInfo": {"stencilFee": "5.00", "projectFee": "2.00", "mysteryFee": "1.10", "weight": 200,
                        "chargeWeight": 250, "totalFee": "8.10", "testsFee": "0"},
        "shipList": [{"options": "DHL_EXPRESS", "showOptions": "DHL Express", "cost": "18.95", "day": "3-5",
                      "tariffMoney": "0"},
                     {"options": "GLOBAL_STANDARD", "showOptions": "Global Standard", "cost": "6.10", "day": "10-15"}],
        "achieveDateList": [{"achieveName": "24 hours", "achieveDate": 24, "achievePrice": "8"},
                            {"achieveName": "2 days", "achieveDate": 48, "achievePrice": "0",
                             "achieveChecked": "checked"}],
        "serviceConfigInfoList": [
            {"serviceConfigCode": "MVHC", "serviceConfigShow": "Min via hole size/diameter",
             "configOptionInfoList": [{"configOptionShow": "0.3mm/(0.4/0.45mm)", "defaultOption": True},
                                      {"configOptionShow": "0.25mm/(0.35/0.4mm)"}]},
            {"serviceConfigCode": "XYZ", "serviceConfigShow": "Something new",
             "configOptionInfoList": [{"configOptionShow": "No", "defaultOption": True},
                                      {"configOptionShow": "Yes"}]},
            {"serviceConfigCode": "EMPTY", "configOptionInfoList": []}],
        "serviceConfigFeeInfo": [{"serviceConfigCode": "XYZ", "serviceConfigShow": "Something new",
                                  "serviceFee": "3.5", "configOptionShow": "Yes"},
                                 {"serviceConfigCode": "MVHC", "serviceFee": "0"}],
        "gerberTop": PNG_URI, "gerberBottom": "",
    }
    if not checked:
        answer["achieveDateList"][1].pop("achieveChecked")
    return answer


class RichJLC(FakeJLC):
    """+ перевірка Gerber з картинками, ціна з документованими полями, матеріали, стекапи, V2, повтор, скасування."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.status, self.express, self.v2_fail, self.busy, self.checked = 3, "", False, 0, True
        self.quotes, self.repeats, self.cancels, self.downloads = [], [], [], []

    def upload_gerber_bytes(self, data, name):
        self.uploads += 1
        return f"fk-{self.uploads}"

    def get_pcb_audit(self, key):
        if self.busy:
            self.busy -= 1
            raise JLCAPIError("API error 2501: audit is running", code=2501)
        return {"stencilLayer": 4, "setWidth": 50.5, "setLength": 40, "url": "https://jlcpcb.com/viewer?id=1",
                "gerberTop": PNG_URI, "gerberBottom": PNG_URI,
                "technologyDiscernRecordResult": {"red": [], "yellow": ["Min trace 0.09 mm"], "green": []}}

    def calculate_quote(self, file_key, pcb_param, achieve_date=None, country=None, post_code=None, **kw):
        self.quotes.append({"pcb": pcb_param, "achieve": achieve_date, "country": country})
        return calc_answer(self.checked)

    def get_plate_brands(self, **kw):
        return [{"orderPlateBrand": "Shengyi", "orderPlateBrandModel": "S1000H", "tagValue": "FR-4 TG155"},
                {"orderPlateBrand": "NO", "orderPlateBrandModel": "", "tagValue": "FR4-Standard TG 135-140"},
                {"orderPlateBrand": "NO", "orderPlateBrandModel": "", "tagValue": "FR4-Standard TG 135-140"},
                {"orderPlateBrand": "NO", "orderPlateBrandModel": "", "tagValue": "FR-4 TG170"}]

    def get_impedance_templates(self, **kw):
        return [{"impedanceTemplateCode": "JLC04161H-7628", "templateName": "JLC04161H-7628",
                 "iaminationList": [{"iaminationType": 1, "content": "L1 0.035mm"},
                                    {"iaminationType": 2, "content": "7628 0.2104mm"},
                                    {"iaminationType": 3, "content": "Core 1.065mm"}]},
                {"impedanceTemplateCode": "OFF", "enableFlag": False}]

    def get_pcb_order_v2(self, batch):
        if self.v2_fail:
            raise JLCAPIError("API error 1007: no permission", code=1007)
        return {"expressNo": self.express, "shippingMethod": "DHL_EXPRESS",
                "orderAddress": {"city": "Berlin", "province": "Berlin", "firstName": "Slava"},
                "pcbOrderInfoDataList": [{
                    "orderAccessId": "acc-1", "orderCode": "Y3423", "batchNum": batch, "stencilLayer": 4,
                    "stencilPly": 1.6, "stencilWidth": 50.5, "stencilLength": 40, "stencilCounts": 5,
                    "adornColor": "Red", "adornPut": "ENIG-RoHS", "goldThickness": 1, "cuprumThickness": 1,
                    "insideCuprumThickness": 0.5, "gerberName": "LNA_4L", "gerberFileUrl": "/file/gerber/LNA_4L",
                    "orderStatus": self.status,
                    "serviceConfigVos": [{"serviceConfigCode": "FT155", "configOptionShow": "FR-4 TG170"}]}]}

    def download_file(self, url, timeout=60):
        self.downloads.append(url)
        return gerber_zip(), "application/zip", "LNA_4L.zip"

    def repeat_order(self, batch_num, items, shipping_address, shipping_method, tax_vat_number="",
                     billing_address=None):
        self.repeats.append({"batch": batch_num, "items": items, "addr": shipping_address,
                             "ship": shipping_method, "vat": tax_vat_number})
        return {"newBatchNum": "W2026120900000099", "successCount": len(items), "failCount": 0,
                "resultList": [{"originalOrderAccessId": i["orderAccessId"], "successFlag": True} for i in items]}

    def cancel_order(self, batch_num, access_ids):
        self.cancels.append((batch_num, list(access_ids)))
        return True


class RichBase(Base):
    def setUp(self):
        super().setUp()
        from core.shared_cache import cache
        cache.clear()
        self.jlc = RichJLC()
        old = wizard.AUDIT_WAITS
        wizard.AUDIT_WAITS = (0, 0)
        self.addCleanup(setattr, wizard, "AUDIT_WAITS", old)
        old_p = previews.AUDIT_WAITS
        previews.AUDIT_WAITS = (0,) * len(old_p)
        self.addCleanup(setattr, previews, "AUDIT_WAITS", old_p)

    def viewer(self):
        u = User.objects.create_user("vera", "v@x.y", "p", is_staff=True)
        u.profile.role = "readonly"
        u.profile.allowed_modules = ["jlcpcb"]
        u.profile.save()
        return u

    def order(self, batch="W2026120900000077", **kw):
        return JLCOrder.objects.create(jlc_order_id=batch, jlc_order_number=batch, quantity=5,
                                       order_type=kw.pop("order_type", JLCOrder.OrderType.PCB),
                                       local_status=kw.pop("local_status", JLCOrder.LocalStatus.REVIEWED),
                                       description="LNA_4L", **kw)


# ── Параметри плати й ціна ───────────────────────────────────────────────────

class OptionsTests(SimpleTestCase):
    def test_free_material_and_jlcpcb_option_texts_are_kept(self):
        v, errors = pcb_options.parse({"tg": "  FR-4   TG170 ", "brand": "Shengyi", "mvhc": "0.1mm/(0.2/0.25mm)",
                                       "pcbColor": 9})
        self.assertEqual((v["tg"], v["brand"], v["mvhc"]), ("FR-4 TG170", "Shengyi", "0.1mm/(0.2/0.25mm)"))
        self.assertEqual(v["pcbColor"], 0, "невідомий колір — за замовчуванням")
        self.assertEqual(len(errors), 1)
        self.assertIn("Колір маски", errors[0])

    def test_standard_material_and_no_brand_are_not_sent(self):
        p, errors = pcb_options.clean({"tg": "FR4-Standard TG 135-140", "brand": "NO"})
        self.assertEqual(errors, [])
        codes = [s["serviceConfigCode"] for s in p["serviceConfigVos"]]
        self.assertNotIn("FT155", codes)
        self.assertNotIn("OR_BR", codes)
        p, _ = pcb_options.clean({"tg": "FR-4 TG170", "brand": "Shengyi"})
        vos = {s["serviceConfigCode"]: s["configOptionShow"] for s in p["serviceConfigVos"]}
        self.assertEqual((vos["FT155"], vos["OR_BR"]), ("FR-4 TG170", "Shengyi"))

    def test_dynamic_options_only_changed_and_not_site_only(self):
        p, _ = pcb_options.clean({"services": json.dumps({
            "XYZ": {"value": "Yes", "default": "No", "show": "Something new"},
            "ABC": {"value": "No", "default": "No"},
            "BVH": {"value": "Yes", "default": "No"}})})
        codes = [s["serviceConfigCode"] for s in p["serviceConfigVos"]]
        self.assertEqual(codes, ["XYZ"])
        self.assertEqual(p["serviceConfigVos"][0]["serviceConfigShow"], "Something new")

    def test_rules_like_jlcpcb(self):
        _, errors = pcb_options.clean({"thickness": 0.4, "surfaceFinish": pcb_options.HASL_FREE})
        self.assertIn("Товщина 0,4 мм — лише з покриттям ENIG.", errors)
        _, errors = pcb_options.clean({"thickness": 0.4, "surfaceFinish": pcb_options.ENIG})
        self.assertEqual(errors, [])
        _, errors = pcb_options.clean({"qty": 7})
        self.assertTrue(any("Кількість — лише зі списку JLCPCB" in e for e in errors))
        _, errors = pcb_options.clean({"layer": 4, "impedance": pcb_options.BY_KEY["impedance"]["choices"][1][0]})
        self.assertIn("Контроль імпедансу — спершу виберіть стекап.", errors)
        p, errors = pcb_options.clean({"layer": 4, "impedanceTemplateCode": "JLC04161H-7628",
                                       "impedance": pcb_options.BY_KEY["impedance"]["choices"][1][0]})
        self.assertEqual(errors, [])
        self.assertEqual((p["impedanceFlag"], p["impedanceTemplateCode"]), ("yes", "JLC04161H-7628"))
        self.assertEqual(pcb_options.qty_at_least(7), 10)

    def test_shown_follows_layers(self):
        o = pcb_options.BY_KEY["impedance"]
        self.assertFalse(pcb_options.shown(o, {"layer": 2}))
        self.assertTrue(pcb_options.shown(o, {"layer": 4}))
        p, _ = pcb_options.clean({"layer": 2, "mvhc": "0.2mm/(0.3/0.35mm)"})
        self.assertNotIn("MVHC", [s["serviceConfigCode"] for s in p["serviceConfigVos"]],
                         "опція лише для багатошарових — для 2 шарів не надсилається")

    def test_audit_and_notes(self):
        self.assertEqual(pcb_options.from_audit({"stencilLayer": 3, "setWidth": "50.5", "setLength": 40}),
                         {"layer": 4, "width": 50.5, "length": 40.0})
        self.assertEqual(pcb_options.from_audit({"data": {"layer": 2, "width": 1000}}), {"layer": 2})
        notes = pcb_options.audit_notes({"technologyDiscernRecordResult": {"red": ["x" * 400], "blue": "bad",
                                                                           "green": []}})
        self.assertEqual(list(notes), ["red"])
        self.assertEqual(len(notes["red"][0]), 300)

    def test_order_parameters_from_v2(self):
        v2 = RichJLC().get_pcb_order_v2("W1")
        values = pcb_options.from_order({"v2": v2})
        self.assertEqual((values["layer"], values["pcbColor"], values["surfaceFinish"], values["tg"], values["qty"]),
                         (4, 1, pcb_options.ENIG, "FR-4 TG170", 5))
        self.assertIn("4 шари", pcb_options.describe(values))

    def test_retry_without_default_field(self):
        self.assertEqual(pcb_options.without_default({"goldFinger": 0, "layer": 2}, 2108), {"layer": 2})
        self.assertIsNone(pcb_options.without_default({"goldFinger": 1, "layer": 2}, 2108))
        self.assertIsNone(pcb_options.without_default({"layer": 2}, 9999))


class CalcTests(SimpleTestCase):
    def test_documented_fields(self):
        c = calc.parse(calc_answer())
        self.assertEqual((c["price"], c["weight"], c["charge_weight"], c["total_fee"]), ("12.40", 210, 250, "8.10"))
        self.assertEqual([s["method"] for s in c["ships"]], ["DHL_EXPRESS", "GLOBAL_STANDARD"])
        self.assertEqual((c["ships"][0]["name"], c["ships"][0]["price"], c["ships"][0]["days"]),
                         ("DHL Express", "18.95", "3-5"))
        self.assertEqual([(b["hours"], b["checked"]) for b in c["builds"]], [(24, False), (48, True)])
        keys = [r["key"] for r in c["costs"]]
        self.assertEqual(keys[0], "stencilFee")
        self.assertNotIn("weight", keys)
        self.assertNotIn("testsFee", keys, "нульові статті не показуються")
        self.assertIn("Інше (mysteryFee)", [r["label"] for r in c["costs"]])
        self.assertEqual([s["code"] for s in c["services"]], ["MVHC", "XYZ"])
        self.assertEqual(c["service_fees"], [{"code": "XYZ", "name": "Something new", "option": "Yes",
                                              "fee": "3.50"}])
        self.assertEqual((c["top"], c["bottom"]), (PNG_URI, ""))

    def test_old_field_names_still_read(self):
        c = calc.parse({"shipList": [{"shippingMethod": "DHL", "shippingMethodName": "DHL Express",
                                      "freightCost": "18.95", "deliveryDays": "3-5"}, {"cost": "1"}],
                        "achieveDateList": [{"achieveDate": "x"}, {"achieveDate": 72, "fee": "2"}]})
        self.assertEqual([(s["method"], s["price"], s["days"]) for s in c["ships"]], [("DHL", "18.95", "3-5")])
        self.assertEqual([(b["hours"], b["price"]) for b in c["builds"]], [(72, "2.00")])
        self.assertEqual(calc.parse(None)["ships"], [])


class ErrorTextTests(SimpleTestCase):
    def test_code_from_client_error_and_plain_text(self):
        self.assertEqual(jlc_errors.code_of(JLCAPIError("API error 2001: bad file", code=2001)), 2001)
        self.assertEqual(jlc_errors.code_of(JLCAPIError("API error 2006: empty")), 2006)
        self.assertEqual(jlc_errors.code_of("2501 auditing"), 2501)
        self.assertIsNone(jlc_errors.code_of("Order W2026120900000077 failed with 2001 boards"),
                          "число в середині тексту — не код")
        self.assertIsNone(jlc_errors.code_of("no code"))

    def test_text_explains_known_and_keeps_unknown(self):
        t = jlc_errors.text(JLCAPIError("API error 2001: bad file", code=2001))
        self.assertTrue(t.startswith(jlc_errors.ERRORS[2001]))
        self.assertIn("(JLCPCB 2001: bad file)", t)
        self.assertEqual(jlc_errors.text(JLCAPIError("API error 77777: strange")), "JLCPCB: strange")


# ── Трек-номер і дані замовлення ─────────────────────────────────────────────

class TrackingTests(RichBase):
    def test_v2_express_number_and_carrier(self):
        self.assertEqual(tracking.from_v2({"expressNo": "1z999aa10123456784", "shippingMethod": "DHL_EXPRESS"}),
                         ("1Z999AA10123456784", "UPS"))
        self.assertEqual(tracking.from_v2({"shippingMethod": "dhl", "pcbOrderInfoDataList": [
            {"expressNo": "JD014600006281234567"}]}), ("JD014600006281234567", "DHL"))
        self.assertIsNone(tracking.from_v2({"expressNo": "W2026120900000077"}), "номер партії — не трек-номер")
        self.assertIsNone(tracking.from_v2(None))

    def test_find_prefers_v2_and_urls(self):
        raw = {"v2": {"expressNo": "JD014600006281234567", "shippingMethod": "DHL_EXPRESS"},
               "trackingNo": "1Z999AA10123456784"}
        self.assertEqual(tracking.find(raw), ("JD014600006281234567", "DHL"))
        self.assertIn("dhl.com", tracking.url_for("DHL", "JD014600006281234567"))
        self.assertIn("ups.com", tracking.url_for("", "1Z999AA10123456784"))
        self.assertIn("17track", tracking.url_for("Post", "RR123456789CN"))
        self.assertEqual(tracking.url_for("DHL", ""), "")

    def test_apply_once_and_marks_shipped(self):
        o = self.order()
        self.assertTrue(tracking.apply(o, "JD014600006281234567", "DHL", "JLCPCB V2"))
        o.refresh_from_db()
        self.assertEqual((o.tracking_number, o.tracking_carrier, o.local_status),
                         ("JD014600006281234567", "DHL", JLCOrder.LocalStatus.SHIPPED))
        self.assertIn("dhl.com", o.tracking_url)
        self.assertIn("JLCPCB V2", o.notes)
        self.assertFalse(tracking.apply(o, "1Z999AA10123456784", "UPS"), "наявний номер не перезаписується")

    def test_merge_raw_keeps_minerva_data_and_v2_error(self):
        old = {"previews": {"top": "a.png"}, "pcb_values": {"layer": 4}, "v2": {"expressNo": "X"}, "price": 1}
        self.assertEqual(merge_raw(old, {"price": 2}), {"price": 2, "previews": {"top": "a.png"},
                                                        "pcb_values": {"layer": 4}, "v2": {"expressNo": "X"}})
        self.jlc.v2_fail = True
        raw = fetch_order_raw(self.jlc, "W1", old)
        self.assertEqual(raw["v2"], {"expressNo": "X"}, "V2 недоступний — лишається попередній")
        self.assertIn("1007", raw["v2_error"])
        self.jlc.v2_fail = False
        raw = fetch_order_raw(self.jlc, "W1", raw)
        self.assertNotIn("v2_error", raw)
        self.assertEqual(raw["v2"]["pcbOrderInfoDataList"][0]["orderAccessId"], "acc-1")


# ── 🖼 Картинки плати ────────────────────────────────────────────────────────

class PreviewTests(RichBase):
    def test_fetch_only_pictures_and_https(self):
        self.assertEqual(previews.fetch(PNG_URI), (PNG, "png"))
        self.assertIsNone(previews.fetch("data:image/png;base64," + base64.b64encode(b"<svg/>").decode()))
        with mock.patch("requests.get") as get:
            self.assertIsNone(previews.fetch("http://jlcpcb.com/x.png"))
            self.assertIsNone(previews.fetch("https://127.0.0.1/x.png"))
            self.assertIsNone(previews.fetch("file:///etc/passwd"))
        get.assert_not_called()

    def test_save_and_view(self):
        info = previews.save("draft", 7, PNG_URI, "", "javascript:alert(1)")
        self.assertEqual((info["top"], info["bottom"], info["viewer"]), ("jlcpcb/previews/draft/7/top.png", "", ""))
        self.assertTrue(os.path.exists(os.path.join(self.media, "jlcpcb", "previews", "draft", "7", "top.png")))
        v = previews.view(info)
        self.assertTrue(v["top"].startswith("/media/jlcpcb/previews/draft/7/top.png?v="))
        self.assertEqual(previews.view({"top": "jlcpcb/previews/draft/8/top.png"})["top"], "", "файлу немає")

    def test_attach_to_order_copies_and_refuses_foreign_paths(self):
        info = previews.save("draft", 7, PNG_URI, PNG_URI, "https://jlcpcb.com/viewer?id=1")
        o = self.order()
        previews.attach_to_order(o, info)
        o.refresh_from_db()
        own = f"jlcpcb/previews/order/{o.pk}/"
        self.assertEqual((o.raw_data["previews"]["top"], o.raw_data["previews"]["bottom"]),
                         (own + "top.png", own + "bottom.png"))
        self.assertTrue(previews.for_order(o)["top"])
        o2 = self.order("W2026120900000078")
        previews.attach_to_order(o2, {"top": "jlcpcb/previews/../../secret.png", "bottom": "orders/x/a.png"})
        o2.refresh_from_db()
        self.assertNotIn("previews", o2.raw_data or {})

    def test_old_order_shows_jlcpcb_links_as_remote(self):
        o = self.order(raw_data={"gerber_top": "https://jlcpcb.com/quote/downImg?type=top"})
        v = previews.for_order(o)
        self.assertTrue(v["remote"])
        self.assertEqual(v["top"], "https://jlcpcb.com/quote/downImg?type=top")

    def test_from_gerber_for_site_order(self):
        o = self.order()
        info = previews.from_gerber(o, self.jlc)
        self.assertEqual(self.jlc.downloads, ["/file/gerber/LNA_4L"])
        self.assertTrue(info["top"].startswith(f"jlcpcb/previews/order/{o.pk}/"))
        o.refresh_from_db()
        self.assertEqual(o.raw_data["previews"]["viewer"], "https://jlcpcb.com/viewer?id=1")

    FRESH = "https://cdn.jlcpcb.com/new.zip?sig=1"

    def fresh_v1(self):
        self.jlc.get_pcb_order = lambda batch: {"batchNum": batch, "orderItem": [
            {"pcbItem": {"produceCode": "Y3423", "orderFileUrl": self.FRESH, "fileName": "LNA_4L.zip"}}]}

    def test_fresh_full_v1_link_is_tried_before_the_short_v2_path(self):
        """Робоча установка: V2 gerberFileUrl «/file/…» → JLCPCB 401 «API not exists»; повне підписане посилання
        V1 (діє кілька годин) — спершу, і завжди свіже, навіть коли в базі є старе."""
        o = self.order(raw_data={"orderItem": [{"pcbItem": {"orderFileUrl": "https://cdn.jlcpcb.com/old.zip"}}]})
        self.fresh_v1()
        tried = []

        def fake(client, url):
            tried.append(url)
            return gerber_zip()
        with mock.patch.object(reorder, "download", side_effect=fake):
            info = previews.from_gerber(o, self.jlc)
        self.assertEqual(tried, [self.FRESH])
        self.assertTrue(info["top"])
        raw = dict(self.jlc.get_pcb_order("B"), v2=self.jlc.get_pcb_order_v2("B"))
        self.assertEqual(reorder.gerber_urls(raw), [(self.FRESH, "LNA_4L.zip"), ("/file/gerber/LNA_4L", "LNA_4L")])
        self.assertEqual(reorder.gerber_urls(raw, "OTHER"), [], "посилання іншої плати партії — ні")

    def test_next_link_when_the_first_fails(self):
        o = self.order()
        self.fresh_v1()
        tried = []

        def fake(client, url):
            tried.append(url)
            if url.startswith("https"):
                raise reorder.ReorderError("Не вдалося завантажити Gerber з JLCPCB: HTTP 403")
            return gerber_zip()
        with mock.patch.object(reorder, "download", side_effect=fake):
            self.assertTrue(previews.from_gerber(o, self.jlc)["top"])
        self.assertEqual(tried, [self.FRESH, "/file/gerber/LNA_4L"])

    def test_short_path_refused_by_the_api_says_what_to_do(self):
        o = self.order()

        def refused(url, timeout=60):
            raise JLCAPIError('HTTP 401 — {"code":401,"success":false,"message":"API not exists"}', code=401)
        self.jlc.download_file = refused
        with self.assertRaises(reorder.ReorderError) as cm:
            previews.from_gerber(o, self.jlc)
        self.assertIn("jlcpcb.com → My Orders", str(cm.exception))
        self.assertIn("API not exists", str(cm.exception))
        with mock.patch.object(reorder, "download", return_value=b"<html>login</html>"):
            with self.assertRaisesMessage(reorder.ReorderError, "не архів Gerber"):
                previews.from_gerber(o, self.jlc)

    def test_audit_waits_while_jlcpcb_reads_the_file(self):
        self.jlc.busy = 2
        self.assertEqual(wizard.audit(self.jlc, "fk")["stencilLayer"], 4)
        self.jlc.busy = 5
        res = wizard.audit(self.jlc, "fk")
        self.assertEqual(res["code"], 2501)
        self.assertTrue(res["error"])

    def test_card_button_post_only_and_with_right(self):
        o = self.order()
        url = reverse("admin:jlcpcb_jlcorder_previews", args=[o.pk])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.jlc.downloads, [], "GET нічого не запускає")
        r = self.client.post(url)
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcorder_change", args=[o.pk]), fetch_redirect_response=False)
        o.refresh_from_db()
        self.assertIn("previews", o.raw_data)
        page = self.client.get(reverse("admin:jlcpcb_jlcorder_change", args=[o.pk]))
        self.assertContains(page, f"/media/jlcpcb/previews/order/{o.pk}/top.png")
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.post(url).status_code, 403)


# ── 🟩 Нове замовлення плати ─────────────────────────────────────────────────

class GerberFormTests(RichBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def post(self, name, data=None, draft=None):
        args = [draft] if draft is not None else []
        return self.client.post(reverse(f"admin:jlcpcb_gerber_{name}", args=args), json.dumps(data or {}),
                                content_type="application/json")

    def upload(self):
        r = self.client.post(reverse("admin:jlcpcb_gerber_upload"), {"gerber": gerber("LNA_4L.zip")})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def quoted(self, values=None):
        up = self.upload()
        values = {**up["values"], **(values or {})}
        r = self.post("quote", {"values": values, "country": "DE", "post_code": "10115"}, up["draft"])
        self.assertEqual(r.status_code, 200, r.content)
        return up["draft"], values, r.json()

    def test_page_renders(self):
        r = self.client.get(reverse("admin:jlcpcb_gerber_page"))
        self.assertContains(r, "Нове замовлення плати")
        self.assertContains(r, 'id="pf-dlg"')
        list_page = self.client.get(reverse("admin:jlcpcb_jlcorder_changelist"))
        self.assertContains(list_page, reverse("admin:jlcpcb_gerber_page"))

    def test_upload_reads_board_notes_and_pictures(self):
        up = self.upload()
        d = JLCDraft.objects.get(pk=up["draft"])
        self.assertIn("Нове PCB замовлення", d.notes)
        self.assertEqual((up["found"]["layer"], up["values"]["layer"], up["values"]["width"]), (4, 4, 50.5))
        self.assertEqual(up["notes"], {"yellow": ["Min trace 0.09 mm"]})
        self.assertTrue(up["previews"]["top"].startswith(f"/media/jlcpcb/previews/draft/{d.pk}/top.png"))
        r = self.client.get(reverse("admin:jlcpcb_gerber_page") + f"?draft={d.pk}")
        self.assertContains(r, "LNA_4L.zip")

    def test_quote_returns_price_builds_shipping_and_options(self):
        pk, _values, res = self.quoted({"pcbColor": 1})
        q = res["quote"]
        self.assertEqual(q["pcb"], "12.40")
        self.assertEqual([s["method"] for s in q["ships"]], ["DHL_EXPRESS", "GLOBAL_STANDARD"])
        self.assertEqual((res["shipping_method"], res["achieve_date"]), ("DHL_EXPRESS", 48))
        self.assertEqual([s["code"] for s in q["services"]], ["MVHC", "XYZ"])
        self.assertEqual(self.jlc.quotes[-1]["pcb"]["pcbColor"], 1)
        self.assertEqual(len(self.jlc.quotes), 1, "JLCPCB позначив строк, з яким рахував, — другий запит не потрібен")

    def test_unmarked_build_time_is_priced_again(self):
        self.jlc.checked = False
        _pk, _values, res = self.quoted()
        self.assertEqual([q["achieve"] for q in self.jlc.quotes], [120, 48],
                         "120 год JLCPCB не має — ще раз зі стандартним строком без доплати")
        self.assertEqual(res["achieve_date"], 48)

    def test_order_only_with_the_priced_parameters(self):
        pk, values, _res = self.quoted()
        base = {"values": values, "address": ADDRESS, "shipping_method": "DHL_EXPRESS", "achieve_date": 48,
                "confirm": True}
        r = self.post("order", {**base, "values": {**values, "qty": 10}}, pk)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Параметри змінились", r.json()["error"])
        r = self.post("order", {**base, "shipping_method": "FEDEX"}, pk)
        self.assertIn("Такої доставки немає", r.json()["error"])
        r = self.post("order", {**base, "achieve_date": 24}, pk)
        self.assertIn("Строк виготовлення змінився", r.json()["error"])
        r = self.post("order", {**base, "confirm": False}, pk)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.jlc.orders, [])
        r = self.post("order", base, pk)
        self.assertEqual(r.status_code, 200, r.content)
        res = r.json()
        self.assertEqual(res["batch"], "W2026120800000001")
        self.assertEqual(self.jlc.orders[0]["ship"], "DHL_EXPRESS")
        o = JLCOrder.objects.get(jlc_order_number="W2026120800000001")
        self.assertEqual(o.raw_data["previews"]["top"], f"jlcpcb/previews/order/{o.pk}/top.png")
        r = self.post("order", base, pk)
        self.assertEqual(r.status_code, 400, "удруге та сама чернетка не замовляється")
        self.assertEqual(len(self.jlc.orders), 1)

    def test_materials_and_stackups(self):
        r = self.post("materials", {"values": {"layer": 4}})
        items = r.json()["items"]
        self.assertEqual(items[0], {"tg": "FR4-Standard TG 135-140", "brand": "", "model": "",
                                    "label": "FR4-Standard TG 135-140", "standard": True})
        self.assertEqual(len(items), 3, "повтор від JLCPCB прибрано")
        self.assertIn("Shengyi S1000H · FR-4 TG155", [m["label"] for m in items])
        r = self.post("stackups", {"values": {"layer": 4}})
        st = r.json()["items"]
        self.assertEqual([s["code"] for s in st], ["JLC04161H-7628"])
        self.assertEqual([x["type"] for x in st[0]["layers"]], ["copper", "prepreg", "core"])
        with mock.patch.object(wizard, "client_or_none", lambda: None):
            self.assertEqual(self.post("materials", {"values": {}}).status_code, 400)

    def test_viewer_cannot_use_the_form(self):
        pk, values, _res = self.quoted()
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.get(reverse("admin:jlcpcb_gerber_page")).status_code, 200)
        r = self.client.post(reverse("admin:jlcpcb_gerber_upload"), {"gerber": gerber()})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.post("quote", {"values": values}, pk).status_code, 403)
        self.assertEqual(self.post("order", {"values": values, "address": ADDRESS, "confirm": True}, pk).status_code,
                         403)
        self.assertEqual(self.post("materials", {"values": {}}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:jlcpcb_gerber_quote", args=[pk])).status_code, 403)
        self.assertEqual(self.jlc.orders, [])


# ── 💡 Підказки з малюнком ────────────────────────────────────────────────────

class HintTests(RichBase):
    """Кожен варіант форми — пояснення й власний малюнок (SVG без тексту мовою); браузер бере їх раз."""

    def test_every_choice_has_text_and_picture(self):
        import re
        import xml.etree.ElementTree as ET
        tips = pcb_pictures.for_form()
        for o in pcb_options.OPTIONS:
            for value, _label in o.get("choices") or ():
                c = tips[o["key"]]["choices"][str(value)]
                self.assertTrue(c["t"], (o["key"], value))
                if o["key"] != "brand":                     # бренд ламінату — без малюнка
                    self.assertTrue(c["pic"], (o["key"], value))
        for key, info in tips.items():
            for svg in [info["pic"]] + [c["pic"] for c in info["choices"].values()]:
                if svg:
                    ET.fromstring(svg)
                    self.assertNotIn("'", svg, key)
                    self.assertIsNone(re.search("[Ѐ-ӿ]", svg), key)
        self.assertTrue(tips["width"]["pic"] and tips["impedanceTemplateCode"]["pic"])
        self.assertIn("6 шарів", pcb_pictures.tip_text("layer", 6))
        self.assertEqual(pcb_pictures.picture("plateType", "nonsense"), "", "незнайоме значення — без малюнка, без збою")
        self.assertEqual(len(pcb_pictures.version()), 10)

    def test_tips_endpoint_and_page(self):
        url = reverse("admin:jlcpcb_gerber_tips")
        self.assertEqual(self.client.get(url).status_code, 302, "без входу — ні")
        self.client.force_login(self.viewer())
        page = self.client.get(reverse("admin:jlcpcb_gerber_page"))
        self.assertContains(page, "gerber/tips/?v=" + pcb_pictures.version())
        self.assertContains(page, 'id="pf-tip"')
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertIn("max-age=86400", r["Cache-Control"])
        self.assertNotIn("no-store", r["Cache-Control"])
        self.assertIn("<svg", r.json()["viaCovering"]["choices"]["4"]["pic"])


# ── 📤 Свій Gerber з jlcpcb.com (Open API файлів замовлень не віддає) ──────────

class OwnGerberTests(RichBase):
    NAME = "AN110206-01_2L_FR4_1.6x55x22.5"

    def setUp(self):
        super().setUp()
        for name, value in (("BACKGROUND", False), ("PAUSE", 0)):
            old = getattr(previews, name)
            setattr(previews, name, value)
            self.addCleanup(setattr, previews, name, old)

    def board(self, batch, code, name=None, **kw):
        return self.order(batch, raw_data={"v2": {"pcbOrderInfoDataList": [
            {"orderCode": code, "gerberName": name or self.NAME, "orderAccessId": "a-" + code}]}}, **kw)

    def test_match_by_board_code_then_by_gerber_name(self):
        """На jlcpcb.com файл плати названо «<назва Gerber>_<код плати>»: код — саме те замовлення, інакше назва."""
        a, b = self.board("W1", "Y449"), self.board("W2", "Y512")
        self.board("W3", "Y600", "Other board")
        self.board("W4", "Y700", "Stencil only", order_type=JLCOrder.OrderType.STENCIL)
        m = own_gerber.match(self.NAME + "_Y449.zip")
        self.assertEqual([(r["pk"], r["code"], r["how"]) for r in m], [(a.pk, "Y449", "code")])
        self.assertEqual(own_gerber.codes_in(self.NAME + "_Y450(replacefile).zip"), ["Y450"])
        self.assertEqual(own_gerber.codes_in("AN220201-03C_2L_FR4_1.6x150x262(Reorder)_P6.zip"), ["P6"])
        self.assertEqual(own_gerber.codes_in("AN110206-01_2L_FR4_1.6x55x22.5_P8(replacefile).zip"), ["P8"])
        self.assertEqual(own_gerber.codes_in("Board_P1.6x40x30.zip"), [], "товщина — не код")
        m = own_gerber.match(self.NAME + "_Y450(replacefile).zip")       # такого коду немає — за назвою
        self.assertEqual({(r["pk"], r["how"]) for r in m}, {(a.pk, "name"), (b.pk, "name")})
        self.assertEqual({r["pk"] for r in own_gerber.match("an110206 01 2l fr4 1.6x55x22.5.RAR")}, {a.pk, b.pk})
        self.assertEqual(own_gerber.match("unrelated.zip"), [])
        self.assertEqual(own_gerber.match("Stencil only_Y700.zip"), [], "трафарет — без картинок плати")

    def test_only_archives_with_safe_names(self):
        with self.assertRaisesMessage(own_gerber.OwnGerberError, "не архів"):
            own_gerber.check(b"<html>login</html>", "x.zip")
        with self.assertRaisesMessage(own_gerber.OwnGerberError, "порожній"):
            own_gerber.check(b"", "x.zip")
        self.assertEqual(own_gerber.check(b"Rar!\x1a\x07\x00", "board.zip"), "board.rar")
        self.assertEqual(own_gerber.check(gerber_zip(), "../../evil name?.zip"), "evil name_.zip")

    def test_own_file_is_used_for_pictures_and_kept_through_sync(self):
        o = self.board("W1", "Y449")
        entry = own_gerber.store(o, gerber_zip(), self.NAME + "_Y449.zip", "Y449", self.user)
        self.assertTrue(os.path.exists(os.path.join(self.media, entry["file"])))
        self.assertTrue(entry["file"].startswith(f"jlcpcb/gerbers/order/{o.pk}/"))
        self.assertEqual(merge_raw(o.raw_data, {"batchNum": "W1"})["own_gerbers"][0]["code"], "Y449",
                         "синхронізація не губить свій файл")
        with mock.patch.object(reorder, "download", side_effect=AssertionError("JLCPCB про файл не питаємо")):
            info = previews.from_gerber(o, self.jlc)
        self.assertTrue(info["top"])
        self.assertEqual(own_gerber.stored(o, "Y449")[0][:2], b"PK")
        self.jlc.busy = 5                                    # перевірка JLCPCB інколи йде до хвилини
        self.assertTrue(previews.from_gerber(o, self.jlc)["top"])
        self.jlc.busy = 0
        own_gerber.store(o, gerber_zip(), "new.zip", "Y449")
        self.assertFalse(os.path.exists(os.path.join(self.media, entry["file"])), "старий файл тієї плати прибрано")
        self.assertEqual([g["name"] for g in own_gerber.own_list(o)], ["new.zip"])

    def test_changes_use_the_own_file(self):
        o = self.board("W1", "Y3423", "LNA_4L")
        own_gerber.store(o, gerber_zip(), "LNA_4L_Y3423.zip", "Y3423")
        self.client.force_login(self.user)
        with mock.patch.object(reorder, "download", side_effect=AssertionError("JLCPCB про файл не питаємо")):
            r = self.client.post(reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk]),
                                 {"action": "changes", "code": "Y3423"})
        d = JLCDraft.objects.latest("pk")
        self.assertRedirects(r, reverse("admin:jlcpcb_gerber_page") + f"?draft={d.pk}", fetch_redirect_response=False)
        self.assertTrue(d.gerber_file)

    def test_card_upload_saves_the_file_and_makes_pictures(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        o = self.board("W1", "Y449")
        url = reverse("admin:jlcpcb_jlcorder_own_gerber", args=[o.pk])
        self.client.force_login(self.user)
        page = self.client.get(reverse("admin:jlcpcb_jlcorder_change", args=[o.pk]))
        self.assertContains(page, url)
        self.assertContains(page, "Свій Gerber з jlcpcb.com")
        r = self.client.post(url, {"file": SimpleUploadedFile(self.NAME + "_Y449.zip", gerber_zip())})
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcorder_change", args=[o.pk]), fetch_redirect_response=False)
        o.refresh_from_db()
        self.assertEqual(own_gerber.own_list(o)[0]["code"], "Y449", "код плати — з назви файлу")
        self.assertIn(o.pk, previews.saved_pks())
        r = self.client.post(url, {"file": SimpleUploadedFile("page.zip", b"<html>")}, follow=True)
        self.assertContains(r, "не архів Gerber")
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.post(url, {"file": SimpleUploadedFile("a.zip", gerber_zip())}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("admin:jlcpcb_jlcorder_change", args=[o.pk])), url)

    def test_list_drop_matches_then_assigns_and_queues_pictures(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        a, b = self.board("W1", "Y449"), self.board("W2", "Y512")
        match_url = reverse("admin:jlcpcb_jlcorder_own_gerber_match")
        assign_url = reverse("admin:jlcpcb_jlcorder_own_gerber_assign")
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("admin:jlcpcb_jlcorder_changelist")), match_url)
        res = self.client.post(match_url, {"file": SimpleUploadedFile(self.NAME + ".zip", gerber_zip())}).json()
        self.assertTrue(res["ok"])
        self.assertEqual({c["pk"] for c in res["candidates"]}, {a.pk, b.pk})
        bad = self.client.post(match_url, {"file": SimpleUploadedFile("x.zip", b"nope")}).json()
        self.assertFalse(bad["ok"])
        out = self.client.post(assign_url, json.dumps({"items": [{"ref": res["ref"], "pks": [a.pk, b.pk, 99999]}]}),
                               content_type="application/json").json()
        self.assertEqual((out["saved"], out["queued"]), (2, True))
        a.refresh_from_db()
        self.assertEqual(own_gerber.own_list(a)[0]["code"], "Y449")
        self.assertTrue({a.pk, b.pk} <= previews.saved_pks(), "картинки — з цього файлу")
        again = self.client.post(assign_url, json.dumps({"items": [{"ref": res["ref"], "pks": [a.pk]}]}),
                                 content_type="application/json").json()
        self.assertEqual(again["saved"], 0)
        self.assertTrue(again["failed"], "файл уже прибрано з «вхідних»")
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.post(match_url, {"file": SimpleUploadedFile("a.zip", gerber_zip())}).status_code,
                         403)
        self.assertEqual(self.client.post(assign_url, "{}", content_type="application/json").status_code, 403)
        self.assertEqual(self.client.get(match_url).status_code, 405)


# ── 🔁 Повторне замовлення й ✖ скасування ────────────────────────────────────

class ReorderTests(RichBase):
    def test_plan_from_v2(self):
        p = reorder.plan(self.order(), self.jlc)
        self.assertEqual(p["problem"], "")
        it = p["items"][0]
        self.assertEqual((it["access_id"], it["name"], it["qty"], it["status"], it["pick"]),
                         ("acc-1", "LNA_4L", 5, "Підтверджено", True))
        self.assertEqual((p["address"]["city"], p["shipping_method"]), ("Berlin", "DHL_EXPRESS"))
        self.assertTrue(p["can_cancel"])

    def test_place_checks_and_creates_new_order(self):
        o = self.order(raw_data={"previews": {"top": "jlcpcb/previews/order/1/top.png"}})
        with self.assertRaises(reorder.ReorderError):
            reorder.place(o, self.user, {"acc-1": 10}, ADDRESS, "DHL_EXPRESS", confirm=False)
        with self.assertRaisesMessage(reorder.ReorderError, "найближча — 10 шт."):
            reorder.place(o, self.user, {"acc-1": 7}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        with self.assertRaisesMessage(reorder.ReorderError, "вже немає"):
            reorder.place(o, self.user, {"acc-x": 10}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        self.assertEqual(self.jlc.repeats, [])
        res = reorder.place(o, self.user, {"acc-1": 10}, ADDRESS, "DHL_EXPRESS", vat="DE 123 456 789",
                            confirm=True, client=self.jlc)
        self.assertEqual(self.jlc.repeats[0]["items"],
                         [{"orderType": "PCB", "orderAccessId": "acc-1", "pcbStencilCount": 10}])
        self.assertEqual(self.jlc.repeats[0]["vat"], "DE123456789")
        new = res["order"]
        self.assertEqual((new.jlc_order_number, new.quantity), ("W2026120900000099", 10))
        self.assertEqual(new.raw_data["reorder_of"], "W2026120900000077")
        self.assertEqual(new.raw_data["previews"]["top"], "jlcpcb/previews/order/1/top.png")
        o.refresh_from_db()
        self.assertFalse(o.raw_data["reordered"][-1]["pending"])

    def test_second_click_while_sending_is_refused(self):
        o = self.order(raw_data={"reordered": [{"at": timezone.now().isoformat(), "pending": True}]})
        with self.assertRaisesMessage(reorder.ReorderError, "вже надсилається"):
            reorder.place(o, self.user, {"acc-1": 10}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        old = (timezone.now() - timedelta(minutes=reorder.LOCK_MINUTES + 1)).isoformat()
        o = self.order("W2026120900000078", raw_data={"reordered": [{"at": old, "pending": True}]})
        reorder.place(o, self.user, {"acc-1": 10}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        self.assertEqual(len(self.jlc.repeats), 1)

    def test_cancel_only_whole_batch_and_early(self):
        o = self.order()
        with self.assertRaises(reorder.ReorderError):
            reorder.cancel(o, self.user, confirm=False, client=self.jlc)
        self.jlc.status = 4
        with self.assertRaisesMessage(reorder.ReorderError, "лише замовлення"):
            reorder.cancel(o, self.user, confirm=True, client=self.jlc)
        self.jlc.status = 2
        msg = reorder.cancel(o, self.user, confirm=True, client=self.jlc)
        self.assertIn("скасовано", msg)
        self.assertEqual(self.jlc.cancels, [("W2026120900000077", ["acc-1"])])
        o.refresh_from_db()
        self.assertEqual(o.local_status, JLCOrder.LocalStatus.CANCELLED)

    def test_page_place_and_rights(self):
        o = self.order()
        url = reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk])
        self.client.force_login(self.user)
        r = self.client.get(url)
        self.assertContains(r, "LNA_4L")
        self.assertContains(r, "Зі змінами")
        data = {"action": "place", "pick": "acc-1", "qty_acc-1": "10", "shipping_method": "DHL_EXPRESS",
                "confirm": "1", **{f"addr_{k}": v for k, v in ADDRESS.items()}}
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.jlc.repeats, [], "без права — нічого не замовлено")
        self.client.force_login(self.user)
        r = self.client.post(url, data)
        new = JLCOrder.objects.get(jlc_order_number="W2026120900000099")
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcorder_change", args=[new.pk]), fetch_redirect_response=False)

    def test_with_changes_opens_the_new_form_with_old_parameters(self):
        o = self.order()
        self.client.force_login(self.user)
        r = self.client.post(reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk]),
                             {"action": "changes", "code": "Y3423"})
        d = JLCDraft.objects.latest("pk")
        self.assertRedirects(r, reverse("admin:jlcpcb_gerber_page") + f"?draft={d.pk}", fetch_redirect_response=False)
        self.assertTrue(d.gerber_file)
        self.assertEqual((d.pcb_param["pcbColor"], d.pcb_param["surfaceFinish"], d.pcb_param["tg"]),
                         (1, pcb_options.ENIG, "FR-4 TG170"))
        pcba = self.order("W2026120900000078", order_type=JLCOrder.OrderType.PCBA)
        r = self.client.post(reverse("admin:jlcpcb_jlcorder_reorder", args=[pcba.pk]),
                             {"action": "changes", "code": "Y3423"})
        d = JLCDraft.objects.latest("pk")
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]), fetch_redirect_response=False)

    def test_refused_gerber_file_is_a_message_not_500(self):
        o = self.order()

        def refused(path, timeout=60):
            raise JLCAPIError("HTTP 404 — not found", code=404)
        self.jlc.download_file = refused
        self.client.force_login(self.user)
        r = self.client.post(reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk]), {"action": "changes",
                                                                                    "code": "Y3423"})
        self.assertContains(r, "Не вдалося завантажити Gerber з JLCPCB")
        self.assertFalse(JLCDraft.objects.exists())

    def test_unexpected_failure_is_shown_on_the_page(self):
        o = self.order()
        url = reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk])
        self.client.force_login(self.user)
        with mock.patch.object(reorder, "draft_with_changes", side_effect=RuntimeError("boom")), \
                self.assertLogs("jlcpcb.admin", "ERROR"):
            r = self.client.post(url, {"action": "changes", "code": "Y3423"})
        self.assertContains(r, "Не вдалося: boom")
        data = {"action": "place", "pick": "acc-1", "qty_acc-1": "10", "shipping_method": "DHL_EXPRESS",
                "confirm": "1", **{f"addr_{k}": v for k, v in ADDRESS.items()}}
        with mock.patch.object(reorder, "place", side_effect=RuntimeError("boom")), \
                self.assertLogs("jlcpcb.admin", "ERROR"):
            r = self.client.post(url, data)
        self.assertContains(r, "My Orders")
        self.assertContains(r, 'value="Str. 1"', msg_prefix="введена адреса лишається")

    def test_odd_v2_values_do_not_break_the_page(self):
        real = self.jlc.get_pcb_order_v2

        def odd(batch):
            out = real(batch)
            out["pcbOrderInfoDataList"][0].update({
                "stencilPly": "1.6mm", "insideCuprumThickness": "1oz", "stencilWidth": None, "cuprumThickness": "two",
                "orderRemark": {"note": 1}, "orderAccessId": 12345})
            return out
        self.jlc.get_pcb_order_v2 = odd
        o = self.order()
        p = reorder.plan(o, self.jlc)
        self.assertEqual(p["problem"], "")
        self.assertEqual(p["items"][0]["access_id"], "12345")
        self.assertIn("1,6 мм", p["items"][0]["params"])
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk])), "LNA_4L")
        reorder.place(o, self.user, {"12345": 10}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        self.assertEqual(self.jlc.repeats[0]["items"][0]["orderAccessId"], 12345, "шифр — як віддав JLCPCB")

    def test_page_opens_with_the_reason_whatever_fails(self):
        o = self.order()
        self.client.force_login(self.user)
        with mock.patch.object(reorder, "_fresh", side_effect=RuntimeError("odd answer")), \
                self.assertLogs("jlcpcb.services.reorder", "ERROR"):
            r = self.client.get(reverse("admin:jlcpcb_jlcorder_reorder", args=[o.pk]))
        self.assertContains(r, "Не вдалося прочитати замовлення з JLCPCB: odd answer")
        self.assertNotContains(r, "Скасувати в JLCPCB")

    def test_unreadable_order_details_are_a_problem_not_500(self):
        self.jlc.get_pcb_order = lambda batch: ["not", "a", "dict"]
        with self.assertLogs("jlcpcb.services.reorder", "ERROR"):
            p = reorder.plan(self.order(), self.jlc)
        self.assertIn("Не вдалося прочитати деталі замовлення", p["problem"])
        self.assertEqual(p["items"], [])

    def test_new_order_in_jlcpcb_is_reported_even_if_minerva_cannot_save_it(self):
        o = self.order()
        with mock.patch.object(reorder, "_new_order", side_effect=RuntimeError("db down")), \
                self.assertLogs("jlcpcb.services.reorder", "ERROR"):
            res = reorder.place(o, self.user, {"acc-1": 10}, ADDRESS, "DHL_EXPRESS", confirm=True, client=self.jlc)
        self.assertEqual(res["order"].pk, o.pk)
        self.assertIn("W2026120900000099", res["message"])
        self.assertIn("після синхронізації", res["message"])
        o.refresh_from_db()
        self.assertEqual(o.raw_data["reordered"][-1]["new_batch"], "W2026120900000099")


# ── 🧪 Перевірка замовлення плати ────────────────────────────────────────────

class SelftestTests(RichBase):
    def test_sample_is_a_gerber_zip(self):
        names = zipfile.ZipFile(io.BytesIO(selftest.sample_gerber())).namelist()
        self.assertIn("minerva.GKO", names)
        self.assertIn("minerva.DRL", names)

    def test_all_steps_without_ordering(self):
        steps = selftest.run(client=self.jlc, country="at")
        self.assertTrue(all(s["ok"] for s in steps), steps)
        self.assertEqual(len(steps), 5)
        self.assertEqual(self.jlc.quotes[-1]["country"], "AT")
        self.assertEqual(self.jlc.orders, [])

    def test_stops_at_the_failing_step(self):
        with mock.patch.object(wizard, "client_or_none", lambda: None):
            steps = selftest.run()
        self.assertEqual([s["ok"] for s in steps], [False])
        with mock.patch.object(RichJLC, "upload_gerber_bytes",
                               side_effect=JLCAPIError("API error 2001: bad", code=2001)):
            steps = selftest.run(client=self.jlc)
        self.assertEqual([s["ok"] for s in steps], [True, False])
        self.assertIn(jlc_errors.ERRORS[2001], steps[-1]["detail"])

    def test_button_post_only_and_with_right(self):
        cfg = JLCConfig.get()
        url = reverse("admin:jlcpcb_config_selftest")
        self.client.force_login(self.user)
        self.client.get(url)
        cfg.refresh_from_db()
        self.assertNotIn("🧪", cfg.connection_log or "", "GET нічого не запускає")
        r = self.client.post(url)
        self.assertRedirects(r, reverse("admin:jlcpcb_jlcconfig_change", args=[cfg.pk]),
                             fetch_redirect_response=False)
        cfg.refresh_from_db()
        self.assertIn("🧪 Перевірка замовлення плати", cfg.connection_log)
        self.client.force_login(self.viewer())
        self.assertEqual(self.client.post(url).status_code, 403)


# ── 🖼 Картинки для старих замовлень: черга, автоматично після синхронізації ─────

class BulkPreviewTests(RichBase):
    def setUp(self):
        super().setUp()
        for name, value in (("BACKGROUND", False), ("PAUSE", 0)):
            old = getattr(previews, name)
            setattr(previews, name, value)
            self.addCleanup(setattr, previews, name, old)

    def test_missing_skips_saved_ignored_and_not_boards(self):
        new, done = self.order("W1"), self.order("W2")
        self.order("W3", order_type=JLCOrder.OrderType.STENCIL)
        self.order("W4", mapping_status=JLCOrder.MappingStatus.IGNORED)
        previews.fill_one(done, self.jlc)
        self.assertEqual(list(previews.missing().values_list("pk", flat=True)), [new.pk])

    def test_files_on_disk_count_even_when_raw_data_forgot_them(self):
        o = self.order()
        previews.fill_one(o, self.jlc)
        JLCOrder.objects.filter(pk=o.pk).update(raw_data={"batchNum": "W"})   # синхронізація записала своє
        o.refresh_from_db()
        self.assertTrue(previews.for_order(o)["top"].startswith(f"/media/jlcpcb/previews/order/{o.pk}/top.png"))
        self.assertFalse(previews.missing().filter(pk=o.pk).exists())

    def test_old_link_that_still_works_is_copied_without_gerber(self):
        o = self.order(raw_data={"gerber_top": PNG_URI})
        previews.fill_one(o, self.jlc)
        self.assertEqual(self.jlc.downloads, [], "посилання ще діє — Gerber не потрібен")
        o.refresh_from_db()
        self.assertEqual(o.raw_data["previews"]["top"], f"jlcpcb/previews/order/{o.pk}/top.png")

    def test_failure_is_noted_and_auto_retries_only_later(self):
        o = self.order()
        self.jlc.v2_fail = True                    # без деталей V2 файлу Gerber немає
        with self.assertRaises(reorder.ReorderError):
            previews.fill_one(o, self.jlc)
        o.refresh_from_db()
        self.assertEqual(o.raw_data["previews_try"]["n"], 1)
        self.assertIn("Gerber", o.raw_data["previews_try"]["error"])
        self.assertEqual(previews.auto(self.jlc), {"ok": 0, "failed": 0, "busy": False}, "ще не минуло RETRY_DAYS")
        old = (timezone.now() - timedelta(days=previews.RETRY_DAYS + 1)).isoformat()
        JLCOrder.objects.filter(pk=o.pk).update(raw_data={**o.raw_data, "previews_try": {"at": old, "n": 1}})
        self.jlc.v2_fail = False
        self.assertEqual(previews.auto(self.jlc), {"ok": 1, "failed": 0, "busy": False})
        o.refresh_from_db()
        self.assertNotIn("previews_try", o.raw_data)
        self.assertIn("previews_try", KEEP_RAW_KEYS, "синхронізація не стирає спроби")

    def test_auto_gives_up_after_max_tries_and_respects_the_limit(self):
        old = (timezone.now() - timedelta(days=previews.RETRY_DAYS + 1)).isoformat()
        tired = self.order("W0", raw_data={"previews_try": {"at": old, "n": previews.MAX_TRIES}})
        for i in range(previews.AUTO_PER_RUN + 2):
            self.order(f"W{i + 1}")
        got = previews.auto(self.jlc)
        self.assertEqual(got, {"ok": previews.AUTO_PER_RUN, "failed": 0, "busy": False})
        self.assertEqual(previews.missing().count(), 3, "не більше AUTO_PER_RUN за раз; W0 — лише кнопкою")
        self.assertTrue(previews.missing().filter(pk=tired.pk).exists())

    def test_auto_waits_while_the_queue_runs(self):
        from core.shared_cache import cache
        self.order()
        cache.set(previews.LOCK_KEY, "other", 60)
        self.assertTrue(previews.auto(self.jlc)["busy"])
        self.assertEqual(self.jlc.downloads, [])

    def test_queue_runs_all_missing_and_reports_failures(self):
        self.order("W1")
        bad = self.order("W2", raw_data={})

        def from_gerber(order, client):
            if order.pk == bad.pk:
                raise reorder.ReorderError("JLCPCB не віддав файл Gerber цього замовлення.")
            return {"top": "x"}

        with mock.patch.object(previews, "from_gerber", side_effect=from_gerber):
            self.assertTrue(previews.start(self.user))
        st = previews.state()
        self.assertEqual((st["running"], st["total"], st["done"], st["ok"], st["failed"]), (False, 2, 2, 1, 1))
        self.assertEqual([(e["number"], e["error"]) for e in st["errors"]],
                         [("W2", "JLCPCB не віддав файл Gerber цього замовлення.")])
        self.assertEqual(st["by"], "slava")
        from core.shared_cache import cache
        self.assertIsNone(cache.get(previews.LOCK_KEY), "замок знято")

    def test_queue_refuses_second_start_and_stop_is_kept(self):
        from core.shared_cache import cache
        self.order()
        cache.set(previews.LOCK_KEY, "other", 60)
        cache.set(previews.STATE_KEY, {"running": True, "token": "other", "beat": time.time()}, 60)
        self.assertFalse(previews.start(self.user), "черга вже йде")
        self.assertTrue(previews.stop())
        st = {"running": True, "token": "other"}
        self.assertTrue(previews._put(st, "other"))
        self.assertTrue(st["stop"], "«⏹ Зупинити», натиснуте тим часом, не губиться")

    def test_stalled_queue_can_be_started_again(self):
        from core.shared_cache import cache
        self.order()
        cache.set(previews.LOCK_KEY, "dead", 60)
        cache.set(previews.STATE_KEY, {"running": True, "token": "dead", "beat": 0}, 60)
        self.assertTrue(previews.state()["stalled"])
        self.assertTrue(previews.start(self.user))
        self.assertEqual(previews.state()["ok"], 1)

    def test_list_button_status_and_rights(self):
        o = self.order()
        changelist = reverse("admin:jlcpcb_jlcorder_changelist")
        fill = reverse("admin:jlcpcb_jlcorder_previews_fill")
        status = reverse("admin:jlcpcb_jlcorder_previews_status")
        self.client.force_login(self.user)
        page = self.client.get(changelist)
        self.assertContains(page, "🖼 Картинки плат: 1 без картинок")
        self.assertEqual(self.client.get(fill).status_code, 302)
        self.assertEqual(self.jlc.downloads, [], "GET нічого не запускає")
        r = self.client.post(fill, {"qs": "o=-1&p=x"})
        self.assertRedirects(r, changelist + "?o=-1&p=x", fetch_redirect_response=False)
        self.assertEqual(self.jlc.downloads, ["/file/gerber/LNA_4L"])
        self.assertNotContains(self.client.get(changelist), "без картинок")
        self.assertContains(self.client.get(changelist), f"/media/jlcpcb/previews/order/{o.pk}/top.png")
        data = self.client.get(status).json()
        self.assertEqual((data["ok"], data["missing"], data["running"]), (1, 0, False))
        viewer = self.viewer()
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(changelist), "🖼 Картинки плат:")
        self.assertEqual(self.client.get(status).status_code, 200)
        self.assertEqual(self.client.post(fill).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin:jlcpcb_jlcorder_previews_stop")).status_code, 403)

    def test_action_for_selected_orders_only(self):
        a, b = self.order("W1"), self.order("W2")
        self.client.force_login(self.user)
        self.client.post(reverse("admin:jlcpcb_jlcorder_changelist"),
                         {"action": "action_previews", "_selected_action": [b.pk]})
        self.assertEqual(previews.state()["total"], 1)
        self.assertTrue(previews.missing().filter(pk=a.pk).exists())
        self.assertFalse(previews.missing().filter(pk=b.pk).exists())

    def test_list_thumbnail_dead_link_falls_back_to_tile(self):
        from django.contrib import admin as django_admin
        ma = django_admin.site._registry[JLCOrder]
        o = self.order(raw_data={"gerber_top": "https://jlcpcb.com/quote/downImg?type=top",
                                 "orderItem": [{"pcbItem": {"layer": 2, "width": 22.5, "length": 55}}]})
        html = str(ma.gerber_thumb(o))
        self.assertIn("2L", html)
        self.assertIn('onerror="this.remove()"', html)
        self.assertNotIn("<img", str(ma.gerber_thumb(self.order("W9", raw_data={}))))


class GerberDownloadTests(SimpleTestCase):
    """Gerber за повною адресою — лише https у публічному інтернеті, кожна переадресація теж."""

    def resp(self, status=200, location="", body=b"PK\x03\x04zip"):
        r = mock.MagicMock()
        r.status_code, r.is_redirect = status, status in (301, 302, 303, 307, 308)
        r.headers = {"Location": location}
        r.iter_content.return_value = [body]
        r.__enter__.return_value = r
        r.__exit__.return_value = False          # як у requests: помилки всередині не ковтає
        return r

    def test_relative_link_refused_by_jlcpcb_is_a_reorder_error(self):
        client = mock.Mock()
        client.download_file.side_effect = JLCAPIError("HTTP 403 — forbidden", code=403)
        with self.assertRaisesMessage(reorder.ReorderError, "Не вдалося завантажити Gerber з JLCPCB"):
            reorder.download(client, "/file/gerber/x")

    def test_broken_stream_and_link_without_scheme(self):
        import requests
        bad = self.resp()
        bad.iter_content.side_effect = requests.ConnectionError("connection reset")
        with mock.patch.object(previews, "_public", lambda host: True), \
                mock.patch("requests.get", return_value=bad) as get:
            with self.assertRaisesMessage(reorder.ReorderError, "connection reset"):
                reorder.download(None, "//cdn.jlcpcb.com/g.zip")
        self.assertEqual(get.call_args.args[0], "https://cdn.jlcpcb.com/g.zip")
        with mock.patch.object(previews, "_public", lambda host: True), \
                mock.patch("requests.get", return_value=self.resp(404)):
            with self.assertRaisesMessage(reorder.ReorderError, "HTTP 404"):
                reorder.download(None, "https://jlcpcb.com/g.zip")

    def test_api_download_timeout_is_an_api_error(self):
        from jlcpcb.services.api import JLCAPIClient
        c = JLCAPIClient("app", "access", "secret")
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesMessage(JLCAPIError, "timed out"):
                c.download_file("/file/x")

    @staticmethod
    def api_resp(body, ctype):
        r = mock.MagicMock()
        r.read.return_value = body
        r.headers = {"Content-Type": ctype}
        r.__enter__.return_value = r
        r.__exit__.return_value = False
        return r

    def test_api_download_sends_content_type(self):
        """Без Content-Type JLCPCB відповідав 400 «The request content-type cannot be empty» на кожен Gerber."""
        from jlcpcb.services.api import JLCAPIClient
        c = JLCAPIClient("app", "access", "secret")
        with mock.patch("urllib.request.urlopen", return_value=self.api_resp(b"PK\x03\x04zip", "application/zip")) as op:
            data, ctype, name = c.download_file("/file/download?uuid=abc&businessType=x")
        req = op.call_args.args[0]
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(req.get_method(), "GET")
        self.assertTrue(req.get_header("Authorization").startswith("JOP "))
        self.assertEqual((data, ctype), (b"PK\x03\x04zip", "application/zip"))
        self.assertEqual(name, "jlcpcb_abc.zip")

    def test_api_download_json_refusal_is_an_error_not_a_file(self):
        from jlcpcb.services.api import JLCAPIClient
        c = JLCAPIClient("app", "access", "secret")
        refusal = b'{"code":400,"success":false,"message":"The request content-type cannot be empty."}'
        with mock.patch("urllib.request.urlopen", return_value=self.api_resp(refusal, "application/json")):
            with self.assertRaisesMessage(JLCAPIError, "content-type cannot be empty"):
                c.download_file("/file/x")
        with mock.patch("urllib.request.urlopen", return_value=self.api_resp(b'{"a": 1}', "application/json")):
            self.assertEqual(c.download_file("/file/x")[0], b'{"a": 1}', "JSON-файл без коду відмови — файл")

    def test_public_https_and_redirect_checked(self):
        with mock.patch.object(previews, "_public", lambda host: host != "10.0.0.5"), \
                mock.patch("requests.get", side_effect=[self.resp(302, "https://cdn.jlcpcb.com/g.zip"),
                                                        self.resp()]) as get:
            self.assertEqual(reorder.download(None, "https://jlcpcb.com/g.zip"), b"PK\x03\x04zip")
        self.assertEqual([c.args[0] for c in get.call_args_list],
                         ["https://jlcpcb.com/g.zip", "https://cdn.jlcpcb.com/g.zip"])
        with mock.patch.object(previews, "_public", lambda host: host != "10.0.0.5"), \
                mock.patch("requests.get", side_effect=[self.resp(302, "https://10.0.0.5/admin")]) as get:
            with self.assertRaises(reorder.ReorderError):
                reorder.download(None, "https://jlcpcb.com/g.zip")
        self.assertEqual(get.call_count, 1, "на внутрішню адресу не ходить")
        with mock.patch("requests.get") as get:
            with self.assertRaises(reorder.ReorderError):
                reorder.download(None, "http://jlcpcb.com/g.zip")
        get.assert_not_called()
