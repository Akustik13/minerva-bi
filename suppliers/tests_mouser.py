"""🧮 Оцінка BOM і Mouser: клієнт API, розбір BOM, підбір деталей, ступені ціни, кошик, замовлення → закупівлі,
сторінки й MCP. Mouser імітується (FakeMouser підміняє requests.request).

python manage.py test suppliers.tests_mouser --settings=tabele.settings_test
"""
import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from inventory.models import Product, ProductComponent, PurchaseOrder
from suppliers.models import BomEstimate, BomLine, MouserChoice, MouserSettings
from suppliers.services import bom, jobs, mouser, mouser_cart, mouser_orders


def raw(mouser_pn, mpn, mfr, stock=1000, breaks=((1, "0,50 €"), (10, "0,30 €"), (100, "0,10 €")), min_=1, mult=1,
        reel=False, lifecycle="Active", raw_price=False):
    return {"MouserPartNumber": mouser_pn, "ManufacturerPartNumber": mpn, "Manufacturer": mfr,
            "Description": f"{mpn} part", "AvailabilityInStock": str(stock), "Availability": f"{stock} In Stock",
            "Min": str(min_), "Mult": str(mult), "LeadTime": "84 Days", "LifecycleStatus": lifecycle,
            "PriceBreaks": [{"Quantity": q, "Price": p, "Currency": "EUR",
                             **({"RawPrice": float(mouser.to_decimal(p))} if raw_price else {})} for q, p in breaks],
            "ProductDetailUrl": f"https://www.mouser.de/ProductDetail/{mouser_pn}", "Reeling": reel,
            "DataSheetUrl": "https://example.com/ds.pdf"}


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data


class FakeMouser:
    def __init__(self, parts=()):
        self.parts = list(parts)
        self.calls = []
        self.carts = {}
        self.history = []
        self.details = {}

    def _price(self, pn, qty):
        p = next(x for x in self.parts if x["MouserPartNumber"] == pn)
        part = mouser.part(p)
        return bom._price_at(part["breaks"], qty)

    def _cart(self, key):
        items = self.carts[key]
        lines, total = [], Decimal("0")
        for it in items:
            unit = self._price(it["MouserPartNumber"], it["Quantity"])
            ext = unit * it["Quantity"]
            total += ext
            lines.append({"MouserPartNumber": it["MouserPartNumber"], "MfrPartNumber": "mpn", "Quantity": it["Quantity"],
                          "UnitPrice": float(unit), "ExtendedPrice": float(ext),
                          "CartItemCustPartNumber": it.get("CustomerPartNumber", ""), "Errors": []})
        return Resp({"Errors": [], "CartKey": key, "CurrencyCode": "EUR", "CartItems": lines,
                     "TotalItemCount": len(lines), "MerchandiseTotal": float(total), "additionalFeesTotal": 0})

    def __call__(self, method, url, params=None, json=None, timeout=None, headers=None):
        path = url.replace(mouser.BASE, "")
        self.calls.append((method, path, dict(params or {}), json))
        if path == "/api/v1/search/partnumber":
            req = json["SearchByPartRequest"]
            exact = req["partSearchOptions"] == "Exact"
            out = []
            for n in req["mouserPartNumber"].split("|"):
                k = mouser.norm(n)
                for p in self.parts:
                    a, b = mouser.norm(p["MouserPartNumber"]), mouser.norm(p["ManufacturerPartNumber"])
                    if (k in (a, b)) if exact else (a.startswith(k) or b.startswith(k)):
                        out.append(p)
            return Resp({"Errors": [], "SearchResults": {"NumberOfResult": len(out), "Parts": out}})
        if path == "/api/v1/search/keyword":
            word = json["SearchByKeywordRequest"]["keyword"].lower()
            out = [p for p in self.parts if word in p["Description"].lower()]
            return Resp({"Errors": [], "SearchResults": {"NumberOfResult": len(out), "Parts": out}})
        if path == "/api/v1/cart/items/insert":
            key = json.get("CartKey") or f"cart-{len(self.carts) + 1}"
            self.carts.setdefault(key, []).extend(json["CartItems"])
            return self._cart(key)
        if path == "/api/v1/cart" and method == "POST":
            self.carts[json["CartKey"]] = list(json["CartItems"])
            return self._cart(json["CartKey"])
        if path == "/api/v1/cart" and method == "GET":
            return self._cart(params["cartKey"])
        if path == "/api/v1/orderhistory/ByDateRange":
            return Resp({"Errors": [], "NumberOfOrders": len(self.history), "OrderHistoryItems": self.history})
        if path == "/api/v1/orderhistory/webOrderNumber":
            return Resp(self.details[params["webOrderNumber"]])
        if path == "/api/v1/orderhistory/salesOrderNumber":
            return Resp(next(d for d in self.details.values() if d["SalesOrderId"] == params["salesOrderNumber"]))
        return Resp({"Errors": [{"Message": "unknown"}]}, 404)


