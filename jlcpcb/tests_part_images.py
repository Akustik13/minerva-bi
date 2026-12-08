"""🖼 Фото деталей JLCPCB у Minerva: jlcpcb/services/part_images.py (копія підписаного фото сховища JLCPCB у
MEDIA_ROOT/thumbs/jlc/), parts_api (посилання з пошуку сайту, site_part), оцінка BOM 🟩 JLCPCB і майстер нового
замовлення. Мережі немає: завантаження фото підмінено, сайт і Open API JLCPCB — фейки з tests_wizard.

python manage.py test jlcpcb.tests_part_images --settings=tabele.settings_test
"""
import io
import os
import shutil
import tempfile
import time
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from jlcpcb.services import part_images, parts, parts_api
from jlcpcb.tests_wizard import Base as WizardBase, FakeSite as WizardSite, site_row
from suppliers.services import bom, jlc_parts
from suppliers.tests_bom_jlcpcb import FakeSite as BomSite, _JL

SRC = "https://jlcpcb-prod.oss-cn-hongkong.aliyuncs.com/image/C25804_big.jpg?x-oss-expires=1800&x-oss-signature=abc"


def picture_bytes(size=(500, 300), mode="RGB", fmt="PNG") -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30)).save(out, fmt)
    return out.getvalue()


def with_pictures(site):
    """Пошук сайту з посиланнями на фото, як у справжньої відповіді jlcpcb.com (рядки фейка не змінюються)."""
    def call(body):
        data = site(body)
        rows = [{**r, "minImageAccessIdUrl": SRC.replace("C25804", r["componentCode"]) + "&small=1",
                 "productBigImageAccessIdUrl": SRC.replace("C25804", r["componentCode"])}
                for r in (data.get("componentPageInfo") or {}).get("list") or []]
        return {"componentPageInfo": {"list": rows}}
    call.calls = getattr(site, "calls", [])
    return call


class _Media:
    """Тимчасова MEDIA_ROOT і підміна завантаження: self.got — які адреси «завантажено»."""

    def media(self):
        from core.shared_cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        over = override_settings(MEDIA_ROOT=self.root)
        over.enable()
        self.addCleanup(over.disable)
        self.got, self.body = [], picture_bytes()

        def fake(src):
            self.got.append(src)
            return self.body
        p = mock.patch.object(part_images, "_download", fake)
        p.start()
        self.addCleanup(p.stop)

    def file(self, code, ext="jpg"):
        return os.path.join(self.root, "thumbs", "jlc", f"{code}.{ext}")


class FillTests(_Media, TestCase):
    def setUp(self):
        self.media()

    def item(self, code="C25804", src=SRC, at=None):
        return {"code": code, "image_src": src, "image_at": int(time.time()) if at is None else at}

    def test_fresh_link_is_copied_shrunk_and_link_dropped(self):
        it = self.item()
        part_images.fill([it])
        self.assertEqual(self.got, [SRC])
        self.assertTrue(it["image"].startswith("/media/thumbs/jlc/C25804.jpg?v="))
        self.assertNotIn("image_src", it)                       # підписаного посилання в базі не лишається
        self.assertNotIn("image_at", it)
        from PIL import Image
        with Image.open(self.file("C25804")) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertLessEqual(max(im.size), part_images.SIZE)
        again = self.item()                                     # уже є — більше не завантажуємо
        part_images.fill([again])
        self.assertEqual(len(self.got), 1)
        self.assertEqual(again["image"], it["image"])
        self.assertEqual(part_images.existing("c25804"), it["image"])

    def test_estimate_part_key_and_transparent_png(self):
        self.body = picture_bytes(mode="RGBA")
        it = {"mouser_pn": "C1525", "image_src": SRC, "image_at": int(time.time())}
        part_images.fill([it])
        self.assertTrue(it["image"].startswith("/media/thumbs/jlc/C1525.png?v="))
        self.assertTrue(os.path.isfile(self.file("C1525", "png")))

    def test_only_https_links_of_jlcpcb_storage(self):
        bad = [self.item("C1", "https://example.com/x.jpg"), self.item("C2", SRC.replace("https", "http", 1)),
               self.item("C3", "https://aliyuncs.com.evil.example/x.jpg"), self.item("C4", "javascript:alert(1)"),
               self.item("C5", "")]
        part_images.fill(bad)
        self.assertEqual(self.got, [])
        self.assertTrue(all(not it.get("image") and "image_src" not in it for it in bad))

    def test_stale_link_is_not_used(self):
        it = self.item(at=int(time.time()) - part_images.FRESH_SECONDS - 5)
        part_images.fill([it])
        self.assertEqual(self.got, [])
        self.assertNotIn("image_src", it)
        self.assertFalse(it.get("image"))

    def test_not_a_picture_pauses_this_code(self):
        self.body = b"<html>no</html>"
        part_images.fill([self.item()])
        part_images.fill([self.item()])
        self.assertEqual(len(self.got), 1)                      # невдача — пауза FAIL_TTL
        self.assertFalse(os.path.exists(self.file("C25804")))

    def test_bad_codes_never_become_paths(self):
        for code in ("../x", "C1/../../etc", "X25804", "C", ""):
            self.assertEqual(part_images.existing(code), "")
        it = self.item("../../evil")
        part_images.fill([it])
        self.assertEqual(self.got, [])

    def test_removed_file_clears_image(self):
        it = self.item()
        part_images.fill([it])
        os.remove(self.file("C25804"))
        part_images.fill([it])
        self.assertEqual(it["image"], "")

    def test_backfill_asks_the_site_by_code(self):
        class Client:
            site_enabled = True

            def __init__(self):
                self.asked = []

            def site_part(self, code):
                self.asked.append(code)
                return [{"code": code, "image_src": SRC, "image_at": int(time.time())}] if code == "C99999" else []

        c = Client()
        items = [{"mouser_pn": "C99999"}, {"code": "C8734"}, {"code": "C99999"}, {"code": "C1", "image": "/x"}]
        self.assertEqual(part_images.backfill(items, client=c), 2)
        self.assertEqual(c.asked, ["C99999", "C8734"])
        self.assertTrue(items[0]["image"].startswith("/media/thumbs/jlc/C99999.jpg"))
        self.assertEqual(items[2]["image"], items[0]["image"])
        self.assertFalse(items[1].get("image"))
        c2 = Client()
        part_images.backfill([{"code": "C99999"}], client=c2)   # файл уже є — сайт не питаємо
        self.assertEqual(c2.asked, [])
        off = Client()
        off.site_enabled = False
        self.assertEqual(part_images.backfill([{"code": "C8734"}], client=off), 0)
        self.assertEqual(off.asked, [])


