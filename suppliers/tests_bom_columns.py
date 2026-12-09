"""⚙ Колонки Excel оцінки BOM — вибір людини (bom_columns) у файлі для mouser.de, CSV і «⬇ Excel» оцінки."""
import io

from django.contrib.auth.models import User
from django.urls import reverse
from openpyxl import load_workbook

from suppliers.services import bom_columns, mouser_cart
from suppliers.tests_mouser import _Base


def _sheet(content):
    return list(load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True))


class ColumnsTests(_Base):
    def setUp(self):
        super().setUp()
        self.est = self.estimate([
            {"mpn": "LM358DR", "manufacturer": "Texas Instruments", "description": "Dual OpAmp", "refs": "U1",
             "qty_per": 1},
            {"mpn": "NOT-ON-MOUSER-1", "manufacturer": "Nobody", "description": "Odd part", "refs": "X1",
             "qty_per": 1},
        ], boards="1, 10")

    def _prefs(self):
        """Вибір з бази (self.user.profile у тесті — завантажений раніше за запити сторінки)."""
        return bom_columns.prefs(User.objects.get(pk=self.user.pk))

    def test_default_is_every_column(self):
        p = bom_columns.prefs(self.user)
        self.assertEqual(p["upload"], list(bom_columns.UPLOAD_KEYS))
        self.assertEqual(p["estimate"], list(bom_columns.ESTIMATE_KEYS))
        self.assertEqual(p["custom"], {"upload": False, "estimate": False})

    def test_clean_rules(self):
        """«Кількість» — завжди, хоча б один номер деталі; порядок — як у файлі."""
        self.assertEqual(bom_columns.clean_upload(["refs", "mpn", "junk"]), ["qty", "mpn", "refs"])
        with self.assertRaises(bom_columns.ColumnsError):
            bom_columns.clean_upload(["description", "qty"])
        with self.assertRaises(bom_columns.ColumnsError):
            bom_columns.clean_estimate([])

    def test_save_keeps_other_prefs_and_reset(self):
        prof = self.user.profile
        prof.ui_prefs = {"theme": "dark", "menu": {"mode": "simple"}}
        prof.save(update_fields=["ui_prefs"])
        bom_columns.save(self.user, upload=["mouser_pn", "qty"])
        prof.refresh_from_db()
        self.assertEqual(prof.ui_prefs["theme"], "dark")
        self.assertEqual(prof.ui_prefs["menu"], {"mode": "simple"})
        self.assertEqual(prof.ui_prefs["bom_export"], {"upload": ["mouser_pn", "qty"]})
        p = bom_columns.prefs(self.user)
        self.assertEqual(p["custom"], {"upload": True, "estimate": False})
        with self.assertRaises(bom_columns.ColumnsError):
            bom_columns.save(self.user, upload=["refs"])
        self.assertEqual(bom_columns.prefs(self.user)["upload"], ["mouser_pn", "qty"])   # нічого не записано
        bom_columns.save(self.user, reset=True)
        prof.refresh_from_db()
        self.assertNotIn("bom_export", prof.ui_prefs)
        self.assertEqual(prof.ui_prefs["theme"], "dark")

    def test_upload_file_with_chosen_columns(self):
        cols, rows = mouser_cart.upload_table(self.est, 10, ["mouser_pn", "qty", "mpn"])
        self.assertEqual([h for _, h, _ in cols], ["Mouser Part Number", "Quantity", "Manufacturer Part Number"])
        self.assertIn(["595-LM358DR", 10, "LM358DR"], rows)
        self.assertIn(["", 10, "NOT-ON-MOUSER-1"], rows)
        # без MPN — не знайдене на Mouser не потрапляє (номера деталі немає)
        _, rows = mouser_cart.upload_table(self.est, 10, ["mouser_pn", "qty"])
        self.assertEqual(rows, [["595-LM358DR", 10]])
        self.assertEqual(mouser_cart.csv_text(self.est, 10, ["mouser_pn", "qty"]).splitlines(),
                         ["Mouser Part Number,Quantity", "595-LM358DR,10"])

    def test_estimate_xlsx_columns(self):
        rows = _sheet(bom_columns.estimate_xlsx(self.est, ["mpn", "v_total", "url"]))
        self.assertEqual(rows[0][:4], ("MPN", "1 шт: сума", "10 шт: сума", "Посилання"))
        self.assertEqual(rows[1][0], "LM358DR")
        self.assertIn(("Тираж", "Разом", "Валюта", "За 1 шт", "Коли буде все"), rows)
        full = _sheet(bom_columns.estimate_xlsx(self.est))
        self.assertEqual(full[0][:3], ("№", "Позначення", "MPN"))
        self.assertEqual(full[0][5], "Взято замість оригіналу")
        self.assertEqual(full[0][14:17], ("1 шт: купити", "1 шт: ціна", "1 шт: сума"))
        self.assertEqual(full[0][-1], "Посилання")

    def test_view_saves_and_downloads_use_choice(self):
        self.client.force_login(self.user)
        url = reverse("admin:suppliers_bomestimate_columns")
        work = reverse("admin:suppliers_bomestimate_work", args=[self.est.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        r = self.client.get(work)
        self.assertContains(r, 'id="bw-cols"')
        self.assertContains(r, "⚙ Колонки")
        r = self.client.post(url, {"est": self.est.pk, "sections": ["upload", "estimate"],
                                   "up": ["mouser_pn", "mpn"], "est_col": ["mpn", "v_qty"]})
        self.assertRedirects(r, work, fetch_redirect_response=False)
        r = self.client.get(reverse("admin:suppliers_bomestimate_mouser_xlsx", args=[self.est.pk]), {"boards": 10})
        self.assertEqual(_sheet(r.content)[0], ("Mouser Part Number", "Quantity", "Manufacturer Part Number"))
        r = self.client.get(reverse("admin:suppliers_bomestimate_csv", args=[self.est.pk]), {"boards": 1})
        self.assertTrue(r.content.decode("utf-8-sig").startswith("Mouser Part Number,Quantity,Manufacturer Part Number"))
        r = self.client.get(reverse("admin:suppliers_bomestimate_export", args=[self.est.pk]))
        self.assertEqual(_sheet(r.content)[0][:4], ("MPN", "1 шт: купити", "10 шт: купити", None))
        self.assertContains(self.client.get(work), "⚙ Колонки 3/7")
        # лише один розділ форми — інший не змінюється; неможливий вибір — повідомлення, нічого не записано
        self.client.post(url, {"est": self.est.pk, "sections": ["estimate"], "est_col": ["mpn"]})
        self.assertEqual(self._prefs()["upload"], ["mouser_pn", "qty", "mpn"])
        r = self.client.post(url, {"est": self.est.pk, "sections": ["upload"], "up": ["refs"]}, follow=True)
        self.assertContains(r, "хоча б одну колонку з номером деталі")
        self.assertEqual(self._prefs()["upload"], ["mouser_pn", "qty", "mpn"])
        self.client.post(url, {"est": self.est.pk, "reset": "1"})
        self.assertEqual(self._prefs()["custom"], {"upload": False, "estimate": False})

    def test_choice_is_per_person(self):
        other = User.objects.create_superuser("olena", "o@x.y", "p")
        bom_columns.save(self.user, estimate=["mpn"])
        self.assertEqual(bom_columns.prefs(other)["estimate"], list(bom_columns.ESTIMATE_KEYS))