class _Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        from core.shared_cache import cache
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        cache.clear()
        self.addCleanup(cache.clear)
        for mod, name, value in ((mouser, "MIN_INTERVAL", 0), (jobs, "BACKGROUND", False)):
            old = getattr(mod, name)
            setattr(mod, name, value)
            self.addCleanup(setattr, mod, name, old)
        cfg = MouserSettings.get()
        cfg.search_key, cfg.order_key = "s-key", "o-key"
        cfg.save()
        self.user = User.objects.create_superuser("slava", "s@x.y", "p")
        self.fake = FakeMouser([
            raw("71-CRCW060310K0FKEA", "CRCW060310K0FKEA", "Vishay"),
            raw("595-LM358DR", "LM358DR", "Texas Instruments", stock=5000),
            raw("863-LM358DR2G", "LM358DR2G", "onsemi", stock=10),
            raw("511-LM358DT", "LM358DT", "STMicroelectronics"),
            raw("595-TPS7A2033", "TPS7A2033PDBVR", "Texas Instruments", stock=3, min_=1,
                breaks=((1, "1,20 €"), (25, "0,90 €"), (100, "0,60 €")), lifecycle="Obsolete"),
            raw("581-0603YC104K", "06033C104KAT2A", "KYOCERA AVX", stock=20000, min_=10, mult=10,
                breaks=((10, "0,05 €"), (100, "0,02 €"), (1000, "0,008 €")), raw_price=True),
            raw("581-0603YC104K-R", "06033C104KAT2A", "KYOCERA AVX", stock=50000, min_=4000, mult=4000,
                breaks=((4000, "0,004 €"),), reel=True),
        ])
        patcher = mock.patch("suppliers.services.mouser.requests.request", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def estimate(self, lines, boards="1, 10, 100"):
        est = bom.create(self.user, "Test", lines, boards=boards)
        bom.match(est)
        est.refresh_from_db()
        return est


class ParseTests(TestCase):
    def test_prices_and_numbers(self):
        self.assertEqual(mouser.to_decimal("0,123 €"), Decimal("0.123"))
        self.assertEqual(mouser.to_decimal("$1,234.56"), Decimal("1234.56"))
        self.assertEqual(mouser.to_decimal("1.234,56 €"), Decimal("1234.56"))
        self.assertEqual(mouser.to_decimal(0.5), Decimal("0.5"))
        self.assertIsNone(mouser.to_decimal("—"))
        self.assertEqual(mouser.to_int("1.234 In Stock"), 1234)
        self.assertEqual(mouser.to_int("None"), 0)
        self.assertEqual(mouser.lead_days("12 Weeks"), 84)
        self.assertEqual(mouser.lead_days("84 Tage"), 84)

    def test_read_altium_csv(self):
        text = ('"Comment","Description","Designator","Footprint","Quantity","Manufacturer","Manufacturer Part Number"\n'
                '"10k","Resistor","R1, R2","0603","2","Vishay","CRCW060310K0FKEA"\n'
                '"LM358","OpAmp","U1","SOIC8","1","TI","LM358DR"\n'
                '"10k","Resistor","R5","0603","1","Vishay","CRCW060310K0FKEA"\n'
                '"DNP","Not placed","R9","0603","1","Vishay","CRCW0603000"\n')
        headers, rows = bom.read_table(text.encode("utf-8"), "bom.csv")
        m = bom.guess(headers)
        fields = {f: i for i, f in m.items() if f}
        self.assertEqual(headers[fields["mpn"]], "Manufacturer Part Number")
        self.assertEqual(headers[fields["manufacturer"]], "Manufacturer")
        self.assertEqual(headers[fields["refs"]], "Designator")
        lines = bom.rows_to_lines(headers, rows, m)
        self.assertEqual(len(lines), 3)
        res = next(x for x in lines if x["mpn"] == "CRCW060310K0FKEA")
        self.assertEqual(res["qty_per"], Decimal("3"))
        self.assertEqual(res["refs"], "R1, R2, R5")
        self.assertTrue(next(x for x in lines if x["mpn"] == "CRCW0603000")["skip"])

    def test_fit_column_total_row_and_alt_columns(self):
        """Таблиця з шапкою над заголовками, «Fit» (Yes / DNP), «Alt. P/N», рядок «Total» і примітки внизу."""
        import io
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in (["BOM - Main Board"], ["Boards to build", None, 1], [],
                    ["#", "Designators", "Qty / board", "Value", "Description", "Manufacturer", "Manufacturer P/N",
                     "Alt. manufacturer", "Alt. P/N", "Fit", "Qty to order", "Note"],
                    [1, "C1, C2", 2, "10nF", "Capacitor 10nF 0402", "KEMET", "C0402C103K3RACTU", "Murata",
                     "GCM155R71E103KA37D", "Yes", 2, None],
                    [2, "R512", 1, "100R", "Resistor 100R 1206", "Vishay", "CRCW1206100RFKEAHP", "Panasonic",
                     "ERJ-P08F1000V", "DNP", 0, "Do not place"],
                    [None, "Total", 3, None, None, None, None, None, None, None, 3, None],
                    ["Notes"], ["Alt. P/N = approved second source with the same footprint."]):
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        headers, rows = bom.read_table(buf.getvalue(), "board.xlsx")
        m = bom.guess(headers)
        fields = {f: headers[i] for i, f in m.items() if f}
        self.assertEqual(fields["mpn"], "Manufacturer P/N")
        self.assertEqual(fields["manufacturer"], "Manufacturer")
        self.assertEqual(fields["qty"], "Qty / board")
        self.assertEqual(fields["dnp"], "Fit")
        lines = bom.rows_to_lines(headers, rows, m)
        self.assertEqual([x["mpn"] for x in lines], ["C0402C103K3RACTU", "CRCW1206100RFKEAHP"])   # без «Total»
        self.assertFalse(lines[0]["skip"])
        self.assertTrue(lines[1]["skip"])                                       # Fit = DNP — не купувати

    def test_paste_without_qty_counts_refs(self):
        headers, rows = bom.read_table("Reference\tValue\tMPN\nC1-C4\t100n\t06033C104KAT2A\n", "")
        lines = bom.rows_to_lines(headers, rows, bom.guess(headers))
        self.assertEqual(lines[0]["qty_per"], Decimal("4"))

    def test_order_qty_and_breaks(self):
        part = mouser.part(raw("x", "x", "m", min_=10, mult=10, breaks=((10, "0,05"), (100, "0,02"), (1000, "0,008"))))
        self.assertEqual(bom.order_qty(3, part), 10)
        self.assertEqual(bom.order_qty(95, part), 100)
        b = bom.buy(90, part)                      # 90 × 0,05 = 4,50 > 100 × 0,02 = 2,00
        self.assertEqual((b["qty"], b["total"]), (100, Decimal("2.00")))
        self.assertIn("💡", b["note"])
        self.assertEqual(bom.buy(90, part, optimize=False)["qty"], 90)
        b = bom.buy(700, part)                     # 700 × 0,02 = 14 > 1000 × 0,008 = 8
        self.assertEqual(b["qty"], 1000)


class MatchTests(_Base):
    def test_exact_several_none_and_plan(self):
        est = self.estimate([
            {"mpn": "CRCW060310K0FKEA", "manufacturer": "Vishay", "qty_per": 3, "refs": "R1-R3"},
            {"mpn": "LM358", "qty_per": 1},                        # кілька виробників → вибрати
            {"mpn": "06033C104KAT2A", "manufacturer": "AVX", "qty_per": 4},
            {"mpn": "NOPE-123", "qty_per": 1},
            {"mpn": "TPS7A2033PDBVR", "qty_per": 1},
        ])
        lines = {ln.mpn: ln for ln in est.lines.all()}
        self.assertEqual(lines["CRCW060310K0FKEA"].match, BomLine.EXACT)
        self.assertEqual(lines["CRCW060310K0FKEA"].mouser_pn, "71-CRCW060310K0FKEA")
        self.assertEqual(lines["LM358"].match, BomLine.SEVERAL)
        self.assertEqual(lines["LM358"].mouser_pn, "595-LM358DR")          # найбільше на складі, дешевше
        self.assertTrue(lines["LM358"].candidates)
        # стрічка (не котушка 4000 шт) і вигідний ступінь
        self.assertEqual(lines["06033C104KAT2A"].mouser_pn, "581-0603YC104K")
        self.assertEqual(lines["NOPE-123"].match, BomLine.NONE)
        self.assertTrue(lines["TPS7A2033PDBVR"].part["obsolete"])
        data = bom.plan(est, save=False)
        v100 = data["variants"][2]
        self.assertEqual(v100["boards"], 100)
        self.assertEqual(v100["missing"], 1)
        self.assertEqual(v100["short"], 1)                                    # TPS: 3 на складі, треба 100
        self.assertEqual(data["counts"]["obsolete"], 1)
        row = next(r for r in data["rows"] if r["line"].mpn == "06033C104KAT2A")
        self.assertEqual(row["cells"][0]["qty"], 10)                          # 4 → min 10
        self.assertEqual(row["cells"][2]["qty"], 1000)                        # 400 × 0,02 = 8 ≥ 1000 × 0,008 = 8
        est.refresh_from_db()
        self.assertEqual(est.status, BomEstimate.PRICED)
        self.assertEqual(est.currency, "EUR")
        self.assertEqual(len(est.summary["variants"]), 3)

    def test_our_stock_reduces_purchase(self):
        from inventory.models import Location
        from inventory.services.stock import create_movement
        prod = Product.objects.create(sku="CRCW060310K0FKEA", name="10k")
        create_movement(product=prod, tx_type="Incoming", qty=25, location=Location.objects.create(code="MAIN", name="Main"))
        est = self.estimate([{"mpn": "CRCW060310K0FKEA", "qty_per": 1}])
        ln = est.lines.get()
        self.assertEqual(ln.product, prod)
        data = bom.plan(est, save=False)
        cells = data["rows"][0]["cells"]
        self.assertEqual(cells[0]["state"], "stock")                         # 1 плата — усе зі складу
        self.assertEqual(cells[2]["to_buy"], 75)                              # 100 − 25
        est.use_stock = False
        est.save()
        self.assertEqual(bom.plan(est, save=False)["rows"][0]["cells"][2]["to_buy"], 100)

    def test_choice_is_remembered(self):
        est = self.estimate([{"mpn": "LM358", "qty_per": 1}])
        ln = est.lines.get()
        bom.choose(ln, "511-LM358DT", self.user)
        ln.refresh_from_db()
        self.assertEqual((ln.match, ln.mouser_pn), (BomLine.CHOSEN, "511-LM358DT"))
        self.assertTrue(MouserChoice.objects.filter(mpn_key="LM358", mouser_pn="511-LM358DT").exists())
        est2 = self.estimate([{"mpn": "LM358", "qty_per": 2}])
        ln2 = est2.lines.get()
        self.assertEqual((ln2.match, ln2.mouser_pn), (BomLine.CHOSEN, "511-LM358DT"))

    def test_product_bom(self):
        board = Product.objects.create(sku="LNA-1", name="LNA", bom_type="assembled")
        chip = Product.objects.create(sku="CHIP-1", name="Op amp", tech_attributes={"Manufacturer Part Number": "LM358DR"})
        ProductComponent.objects.create(parent=board, component=chip, qty_per=2)
        lines = bom.from_product(board)
        self.assertEqual(lines[0]["mpn"], "LM358DR")
        est = self.estimate(lines)
        ln = est.lines.get()
        self.assertEqual((ln.product, ln.mouser_pn), (chip, "595-LM358DR"))

    def test_cache_saves_calls(self):
        self.estimate([{"mpn": "LM358DR", "qty_per": 1}])
        before = len(self.fake.calls)
        self.estimate([{"mpn": "LM358DR", "qty_per": 1}])
        self.assertEqual(len(self.fake.calls), before)

    def test_bad_key_message(self):
        self.fake.parts = []
        with mock.patch("suppliers.services.mouser.requests.request",
                        return_value=Resp({"Errors": [{"Message": "Invalid unique identifier.", "PropertyName": "API Key"}]},
                                          403)):
            est = bom.create(self.user, "x", [{"mpn": "XYZ-1", "qty_per": 1}])
            with self.assertRaises(mouser.MouserError) as e:
                bom.match(est)
        self.assertIn("ключ", str(e.exception))
        est.refresh_from_db()
        self.assertEqual(est.status, BomEstimate.ERROR)


class CartTests(_Base):
    def test_cart_and_draft_po(self):
        prod = Product.objects.create(sku="R-10K", name="10k")
        est = bom.create(self.user, "Board", [
            {"mpn": "CRCW060310K0FKEA", "qty_per": 3, "sku": "R-10K"}, {"mpn": "LM358DR", "qty_per": 1}])
        bom.match(est)
        est.refresh_from_db()
        snap = mouser_cart.create(est, 10, self.user)
        est.refresh_from_db()
        self.assertEqual(est.cart_key, "cart-1")
        self.assertEqual(est.cart_boards, 10)
        insert = next(c for c in self.fake.calls if c[1] == "/api/v1/cart/items/insert")
        sent = {i["MouserPartNumber"]: i for i in insert[3]["CartItems"]}
        self.assertEqual(sent["71-CRCW060310K0FKEA"]["Quantity"], 30)
        self.assertEqual(sent["71-CRCW060310K0FKEA"]["CustomerPartNumber"], "R-10K")
        self.assertEqual(sent["595-LM358DR"]["CustomerPartNumber"], f"B{est.pk}-2")
        self.assertEqual(len(snap["items"]), 2)
        po = est.purchase_order
        self.assertEqual(po.status, PurchaseOrder.Status.DRAFT)
        self.assertIn("Mouser", po.supplier.name)
        self.assertEqual(po.lines.count(), 2)
        self.assertEqual(po.lines.get(product=prod).qty_ordered, Decimal("30"))
        self.assertIn(str(po), po.notes)
        self.assertEqual(po.ordered_skus, "LM358DR")                         # «Що замовляли» — деталі без товару
        self.assertEqual(bom.bought_before(est.lines.all()), {})             # чернетку ще не купували
        # оновлення: той самий кошик (увесь), та сама чернетка
        mouser_cart.create(est, 100, self.user)
        est.refresh_from_db()
        self.assertTrue(any(c[1] == "/api/v1/cart" and c[0] == "POST" for c in self.fake.calls))
        self.assertEqual(est.cart_key, "cart-1")
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(est.purchase_order.lines.get(product=prod).qty_ordered, Decimal("300"))
        self.assertIn("Mouser Part Number,Quantity", mouser_cart.csv_text(est, 10))


def detail(web, sales, lines, status="Shipped", po_number="", tracking=()):
    return {"WebOrderId": int(web), "SalesOrderId": sales, "OrderStatusName": status, "CurrencyCode": "EUR",
            "OrderDate": "2026-11-20T10:00:00", "PaymentDetail": {"PoNumber": po_number},
            "DeliveryDetail": {"ShippingMethodName": "UPS Express", "TrackingDetails": [
                {"Number": t, "Link": "https://ups.example"} for t in tracking]},
            "SummaryDetail": {"MerchandiseTotal": "12.34", "OrderTotal": "30.00"},
            "OrderLines": [{"Quantity": q, "UnitPrice": u, "ExtPrice": q * u,
                            "ProductInfo": {"MouserPartNumber": pn, "CustomerPartNumber": cpn,
                                            "ManufacturerPartNumber": mpn, "ManufacturerName": "TI",
                                            "PartDescription": "part"}} for pn, cpn, mpn, q, u in lines]}


class OrdersTests(_Base):
    def setUp(self):
        super().setUp()
        self.prod = Product.objects.create(sku="R-10K", name="10k")
        self.fake.history = [{"DateCreated": "2026-11-20T10:00:00", "SalesOrderNumber": "264001",
                              "WebOrderNumber": "11111", "PoNumber": "", "BuyerName": "Slava",
                              "OrderStatusDisplay": "Shipped"}]
        self.fake.details["11111"] = detail("11111", "264001", [
            ("71-CRCW060310K0FKEA", "R-10K", "CRCW060310K0FKEA", 100, 0.0123),
            ("595-LM358DR", "", "LM358DR", 10, 0.25)], tracking=("1Z999",))

    def test_tracking_becomes_incoming_parcel(self):
        from shipping.models import Carrier, Shipment
        Carrier.objects.create(name="UPS", carrier_type="ups", is_active=True)
        mouser_orders.sync(days=30, user=self.user)
        po = PurchaseOrder.objects.get(external_source="mouser")
        parcel = Shipment.objects.get(tracking_number="1Z999")
        self.assertEqual((parcel.direction, parcel.purchase_order_id), ("in", po.pk))
        mouser_orders.sync(days=30, user=self.user)                            # повтор — без другої посилки
        self.assertEqual(Shipment.objects.filter(tracking_number="1Z999").count(), 1)

    def test_import_and_repeat(self):
        out = mouser_orders.sync(days=30, user=self.user)
        self.assertEqual((out["created"], out["updated"], out["errors"]), (1, 0, 0), out)
        po = PurchaseOrder.objects.get(external_source="mouser")
        self.assertEqual((po.external_id, po.supplier_order_no), ("11111", "264001"))
        self.assertEqual(po.order_date, datetime.date(2026, 11, 20))
        self.assertEqual(po.status, PurchaseOrder.Status.ORDERED)
        self.assertEqual(po.total_price, Decimal("12.34"))
        lines = {l.external_sku: l for l in po.lines.all()}
        self.assertEqual(lines["71-CRCW060310K0FKEA"].product, self.prod)
        self.assertIsNone(lines["595-LM358DR"].product)                     # без товару — на склад не впливає
        self.assertEqual(lines["595-LM358DR"].qty_ordered, Decimal("10"))
        self.assertEqual(po.tracking_number, "1Z999")
        self.assertEqual(po.ordered_skus, "LM358DR")
        out = mouser_orders.sync(days=30, user=self.user)
        self.assertEqual((out["created"], out["updated"]), (0, 1))
        self.assertEqual(PurchaseOrder.objects.filter(external_source="mouser").count(), 1)
        self.assertEqual(po.lines.count(), 2)
        po.refresh_from_db()
        self.assertEqual(po.ordered_skus, "LM358DR")                         # повтор не дописує вдруге
        self.assertEqual(mouser_orders.ordered_text("TR240401-01, lm358dr", ["LM358DR", "X1"]), "TR240401-01, lm358dr, X1")
        rows = mouser_orders.history(days=30)
        self.assertEqual(rows[0]["po"], po)

    def test_draft_po_linked_by_po_number(self):
        est = bom.create(self.user, "Board", [{"mpn": "CRCW060310K0FKEA", "qty_per": 1, "sku": "R-10K"}])
        bom.match(est)
        est.refresh_from_db()
        mouser_cart.create(est, 100, self.user)
        est.refresh_from_db()
        draft = est.purchase_order
        self.fake.history[0]["PoNumber"] = str(draft)
        self.fake.details["11111"]["PaymentDetail"]["PoNumber"] = str(draft)
        mouser_orders.sync(days=30)
        draft.refresh_from_db()
        self.assertEqual((draft.external_source, draft.external_id), ("mouser", "11111"))
        self.assertEqual(draft.status, PurchaseOrder.Status.ORDERED)
        self.assertEqual(PurchaseOrder.objects.count(), 1)

    def test_cancelled_in_mouser(self):
        self.fake.details["11111"]["OrderStatusName"] = "Cancelled"
        mouser_orders.sync(days=30)
        self.assertEqual(PurchaseOrder.objects.get(external_source="mouser").status, PurchaseOrder.Status.CANCELLED)

    def test_auto_due(self):
        self.assertFalse(mouser_orders.due())
        MouserSettings.objects.filter(pk=1).update(orders_auto=True)
        self.assertTrue(mouser_orders.due())
        mouser_orders.auto()
        self.assertTrue(PurchaseOrder.objects.filter(external_source="mouser").exists())
        self.assertFalse(mouser_orders.due())
        self.assertIn("нових закупівель 1", MouserSettings.get().orders_result)


class PagesTests(_Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_new_paste_preview_create_work(self):
        url = reverse("admin:suppliers_bomestimate_new")
        r = self.client.post(url, {"name": "Board A", "text": "MPN\tQty\tRef\nLM358DR\t2\tU1,U2\n", "boards": "5, 50"})
        self.assertEqual(r.status_code, 200)
        token = r.context["table"]["token"]
        cols = {f"col_{c['i']}": c["field"] for c in r.context["table"]["cols"]}
        self.assertEqual(sorted(cols.values()), ["mpn", "qty", "refs"])
        r = self.client.post(url, {"stage": "create", "token": token, **cols})
        est = BomEstimate.objects.get(name="Board A")
        self.assertRedirects(r, reverse("admin:suppliers_bomestimate_work", args=[est.pk]) + "?job=" +
                             r.url.split("job=")[1], fetch_redirect_response=False)
        self.assertEqual(est.boards, "5, 50")
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertContains(r, "595-LM358DR")
        self.assertContains(r, "Тираж 50 шт")
        r = self.client.get(reverse("admin:suppliers_bomestimate_export", args=[est.pk]))
        self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse("admin:suppliers_bomestimate_action", args=[est.pk]),
                             {"do": "settings", "boards": "1, 2", "spare_pct": "10", "use_stock": "on"})
        est.refresh_from_db()
        self.assertEqual((est.boards, est.spare_pct, est.optimize_breaks), ("1, 2", 10, False))
        r = self.client.post(reverse("admin:suppliers_bomestimate_action", args=[est.pk]),
                             {"do": "cart", "boards": "2", "draft_po": "on"})
        est.refresh_from_db()
        self.assertTrue(est.cart_key)
        self.assertTrue(est.purchase_order_id)
        r = self.client.get(reverse("admin:suppliers_bomestimate_search", args=[est.pk]) + "?q=LM358")
        self.assertGreaterEqual(len(r.json()["parts"]), 3)

    def test_preview_shows_every_row_and_what_it_becomes(self):
        """Крок 2 — усі рядки (не перші 10) і що з кожного вийде; підсумок позицій."""
        rows = "".join(f"C{i}\t1\tPART-{i:03d}\tYes\n" for i in range(1, 15))
        text = ("Ref\tQty\tMPN\tFit\n" + rows + "C99\t1\tPART-001\tYes\n" + "R9\t1\tPART-DNP\tDNP\n"
                + "Total\t16\t\t\n")
        r = self.client.post(reverse("admin:suppliers_bomestimate_new"), {"name": "Big", "text": text, "boards": "1"})
        table = r.context["table"]
        self.assertEqual((table["count"], table["shown"]), (17, 17))
        states = [x["state"] for x in table["rows"]]
        self.assertEqual(states[0], ("line", 1))
        self.assertEqual(states[14], ("merged", 1))                          # той самий MPN, що в рядку 1
        self.assertEqual(states[15], ("skip", 15))                           # Fit = DNP
        self.assertEqual(states[16], ("ignored", None))                      # «Total»
        self.assertEqual(table["summary"], {"lines": 15, "buy": 14, "skip": 1, "merged": 1, "ignored": 1})
        self.assertContains(r, "PART-014")                                    # 14-й рядок теж на сторінці
        self.assertContains(r, "позицій: 15")
        self.assertContains(r, "↳ до № 1")
        self.assertContains(r, "— пропущено")

    def test_action_is_post_only_and_rights(self):
        est = bom.create(self.user, "x", [{"mpn": "LM358DR", "qty_per": 1}])
        url = reverse("admin:suppliers_bomestimate_action", args=[est.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        ro = User.objects.create_user("ro", "ro@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        self.client.force_login(ro)
        work = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertIn(work.status_code, (302, 403, 404))
        self.assertIn(self.client.post(url, {"do": "skip"}).status_code, (302, 403, 404))
        est.refresh_from_db()
        self.assertFalse(est.lines.get().skip)
        self.assertNotEqual(self.client.get(reverse("admin:suppliers_mousersettings_change", args=[1])).status_code, 200)

    def test_orders_page_and_import(self):
        self.fake.history = [{"DateCreated": "2026-11-20T10:00:00", "SalesOrderNumber": "264001",
                              "WebOrderNumber": "11111", "PoNumber": "", "BuyerName": "", "OrderStatusDisplay": "Open"}]
        self.fake.details["11111"] = detail("11111", "264001", [("595-LM358DR", "", "LM358DR", 10, 0.25)])
        url = reverse("admin:suppliers_bomestimate_orders")
        r = self.client.get(url)
        self.assertContains(r, "264001")
        r = self.client.get(reverse("admin:suppliers_bomestimate_order_detail") + "?web=11111")
        self.assertEqual(r.json()["lines"][0]["mouser_pn"], "595-LM358DR")
        self.client.post(url, {"which": "selected", "order": "11111", "days": "60"})
        self.assertTrue(PurchaseOrder.objects.filter(external_source="mouser", external_id="11111").exists())

    def test_settings_check(self):
        r = self.client.post(reverse("admin:suppliers_mousersettings_check"), {})
        names = {s["name"]: s for s in r.json()["sections"]}
        self.assertTrue(names["Search API"]["ok"], names)
        self.assertTrue(names["Cart / Order API"]["ok"], names)


class MCPTests(_Base):
    def ctx(self):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))

    def call(self, tool, **args):
        from agent import tools
        ctx = self.ctx()
        out, err = tools.run(ctx, tool, args)
        self.assertFalse(err, out)
        return out, ctx

    def test_tools_listed(self):
        from agent import mcp, toolsets
        names = {t["name"] for t in toolsets.tools_for(self.user)}
        want = {"mouser_search", "estimate_bom", "find_bom_estimates", "get_bom_estimate", "mouser_orders",
                "get_mouser_order", "propose_bom_estimate", "propose_bom_choice", "propose_mouser_cart",
                "propose_mouser_import"}
        self.assertTrue(want <= names)
        self.assertTrue(want <= set(mcp.names(self.user)))
        ro = User.objects.create_user("ro", "ro@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        ro = User.objects.get(pk=ro.pk)
        self.assertFalse(want & {t["name"] for t in toolsets.tools_for(ro)})

    def test_search_and_estimate_without_saving(self):
        out, _ = self.call("mouser_search", part_numbers=["LM358DR"])
        self.assertIn("595-LM358DR", out)
        out, _ = self.call("estimate_bom", lines=[{"mpn": "LM358DR", "qty": 2}, {"mpn": "NOPE", "qty": 1}],
                           boards=[10])
        self.assertIn("Тираж 10", out)
        self.assertIn("595-LM358DR", out)
        self.assertFalse(BomEstimate.objects.exists())                       # оцінка без збереження

    def test_propose_estimate_choice_cart_import(self):
        from agent import decide
        from agent.models import AgentProposal
        _, ctx = self.call("propose_bom_estimate", name="From agent", lines=[{"mpn": "LM358", "qty": 1}],
                           boards=[10], evidence="user asked")
        p = AgentProposal.objects.get(task=ctx.task)
        self.assertEqual(p.kind, AgentProposal.MOUSER)
        self.assertEqual(decide.apply_one(p, self.user), "")
        est = BomEstimate.objects.get(name="From agent")
        self.assertEqual(est.lines.get().mouser_pn, "595-LM358DR")          # пошук уже пройшов (jobs без фону)
        out, _ = self.call("get_bom_estimate", estimate=est.pk)
        self.assertIn("❔", out)
        _, ctx = self.call("propose_bom_choice", estimate=est.pk, position=1, mouser_pn="511-LM358DT", evidence="ST")
        self.assertEqual(decide.apply_one(AgentProposal.objects.get(task=ctx.task), self.user), "")
        self.assertEqual(est.lines.get().mouser_pn, "511-LM358DT")
        _, ctx = self.call("propose_mouser_cart", estimate=est.pk, boards=10, evidence="order")
        self.assertEqual(decide.apply_one(AgentProposal.objects.get(task=ctx.task), self.user), "")
        est.refresh_from_db()
        self.assertTrue(est.cart_key and est.purchase_order_id)
        self.fake.history = [{"DateCreated": "2026-11-20T10:00:00", "SalesOrderNumber": "264001",
                              "WebOrderNumber": "11111", "PoNumber": "", "BuyerName": "", "OrderStatusDisplay": "Open"}]
        self.fake.details["11111"] = detail("11111", "264001", [("511-LM358DT", f"B{est.pk}-1", "LM358DT", 10, 0.3)])
        out, _ = self.call("mouser_orders", days=30)
        self.assertIn("ще не в закупівлях", out)
        out, _ = self.call("get_mouser_order", order="11111")
        self.assertIn("511-LM358DT", out)
        _, ctx = self.call("propose_mouser_import", orders=["11111"], evidence="sync")
        self.assertEqual(decide.apply_one(AgentProposal.objects.get(task=ctx.task), self.user), "")
        self.assertTrue(PurchaseOrder.objects.filter(external_source="mouser", external_id="11111").exists())
