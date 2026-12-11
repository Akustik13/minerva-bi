"""💳 Підтвердження оплат: шифрування, ключ даних, сейф (дві половини), занесення без повторів, категорії,
забір із сайту (сайт імітується), пароль бухгалтерії, сторінки й права.

    python manage.py test accounting --settings=tabele.settings_test
"""
import base64
import hashlib
import json
import os
from decimal import Decimal
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings

from accounting.confirmations import analysis, crypto, fetch, store
from accounting.confirmations import vault as vault_mod
from accounting.models import (ConfirmationCategory, ConfirmationEntry, ConfirmationFile, PaymentVault)
from core.shared_cache import cache

KEY_PASSWORD = "test-key-passphrase"
GATE_PASSWORD = "gate-pass-123"


def make_key(passphrase=KEY_PASSWORD, n=2 ** 10):
    """Файл ключа в тому самому форматі, що C:\\Kontoauszug\\tools\\inbox_crypto.new_keys (scrypt дешевший для тестів)."""
    secret = X25519PrivateKey.generate()
    public = crypto.raw_public(secret.public_key())
    kid = crypto.key_id(public).hex()
    salt, nonce = os.urandom(16), os.urandom(12)
    wrapping = Scrypt(salt=salt, length=32, n=n, r=8, p=1).derive(passphrase.encode())
    wrapped = ChaCha20Poly1305(wrapping).encrypt(nonce, crypto.raw_secret(secret), kid.encode())
    data = {"format": "sevskiy-bank-key", "version": 1, "key_id": kid, "created": "2026-12-09T10:00:00+01:00",
            "public": crypto.b64(public), "protected": True,
            "kdf": {"name": "scrypt", "salt": crypto.b64(salt), "n": n, "r": 8, "p": 1},
            "nonce": crypto.b64(nonce), "secret_enc": crypto.b64(wrapped)}
    return json.dumps(data), public


def booking(day, status, amount, name, purpose, iban="DE00TEST", **extra):
    return {"entry_date": f"2026-{day}", "date": f"2026-{day}", "status": status,
            "amount": {"amount": amount, "currency": "EUR"}, "applicant_name": name, "applicant_iban": iban,
            "purpose": purpose, **extra}


def statement(bookings, at="2026-12-04T07:37:08Z"):
    return {"format": "sevskiy-bank-statement", "version": 1, "fetched_at": at,
            "account": {"iban": "DE00OWN", "bic": "TESTDEFF"}, "period": {"from": "2026-11-04", "to": "2026-12-04"},
            "bookings": bookings}


SAMPLE = [
    booking("12-01", "C", "238.00", "Muster Elektronik GmbH", "PO-31728-004 Vorkasse"),
    booking("12-02", "D", "-1250.00", "Lieferant Test Ltd", "Wareneinkauf Test"),
    booking("12-03", "D", "-410.00", "Finanzamt Muenchen", "LOHNST 11/2026"),
    booking("12-03", "D", "-2400.00", "Max Muster", "Gehalt November"),
    booking("12-04", "D", "-9.90", "Postbank", "Kontofuehrung Entgelt", iban=""),
    booking("12-04", "D", "-9.90", "Postbank", "Kontofuehrung Entgelt", iban=""),   # та сама двічі в одному файлі
]


def person(username, role="manager", superuser=False):
    if superuser:
        return User.objects.create_superuser(username, f"{username}@x.y", "p")
    user = User.objects.create_user(username, f"{username}@x.y", "p", is_staff=True)
    user.profile.role = role
    user.profile.save()
    return User.objects.get(pk=user.pk)


class _Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        cache.clear()
        self.key_text, self.public = make_key()
        self.admin = person("boss", superuser=True)
        self.rf = RequestFactory()

    def request(self, user=None):
        from django.contrib.sessions.backends.db import SessionStore
        req = self.rf.get("/accounting/payments/")
        req.user = user or self.admin
        req.session = SessionStore()
        req.META["REMOTE_ADDR"] = "10.0.0.5"
        return req

    def install(self):
        return vault_mod.install_key(self.request(), self.key_text, KEY_PASSWORD)

    def add_file(self, name, doc):
        blob = crypto.seal(json.dumps(doc).encode(), self.public)
        return ConfirmationFile.objects.create(name=name, sha256=hashlib.sha256(blob).hexdigest(), size=len(blob),
                                               data=blob, key_id=crypto.file_key_id(blob))