class ApiTests(_Media, TestCase):
    def setUp(self):
        self.media()

    def test_site_row_keeps_link_official_has_none(self):
        row = {**site_row("C25804", "0402WGF1002TCE", "UNI-ROYAL", "0402", "10k", 1, 0.001),
               "minImageAccessIdUrl": SRC + "&small=1", "productBigImageAccessIdUrl": SRC}
        p = parts_api.normalize(row)
        self.assertEqual(p["image_src"], SRC)                   # велике фото першим
        self.assertLessEqual(time.time() - p["image_at"], 5)
        self.assertNotIn("image_src", parts_api.normalize({"componentCode": "C99999", "componentModel": "X"}))

    def test_site_part_is_exact_and_not_cached(self):
        site = with_pictures(WizardSite())
        c = parts_api.Client(api=None, site=site, site_enabled=True)
        got = c.site_part("c25804")
        self.assertEqual([p["code"] for p in got], ["C25804"])
        self.assertEqual(got[0]["image_src"], SRC)
        c.site_part("C25804")
        self.assertEqual(len(site.calls), 2)                    # без кешу — посилання щоразу свіже
        self.assertEqual(c.site_part("../x"), [])
        self.assertEqual(parts_api.Client(api=None, site=site, site_enabled=False).site_part("C25804"), [])


class ImageUrlTests(TestCase):
    def test_own_copy_and_https_only(self):
        self.assertEqual(bom.image_url({"image": "/media/thumbs/jlc/C1.jpg?v=1"}), "/media/thumbs/jlc/C1.jpg?v=1")
        for bad in ("/media/thumbs/../orders/x.pdf", "/media/orders/x.jpg", '/media/thumbs/a".jpg',
                    "/media/thumbs/a b.jpg", "javascript:alert(1)", "/media/thumbs/" + "x" * 300):
            self.assertEqual(bom.image_url({"image": bad}), "", bad)
        self.assertEqual(bom.image_url({"image": "http://x.y/a.jpg"}), "https://x.y/a.jpg")


class EstimateTests(_Media, _JL):
    def setUp(self):
        super().setUp()
        self.media()
        self.site = with_pictures(BomSite())

    def test_found_parts_get_pictures_and_no_link_is_stored(self):
        from suppliers.admin_mouser import picture
        est = self.jl_estimate([{"mpn": "0402WGF1002TCE", "qty_per": 1, "refs": "R1"},
                                {"mpn": "STM32F103C8T6", "qty_per": 1, "refs": "U1"}])
        r1 = est.lines.get(refs="R1")
        self.assertTrue(r1.part["image"].startswith("/media/thumbs/jlc/C25804.jpg"))
        for ln in est.lines.all():
            self.assertNotIn("image_src", ln.part)
            self.assertFalse(any("image_src" in c for c in ln.candidates or []))
        pic = picture(r1, r1.part, "JLCPCB")
        self.assertEqual(pic["src"], r1.part["image"])
        self.assertFalse(pic["ext"])
        self.assertIn("JLCPCB", pic["title"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertContains(page, r1.part["image"])

    def test_backfill_for_parts_without_picture(self):
        est = self.jl_estimate([{"mpn": "0402WGF1002TCE", "qty_per": 1, "refs": "R1"}])
        ln = est.lines.get()
        os.remove(self.file("C25804"))
        ln.part = {**ln.part, "image": ""}                      # як деталь з Open API за C-номером
        ln.save(update_fields=["part"])
        self.assertEqual(jlc_parts.backfill_estimate(est), 1)
        ln.refresh_from_db()
        self.assertTrue(ln.part["image"].startswith("/media/thumbs/jlc/C25804.jpg"))


class WizardTests(WizardBase):
    def setUp(self):
        super().setUp()
        self.got = []

        def fake(src):
            self.got.append(src)
            return picture_bytes()
        p = mock.patch.object(part_images, "_download", fake)
        p.start()
        self.addCleanup(p.stop)
        self.site = with_pictures(self.site)

    def test_match_search_and_page(self):
        d = self.draft()
        parts.start_match(d, self.user)
        u = self.line(d, "U1")
        self.assertTrue(u.part["image"].startswith("/media/thumbs/jlc/C8734.jpg"))
        for ln in d.lines.all():
            self.assertNotIn("image_src", ln.part or {})
            self.assertFalse(any("image_src" in c for c in ln.candidates or []))
        res = parts.search("STM32F103", self.line(d, "U1"))
        self.assertTrue(res["parts"])
        self.assertTrue(all("image_src" not in r for r in res["parts"]))
        self.assertTrue(res["parts"][0]["image"].startswith("/media/thumbs/jlc/"))
        self.client.force_login(self.user)
        page = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertContains(page, 'class="jw-pic"')
        self.assertContains(page, u.part["image"])