class CryptoTests(_Base):
    def test_site_format_roundtrip_and_tamper(self):
        _, public = self.key_text, self.public
        secret = crypto.open_key(crypto.parse_key_file(self.key_text), KEY_PASSWORD)
        blob = crypto.seal(json.dumps(statement(SAMPLE)).encode(), public)
        self.assertEqual(crypto.read_statement(blob, secret)["bookings"][0]["applicant_name"], "Muster Elektronik GmbH")
        bad = bytearray(blob)
        bad[-1] ^= 1
        with self.assertRaises(crypto.CryptoError):
            crypto.read_statement(bytes(bad), secret)
        other = X25519PrivateKey.generate()
        with self.assertRaises(crypto.CryptoError):
            crypto.unseal(blob, other)

    def test_key_file_rules(self):
        with self.assertRaises(crypto.CryptoError):
            crypto.open_key(crypto.parse_key_file(self.key_text), "wrong")
        plain = json.loads(self.key_text)
        plain.update(protected=False, secret="x")
        with self.assertRaises(crypto.CryptoError):
            crypto.parse_key_file(json.dumps(plain))
        huge = json.loads(self.key_text)
        huge["kdf"]["n"] = 2 ** 30
        with self.assertRaises(crypto.CryptoError):
            crypto.parse_key_file(json.dumps(huge))

    def test_fingerprint_is_keyed(self):
        a, b = crypto.new_data_key(), crypto.new_data_key()
        canon = store.canonical(SAMPLE[0])
        self.assertNotEqual(crypto.fingerprint(a, canon), crypto.fingerprint(b, canon))
        self.assertEqual(crypto.fingerprint(a, canon), crypto.fingerprint(a, canon))


class VaultTests(_Base):
    def test_install_wraps_data_key_with_owner_key(self):
        dek = self.install()
        v = PaymentVault.get()
        self.assertTrue(v.has_key)
        self.assertNotIn(base64.b64encode(dek), bytes(v.data_key))
        secret = crypto.open_key(crypto.parse_key_file(v.key_file), KEY_PASSWORD)
        self.assertEqual(crypto.unwrap_data_key(v.data_key, secret), dek)
        self.assertNotIn(KEY_PASSWORD, v.key_file)

    def test_split_key_needs_both_halves(self):
        dek = self.install()
        req = self.request()
        cookie = vault_mod.data_open(req, KEY_PASSWORD)
        req.COOKIES[vault_mod.COOKIE] = cookie
        self.assertEqual(vault_mod.data_key(req), dek)
        stored = json.dumps(dict(req.session.items()))
        self.assertNotIn(crypto.b64(dek), stored)
        req.COOKIES[vault_mod.COOKIE] = base64.urlsafe_b64encode(os.urandom(32)).decode()
        self.assertIsNone(vault_mod.data_key(req))                     # чужа половина
        req.COOKIES[vault_mod.COOKIE] = cookie
        other = self.request(person("other", superuser=True))
        other.session = req.session
        other.COOKIES[vault_mod.COOKIE] = cookie
        self.assertIsNone(vault_mod.data_key(other))                   # інша людина
        vault_mod.close(req)
        self.assertIsNone(vault_mod.data_key(req))

    def test_wrong_password_locks_after_five(self):
        self.install()
        req = self.request()
        for _ in range(vault_mod.MAX_FAILS):
            with self.assertRaises(vault_mod.VaultError):
                vault_mod.data_open(req, "nope")
        with self.assertRaisesMessage(vault_mod.VaultError, "Забагато"):
            vault_mod.data_open(req, KEY_PASSWORD)

    def test_replace_key_keeps_data(self):
        dek = self.install()
        new_text, new_public = make_key("second-pass")
        with self.assertRaisesMessage(vault_mod.VaultError, "пароль поточного ключа"):
            vault_mod.install_key(self.request(), new_text, "second-pass")
        self.assertEqual(vault_mod.install_key(self.request(), new_text, "second-pass", KEY_PASSWORD), dek)
        v = PaymentVault.get()
        self.assertEqual(v.key_id, json.loads(new_text)["key_id"])
        self.assertEqual(len(vault_mod.secrets(v, dek)), 2)            # старі файли теж відкриваються


class StoreTests(_Base):
    def test_import_dedup_categories_and_no_plaintext(self):
        dek = self.install()
        store.ensure_defaults(dek)
        self.add_file("20261204-073708.enc", statement(SAMPLE))
        later = [dict(b) for b in SAMPLE] + [booking("12-05", "C", "119.00", "Beispiel AG", "Rechnung 5")]
        later[1]["extra_details"] = "Lieferung 2"           # той самий рядок, новіші подробиці
        self.add_file("20261204-080708.enc", statement(later, at="2026-12-04T08:07:08Z"))
        r = store.import_pending(dek)
        self.assertEqual((r["files"], r["new"], r["updated"]), (2, 7, 1))
        self.assertEqual(ConfirmationEntry.objects.count(), 7)
        self.assertEqual(store.import_pending(dek)["files"], 0)
        entries = store.load(dek)
        by_purpose = {e.purpose: e for e in entries}
        cats = store.categories()
        self.assertEqual(cats[by_purpose["LOHNST 11/2026"].cat].name, "Податок на зарплату")
        self.assertEqual(cats[by_purpose["Gehalt November"].cat].name, "Зарплата")
        self.assertEqual(cats[by_purpose["PO-31728-004 Vorkasse"].cat].name, "Оплати клієнтів")
        self.assertEqual(by_purpose["PO-31728-004 Vorkasse"].refs, ["PO-31728-004"])
        self.assertEqual(by_purpose["Wareneinkauf Test"].row.get("extra_details"), "Lieferung 2")
        self.assertEqual(by_purpose["Wareneinkauf Test"].amount, Decimal("-1250.00"))
        for obj in ConfirmationEntry.objects.all():
            blob = bytes(obj.data)
            for word in (b"Muster", b"Finanzamt", b"Gehalt", b"1250", b"DE00TEST", "Податок".encode()):
                self.assertNotIn(word, blob)
        self.assertNotIn(b"finanzamt", bytes(PaymentVault.get().rules))

    def test_manual_category_survives_rules(self):
        dek = self.install()
        store.ensure_defaults(dek)
        self.add_file("20261204-073708.enc", statement(SAMPLE))
        store.import_pending(dek)
        e = next(x for x in store.load(dek) if x.purpose == "Wareneinkauf Test")
        goods = ConfirmationCategory.objects.get(name="Закупівля товарів")
        store.set_category(dek, e.pk, goods.pk)
        store.recategorize(dek)
        e = next(x for x in store.load(dek) if x.purpose == "Wareneinkauf Test")
        self.assertEqual((e.cat, e.cat_by), (goods.pk, store.MANUAL))
        rule = store.rule_from_entry(dek, e.pk, "name")
        self.assertEqual(rule["has"], "Lieferant Test Ltd")
        self.assertEqual(store.load_rules(dek)[0]["cat"], goods.pk)
        store.set_category(dek, e.pk, "auto")
        e = next(x for x in store.load(dek) if x.purpose == "Wareneinkauf Test")
        self.assertEqual((e.cat, e.cat_by), (goods.pk, store.RULE))

    def test_sign_follows_status(self):
        e = store.make_entry(1, "fp", 0, {"row": booking("12-01", "D", "15.00", "X", "y")})
        self.assertEqual(e.amount, Decimal("-15.00"))
        e = store.make_entry(1, "fp", 0, {"row": booking("12-01", "RD", "-15.00", "X", "y")})
        self.assertEqual(e.amount, Decimal("15.00"))

    def test_analysis_totals_and_transfers(self):
        dek = self.install()
        store.ensure_defaults(dek)
        rows = SAMPLE + [booking("12-04", "D", "-5000.00", "Eigenes Konto", "Umbuchung Tagesgeld")]
        self.add_file("20261204-073708.enc", statement(rows))
        store.import_pending(dek)
        transfer = ConfirmationCategory.objects.get(kind="transfer")
        e = next(x for x in store.load(dek) if x.purpose == "Umbuchung Tagesgeld")
        store.set_category(dek, e.pk, transfer.pk)
        import datetime as dt
        s = analysis.summary(store.load(dek), store.categories(), dt.date(2026, 12, 1), dt.date(2026, 12, 31))
        self.assertEqual(s["totals"]["income"], Decimal("238.00"))
        self.assertEqual(s["totals"]["expense"], Decimal("-4079.80"))
        self.assertEqual(s["totals"]["transfer"], Decimal("-5000.00"))
        self.assertEqual(s["totals"]["result"], Decimal("-3841.80"))
        self.assertEqual(analysis.previous(dt.date(2026, 10, 1), dt.date(2026, 12, 31)),
                         (dt.date(2026, 7, 1), dt.date(2026, 9, 30)))

    def test_iban_glued_to_name(self):
        # приклад IBAN з документації, не справжній рахунок
        e = store.make_entry(1, "fp", 0, {"row": booking("12-01", "D", "15.00", "DE89370400440532013000Max Muster",
                                                          "Gehalt", iban="")})
        self.assertEqual((e.name, e.iban), ("Max Muster", "DE89370400440532013000"))
        self.assertEqual(store.split_name("DE89370400440532013001Max Muster"),
                         ("DE89370400440532013001Max Muster", ""))           # не та контрольна сума — як є
        self.assertEqual(store.split_name("Firma 24 GmbH"), ("Firma 24 GmbH", ""))
        rule = {"cat": 1, "field": "name", "has": "DE89370400440532013000Max Muster", "dir": "any"}
        self.assertEqual(store.match(e, [rule], {1: object()})[0], 1)          # старе правило з IBAN у назві діє

    def test_who_filter(self):
        dek = self.install()
        store.ensure_defaults(dek)
        rows = SAMPLE + [booking("11-03", "D", "-2300.00", "DE89370400440532013000Max Muster", "Gehalt Oktober", iban=""),
                         booking("12-05", "C", "100.00", "Max Muster", "Rueckzahlung")]
        self.add_file("20261204-073708.enc", statement(rows))
        store.import_pending(dek)
        import datetime as dt
        entries, cats = store.load(dek), store.categories()
        s = analysis.summary(entries, cats, dt.date(2026, 12, 1), dt.date(2026, 12, 31), who="max muster")
        self.assertEqual(s["totals"]["n"], 2)
        self.assertEqual(s["totals"]["income"], Decimal("100.00"))
        self.assertEqual(s["totals"]["expense"], Decimal("-2400.00"))
        self.assertEqual(s["prev"]["expense"], Decimal("-2300.00"))            # той самий, хоч IBAN був у назві
        self.assertEqual(len(analysis.by_who(entries, "DE89 3704 0044 0532 0130 00")), 1)
        names = [w["name"] for w in analysis.counterparties(entries, dt.date(2026, 11, 1), dt.date(2026, 12, 31))]
        self.assertEqual(names[0], "Max Muster")
        self.assertEqual(names.count("Max Muster"), 1)

    def test_other_key_file_waits(self):
        dek = self.install()
        _, foreign = make_key()
        blob = crypto.seal(json.dumps(statement(SAMPLE)).encode(), foreign)
        ConfirmationFile.objects.create(name="20261204-073708.enc", sha256=hashlib.sha256(blob).hexdigest(),
                                        size=len(blob), data=blob, key_id=crypto.file_key_id(blob))
        r = store.import_pending(dek)
        self.assertEqual(r["files"], 0)
        f = ConfirmationFile.objects.get()
        self.assertIsNone(f.imported_at)
        self.assertIn("іншим ключем", f.error)


class FakeSite:
    """Сайт з confirmations.php: перевіряє підпис, як PHP (api.webhooks.verify)."""

    def __init__(self, files, secret):
        self.files, self.secret, self.calls = files, secret, []

    def __call__(self, url, data=None, headers=None, **kw):
        from api.webhooks import verify
        self.calls.append(url)
        body = data.decode()
        resp = mock.Mock()
        if not verify(self.secret, body, headers.get("X-Minerva-Signature", "")):
            resp.status_code, resp.text = 401, '{"ok":false}'
            resp.json.return_value = {"ok": False}
            return resp
        req = json.loads(body)
        if req["action"] == "list":
            payload = {"ok": True, "files": [{"name": n, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()}
                                             for n, b in self.files.items()]}
        else:
            b = self.files[req["name"]]
            payload = {"ok": True, "name": req["name"], "size": len(b), "sha256": hashlib.sha256(b).hexdigest(),
                       "data": base64.b64encode(b).decode()}
        resp.status_code, resp.text = 200, json.dumps(payload)
        resp.json.return_value = payload
        return resp


class FetchTests(_Base):
    def setUp(self):
        super().setUp()
        from api.models import Webhook
        self.hook = Webhook.objects.create(name="site", url="https://shop.example.com/api/shop/webhook.php")

    def test_fetch_stores_encrypted_files_once(self):
        blob = crypto.seal(b'{"format":"sevskiy-bank-statement","bookings":[]}', self.public)
        site = FakeSite({"20261204-073708.enc": blob, "20261204-080708.enc": blob}, self.hook.secret)
        with mock.patch("accounting.confirmations.fetch.requests.post", side_effect=site):
            r = fetch.run(force=True)
            self.assertEqual((r["new"], r["site"]), (2, 2))
            self.assertEqual(fetch.run(force=True)["new"], 0)
        self.assertTrue(all(u == "https://shop.example.com/api/shop/confirmations.php" for u in site.calls))
        f = ConfirmationFile.objects.get(name="20261204-073708.enc")
        self.assertEqual(bytes(f.data), blob)
        self.assertIsNone(f.imported_at)
        self.assertTrue(PaymentVault.get().last_fetch_ok)

    def test_wrong_secret_and_bad_checksum(self):
        blob = crypto.seal(b"{}", self.public)
        site = FakeSite({"20261204-073708.enc": blob}, "other-secret")
        with mock.patch("accounting.confirmations.fetch.requests.post", side_effect=site):
            r = fetch.run(force=True)
        self.assertIn("підпис", r["error"])
        self.assertFalse(PaymentVault.get().last_fetch_ok)
        site = FakeSite({"20261204-073708.enc": blob}, self.hook.secret)
        real = site.__call__

        def broken(url, data=None, headers=None, **kw):
            resp = real(url, data=data, headers=headers)
            if json.loads(data)["action"] == "get":
                resp.json.return_value = dict(resp.json.return_value, data=base64.b64encode(b"SVBX1" + b"x" * 90).decode())
            return resp
        with mock.patch("accounting.confirmations.fetch.requests.post", side_effect=broken):
            r = fetch.run(force=True)
        self.assertEqual((r["new"], r["skipped"]), (0, 1))
        self.assertFalse(ConfirmationFile.objects.exists())

    def test_if_due_interval(self):
        v = PaymentVault.get()
        self.assertTrue(fetch.due(v))
        site = FakeSite({}, self.hook.secret)
        with mock.patch("accounting.confirmations.fetch.requests.post", side_effect=site):
            fetch.run()
            self.assertIsNone(fetch.run())          # щойно забирали
        PaymentVault.objects.filter(pk=1).update(fetch_enabled=False, last_fetch_at=None)
        self.assertFalse(fetch.due(PaymentVault.get()))


class PagesTests(_Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def open_gate(self):
        r = self.client.post("/accounting/gate/", {"password": GATE_PASSWORD, "next": "/accounting/payments/"})
        self.assertEqual(r.status_code, 302)

    def setup_all(self):
        self.client.post("/accounting/payments/setup/", {"action": "gate", "new1": GATE_PASSWORD,
                                                         "new2": GATE_PASSWORD})
        self.install()

    def test_gate_closes_whole_accounting(self):
        self.assertEqual(self.client.get("/admin/accounting/").status_code, 200)    # пароля ще немає
        self.setup_all()
        self.client.logout()
        self.client.force_login(self.admin)
        r = self.client.get("/admin/accounting/invoice/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith("/accounting/gate/"))
        self.assertEqual(self.client.post("/accounting/payments/entry/1/", {"cat": ""}).status_code, 403)
        self.assertEqual(self.client.get("/core/panel/accounting.invoice/1/").status_code, 302)
        r = self.client.post("/accounting/gate/", {"password": "wrong-pass", "next": "/admin/accounting/"})
        self.assertEqual(r.status_code, 200)
        self.open_gate()
        self.assertEqual(self.client.get("/admin/accounting/").status_code, 200)
        r = self.client.post("/accounting/gate/", {"password": GATE_PASSWORD, "next": "https://evil.example/"})
        self.assertEqual(r["Location"], "/admin/accounting/")

    def test_unlock_list_and_change(self):
        self.setup_all()
        self.open_gate()
        self.add_file("20261204-073708.enc", statement(SAMPLE))
        r = self.client.get("/accounting/payments/")
        self.assertContains(r, "Пароль ключа")
        self.assertNotContains(r, "Muster Elektronik")
        r = self.client.post("/accounting/payments/unlock/", {"password": "wrong", "next": "/accounting/payments/"})
        self.assertNotIn(vault_mod.COOKIE, r.cookies)
        r = self.client.post("/accounting/payments/unlock/", {"password": KEY_PASSWORD,
                                                              "next": "/accounting/payments/?p=all"})
        self.assertTrue(r.cookies[vault_mod.COOKIE]["httponly"])
        r = self.client.get("/accounting/payments/?p=all")
        self.assertContains(r, "Muster Elektronik GmbH")
        self.assertIn("no-store", r["Cache-Control"])
        pk = next(e.pk for e in store.load(vault_mod.data_key(self._req_with_client())) if e.name == "Max Muster")
        goods = ConfirmationCategory.objects.get(name="Закупівля товарів")
        r = self.client.post(f"/accounting/payments/entry/{pk}/", {"cat": str(goods.pk)})
        self.assertEqual(r.json()["by"], "manual")
        r = self.client.get("/accounting/payments/analysis/?p=custom&from=2026-12-01&to=2026-12-31")
        self.assertContains(r, "238,00")
        r = self.client.get("/accounting/payments/rules/")
        self.assertContains(r, "lohnst")
        self.client.post("/accounting/payments/lock/")
        self.assertNotContains(self.client.get("/accounting/payments/?p=all"), "Muster Elektronik")

    def test_who_filter_pages(self):
        self.setup_all()
        self.open_gate()
        self.add_file("20261204-073708.enc", statement(SAMPLE))
        self.client.post("/accounting/payments/unlock/", {"password": KEY_PASSWORD, "next": "/accounting/payments/"})
        r = self.client.get("/accounting/payments/?p=all&who=Max+Muster")
        self.assertContains(r, "Gehalt November")
        self.assertNotContains(r, "Wareneinkauf Test")
        self.assertContains(r, "Лише операції з")
        self.assertContains(r, 'href="?p=all&amp;who=Lieferant+Test+Ltd"', count=0)
        r = self.client.get("/accounting/payments/?p=all")
        self.assertContains(r, "who=Lieferant+Test+Ltd")
        r = self.client.get("/accounting/payments/analysis/?p=custom&from=2026-12-01&to=2026-12-31&who=Max+Muster")
        self.assertContains(r, "2 400,00")
        self.assertNotContains(r, "1 250,00")
        self.assertContains(r, '<option value="Lieferant Test Ltd">')

    def _req_with_client(self):
        from django.contrib.sessions.backends.db import SessionStore
        req = self.rf.get("/")
        req.user = self.admin
        req.session = SessionStore(self.client.session.session_key)
        req.COOKIES[vault_mod.COOKIE] = self.client.cookies[vault_mod.COOKIE].value
        return req

    def test_rights(self):
        self.setup_all()
        manager = person("mgr", role="manager")
        self.client.force_login(manager)
        self.open_gate()
        self.assertEqual(self.client.get("/accounting/payments/setup/").status_code, 403)
        reader = person("viewer", role="readonly")
        self.client.force_login(reader)
        r = self.client.get("/accounting/payments/")
        self.assertIn(r.status_code, (302, 403))
        self.client.logout()
        r = self.client.get("/accounting/payments/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("login", r["Location"])
