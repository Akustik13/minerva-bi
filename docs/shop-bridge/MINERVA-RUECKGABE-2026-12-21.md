# Minerva · Rückgabe an die Shopentwicklung

21.12.2026 · Antwort auf „Arbeitsauftrag für die Anbindung des Sevskiy-Webshops“ (17.12.2026, Rev001) · Shop
`sevskiy_de` · API-Basis `/api/v1/`

**Stand:** in Minerva umgesetzt und automatisch getestet (Branch `feat/shop-order-bridge`), **noch nicht auf dem
Produktivserver eingespielt** und **in keinem Shop eingeschaltet**. Alle neuen Funktionen hängen an vier Schaltern
pro Shop, Standard *aus*. Ausgeschaltet antwortet Minerva wie bisher (keine bestehenden Felder oder Routen geändert).
Für Umsetzung und Tests wurden keine produktiven Mails, Nachsendungen, Lagerbewegungen oder Zahlungsänderungen
ausgelöst. Alle Beispiele unten sind fiktiv und stammen aus einer isolierten Testdatenbank.

## Schalter (Minerva → Shop „Sevskiy“ → „🔁 Datenaustausch mit der Website“)

| Schalter | Wirkung |
|---|---|
| `bridge_fields` – Zusätzliche Auftragsfelder | `site_ref`, `customer_ref`, `kind`, `totals`, `paid_at` / `payment_date`, `payment_processing`, `stock_status`, `shipment_complete`, Übergabezeiten, Zolldaten je Position, stabile Positions-IDs in `orders/` und Shopkarte; `409 site_ref_conflict`; `allow_backorder` in `shop/products/`; `payment_date` im Vorkasse-PATCH |
| `bridge_documents` – Dokumente mit Versionen | `documents[]` mit `document_id`, `version_id` (UUID), `sha256`, `source`, `state`, `customer_visible`, `send_history`; Versionsabruf; Kundenkonto nur freigegebene Fassung |
| `bridge_backchannel` – Belege der Website | `POST orders/{id}/shop-documents/` (sonst `403 disabled`) |
| `bridge_events` – Zahlungs- und Dokumentereignisse | `order.payment_changed`, `order.documents_changed` an den Website-Webhook |

Daneben **Zuständigkeit je Belegart** (OC, CI, Buchhaltungskopie, Zahlungserinnerung, Vorkassebestätigung, interne
Bestellmail): „Minerva“, „Website“ oder „wie bisher“. Sie wird bei jeder neuen Bestellung als Momentaufnahme
gespeichert; Schalter- und Zuständigkeitsänderungen werden im Audit-Protokoll mit vorher/nachher festgehalten.

## Status je Punkt

Legende: **vorhanden und getestet** · **neu umgesetzt** (mit automatischem Test) · **offen** (mit Begründung)

### Nachtrag vom 17.12.2026

| Nr. | Punkt | Status | Anmerkung |
|---|---|---|---|
| N1 | `customer_ref` im POST, `payment_date` im Vorkasse-PATCH, GET bestätigt | neu umgesetzt | GET liefert den übernommenen Buchungstag; bezahlt ohne Nachweis → `payment_date: null` + `review: ["no_payment_proof"]` |
| N2 | `shipments[].shipped_at` = tatsächliche Übergabe, auch bei zugestellten Paketen; Kopf = letzte Übergabe; Altaufträge nur Hinweis; `site_ref` auf beiden Ansichten gleich | neu umgesetzt | Kopf-`shipped_at` wird nur bei `shipment_complete=true` durch die letzte Übergabe ersetzt, sonst bleibt der bisherige Wert (Hinweis) |
| N3 | `GET shop/orders/{PO}/documents/versions/{version_id}/`, UUIDs, `sha256` je Version, Standardnamen, CI-Nummer, `state=issued` | neu umgesetzt | Antwort sind die unveränderten Bytes, Header `X-Content-SHA256` |
| N4 | Rückkanal `source=minerva` mit `document_id` / `version_id`, ohne `pdf_base64`; Altdateien nur bei eindeutiger Übereinstimmung, sonst 409; Shopkopie als `source=webshop` | neu umgesetzt | `pdf_base64` bei `source=minerva` → `422 pdf_not_allowed`; keine/mehrdeutige Version → `409 version_*` |
| N5 | `order.documents_changed` nach jeder Änderung von Versionen, Freigaben, Versandhistorie | neu umgesetzt | `data: {"id", "order_number"}`, gleiche Header und Signatur wie bisher |
| N6 | Kundenkonto nur die freigegebene Fassung, `customer_visible=true` explizit, Download liefert genau diese Fassung | neu umgesetzt | Mehrere ausgestellte Fassungen ohne Auswahl → keine im Kundenkonto |

### 1. Auftrag, Kundenreferenz und Beträge

| Nr. | Punkt | Status | Anmerkung |
|---|---|---|---|
| 1.1 | `customer_ref` optional; Kompatibilitätsmodus über `note` (nur ein Abschnitt `Bestell-Nr. Kunde: …` vor ` | Kunde: `); explizites Feld hat Vorrang; Abweichungen zur Prüfung; historische Nachpflege nur als Vorschlagsliste | neu umgesetzt | ≤ 60 Zeichen, äußere Leerzeichen entfernt, Steuerzeichen → 400, führende Nullen bleiben, leer → `null`. Vorschlagsliste: `manage.py shop_customer_refs [--mark]` schreibt nie ins Feld |
| 1.2 | Eindeutigkeit Shop + `site_ref` in der DB; 201 / 200 `created=false` / 409 mit stabilem Code; Sitzungstoken nicht im Vergleich; Auftrag + Lager atomar, Folgeaktionen einmal | Eindeutigkeit, 201/200, Atomarität: vorhanden und getestet · 409 `site_ref_conflict`: neu umgesetzt | Vergleich: Positionen (SKU, Menge), USt-Satz, Rechnungsadresse, Käufer, Lieferadresse, Zahlart, `customer_ref`. Nicht verglichen: Sitzung, Datum, Sprache, Notiz, `check_stock`. Folgeaktionen nach Commit |
| 1.3 | `orders/?page_size&page`, `orders/?order_number=`, `shop/orders/` stabil sortiert mit `results` + `next`; `orders/{id}/` liefert `site_ref`; QUOTE getrennt | `page`/`page_size`, `order_number`, Sortierung: vorhanden · `next` in `shop/orders/`, `?site_ref=`, `site_ref` + `kind` im Detail und in der Liste: neu umgesetzt | Sortierung `-order_date, -id` bzw. `-order_date, -pk` |
| 1.4 | Shopkarte `shop`, `kind`, `date`, `buyer`, `billing`, `shipping_address`, Konto-ID; `source` im Detail; Adressen und USt-ID je Auftrag; `account_linked` an geprüfte Sitzung | vorhanden und getestet · `account_linked` bei eingeschaltetem Schalter nur noch über die geprüfte Kundensitzung: neu umgesetzt | Ohne Schalter wie bisher |
| 1.5 | Bisherige Felder behalten; zusätzlich `totals`; `gross = net + shipping + vat`; Cent-Rundung; Preise zum Bestellzeitpunkt | `totals`: neu umgesetzt · übrige: vorhanden | Gleiche Datengrundlage wie die sechs Summenfelder der Shopkarte; Angebot → `totals: null` |
| 1.6 | Detail `product_sku, qty, unit_price, total_price`; Karte `sku, qty, unit_price, total`; stabile Positions-ID | Felder: vorhanden · Positions-ID in der Karte: neu umgesetzt | |

### 2. Vollzahlung, Bestand und Warenversand

| Punkt | Status | Anmerkung |
|---|---|---|
| Stripe: Status aus bestätigtem Ereignis/Abgleich, kein zweiter Versuch während laufender Zahlung | vorhanden und getestet | `payment_processing` jetzt im Detail: neu |
| Vollzahlung nur bei eindeutiger Zuordnung, Währung und Bruttobetrag; `payments[]` mit stabiler ID und `livemode` als Boolean | neu umgesetzt | `paid_at` nur bei genau einer bestätigten Stripe-Zahlung mit passendem Betrag/Währung, sonst `review: stripe_amount / double_payment` |
| Rückzahlung | neu umgesetzt | `review: refund` |
| Teilrückzahlung, Streitfall, Rückbelastung gesondert melden | **offen** | Minerva verarbeitet bisher nur die vollständige Rückzahlung (`charge.refunded`); Disputes werden nicht empfangen. Vorschlag: eigener Schritt mit Stripe-Ereignissen `charge.dispute.*` |
| Vorkasse: dieselbe Buchung nur einmal; fremde Zuordnung, Storno, Widerspruch → 409; GET zeigt den Stand | neu umgesetzt | Codes: `reference_used`, `order_cancelled`, `payment_conflict`, `double_payment`, `payment_processing`, `payment_date_conflict`, `bad_payment_date` |
| `transfers[]` mit stabiler ID, `state=paid_auto / paid_manual` | ID und Zustand: neu umgesetzt · `date`, `amount`, `currency`: vorhanden | Nicht eindeutige Zustände → `review`; interner Zustand zusätzlich als `minerva_state`. Keine Bankdaten |
| `paid_at` mit Zeitzone; nur Buchungstag → `payment_date`; keine Ableitung aus Import/PATCH/Rückkehr; Teilzahlungen zur Prüfung | neu umgesetzt | Buchungstag aus dem PATCH oder aus der erkannten Überweisung (nur bei genau einer Buchung) |
| Bestand bei Eingang einmal binden, kein Doppelabzug, Storno nur Gebundenes | vorhanden und getestet | |
| `stock_status` `reserved / backorder / released / shipped` | neu umgesetzt | ohne Lagerwirkung → `null` |
| `allow_backorder` in `shop/products/` | neu umgesetzt | Regel von Minerva: „auf Bestellung“ wird angenommen, außer der Artikel ist abgekündigt (dann nur Lagerbestand, `409 insufficient_stock`) |
| `check_stock`, Losgrößen, Auslaufartikel; `409 insufficient_stock`, `400 invalid_lines` | vorhanden und getestet | |
| Vollversand aus tatsächlicher Übergabe; pro Paket Positions-ID, Menge, Übergabezeit, Storno | neu umgesetzt | Übergabezeit `handed_over_at`: UPS/DHL automatisch aus dem ersten echten Scan (Etikett/„Daten übermittelt“ zählen nicht), sonst manuell auf der Sendungsseite. Pakete und Mengen: vorhandenes Teillieferungsmodell |
| `lines[].shipped_qty` kumuliert, Dezimalmengen, stornierte Pakete ausgenommen | neu umgesetzt | |
| `shipment_complete=true` nur bei exakter, zeitlich belegter Übergabe; Überlieferung/Widerspruch zur Prüfung | neu umgesetzt | `null` + `review: handover_time_missing / over_shipped / no_handover_proof` |
| Kopf-`shipped_at` = letzte Übergabe, je Paket `shipped_at`, `delivered_at` getrennt, Europe/Berlin | neu umgesetzt | Zeiten als ISO 8601 mit Offset Europe/Berlin |
| Altaufträge ohne Mengenbeleg nie pauschal vollständig | neu umgesetzt | |

### 3. Zolldaten je Artikel und Position

| Punkt | Status | Anmerkung |
|---|---|---|
| Bestätigte Werte bei Bestellung in die Position übernehmen, Quelle und Stand dokumentieren | neu umgesetzt | Momentaufnahme je Position mit `source` (Artikel-ID + SKU) und `product_updated_at` |
| `lines[].hs_code / origin / net_weight_g / unit_type` auf beiden Ansichten, keine Vorgabewerte | neu umgesetzt | Nur eigene Felder der Artikelkarte; HS-Code nur mit 6, 8 oder 10 Ziffern, Herkunft nur ISO-2; Fehlendes bleibt `null` |
| Bei Altbestellungen neue Stammdaten nur vorschlagen | neu umgesetzt | Altbestellungen ohne Momentaufnahme → `null`, nicht aus aktuellen Stammdaten befüllt |
| Klassifikationssystem separat | **offen** | Minerva führt bisher nur das Feld `hs_code`; ein Feld für das System (HS/KN/TARIC) wäre eine Erweiterung der Artikelkarte |
| Liste fehlender Angaben in Minerva | **offen** | „bei Bedarf“ – nicht Teil dieser Umsetzung |
| Lieferbedingung und Ausfuhrgrund als Auftragsfelder | **offen** | optional, zu vereinbaren |

### 4. Belege, Versandnachweise und Kundensicht

| Punkt | Status | Anmerkung |
|---|---|---|
| Vollständige `documents[]` mit `kind, title, name, number, size, date`; `doc_numbers` | vorhanden und getestet | |
| Lesefehler → Fehler statt leerer Liste | neu umgesetzt | `503` (Schalter `bridge_documents`) |
| `document_id`, `version_id`, `sha256`, `source`, `state`, `customer_visible`, `send_history` | neu umgesetzt | |
| Korrektur = neue Version; Entwurf/ausgestellt/ersetzt/storniert; keine Auswahl nach Dateidatum | neu umgesetzt | Auswahl „👁 Dem Käufer zeigen“ in der Minerva-Auftragskarte (protokolliert) |
| Abruf per Dateiname weiter; Versionsabruf; max. 60 Einträge, 12 MiB, keine stille Kürzung; Namenskollisionen | neu umgesetzt | `documents_total`, `documents_truncated`, `too_large`; Originalname in `original_name`, kollidierende Namen eindeutig (`v<ID>_…`) |
| Versandereignis je Version, Empfängerrolle, Zeitpunkt, Ergebnis; Maildienst-Annahme ≠ Zustellung; unbekannte Historie als unbekannt | neu umgesetzt | `send_history_state: "unknown"` ohne Nachweis |
| `order_confirm_sent_at` nur bei belegtem Versand | neu umgesetzt | Rückmeldung einer OC an `customer` mit `accepted`/`delivered` setzt den Wert, falls leer |
| `eu_invoice_number` unverändert | vorhanden | |
| Admin-Abruf und Kundendownload getrennt, nur freigegebene Fassung, Shopkopien nicht doppelt | neu umgesetzt | Gleiche Bytes (SHA-256) = dieselbe Version |
| Rückkanal: Prüfung von Shop, Recht, ID, PO, Typ, Nummer; `receipt` / `pdf`; strikt dekodieren; Original privat und unverändert (inkl. ZUGFeRD-XML im PDF) | neu umgesetzt | Private Kopie byte-gleich, nicht über `/media/` erreichbar |
| 201 / 200 mit gleicher `receipt_id` und `sha256`; 409 bei Abweichung; 422 bei ungültiger Datei/Hash; neue Versand-ID ergänzt nur die Historie | neu umgesetzt | |
| Quelle `webshop`; keine Mail, Rechnung, Lagerbewegung, Veröffentlichung; keine Schleife | neu umgesetzt | Der Beleg wird über seine `receipt_id` registriert, der regelmäßige Abruf der Website-Dokumente importiert ihn nicht erneut |

### 5. Zuständigkeit, Ereignisse und Rechte

| Punkt | Status | Anmerkung |
|---|---|---|
| Zuständigkeit pro Shop und Belegart, Momentaufnahme bei Anlage | neu umgesetzt | |
| Keine konkurrierende CI/OC aus Minerva | neu umgesetzt | Automatischer Rechnungsversand → `shop_duty`; Auftragsbestätigung (automatisch und Knopf) gesperrt; interne Bestellmail nur von der zuständigen Stelle (Telegram unverändert). Zahlungserinnerung, Buchhaltungskopie und Vorkassebestätigung versendet Minerva nicht automatisch – Zuständigkeit wird gespeichert und angezeigt |
| Bei vorhandener Minerva-CI entscheidet der Shopadministrator; frühere Sendungen sichtbar | neu umgesetzt | Versionen und Historie in `documents[]` |
| Zuständigkeit atomar vor Ausgabe prüfen; späterer Wechsel explizit und protokolliert | neu umgesetzt | Prüfung unmittelbar vor jedem automatischen Versand anhand der Momentaufnahme der Bestellung (wird in derselben Transaktion wie die Bestellung gespeichert); Wechsel nur in der Auftragskarte, Audit-Protokoll |
| Manuelle Shopfreigabe unabhängig, keine nachträglichen Mails | vorhanden (Shop-Seite) | Minerva sendet beim Einschalten nichts nach |
| Ereignisse erst nach erfolgreichem Speichern; `order.payment_changed`; geänderte Paketmengen | neu umgesetzt | ein Ereignis je Auftrag und Transaktion; `shipment.updated` auch bei Paketinhalt und Übergabezeit, mit `shipped_at`; `data.order` = Auftrags-ID, `data.id` = Paket-ID (vorhanden) |
| Signatur, Delivery-ID bei Wiederholung, neue Signatur, steigende Abstände | vorhanden und getestet | |
| Schlüssel an `sevskiy_de` gebunden, Filter in Listen/Details/Downloads/Versionen/Ereignissen; keine Geheimnisse/Adressen in Webhooks | vorhanden und getestet · Versionsabruf und neue Ereignisse: neu umgesetzt | Neue Ereignisse enthalten nur `id` und `order_number` |

### 6. Umstellung

| Punkt | Status | Anmerkung |
|---|---|---|
| Keine Kennung erfinden; fehlende `site_ref` bei Altaufträgen | umgesetzt | Altaufträge ohne `site_ref` liefern `null`; Minerva trägt nichts nach |
| Schalter je Shop, keine automatische Aktivierung, keine rückwirkende Freigabe | umgesetzt | |

## Abnahmetests (automatisiert in Minerva, `shop/tests_bridge.py`, 45 Tests, dazu 1 164 bestehende Tests der Module Shop, API, Verkauf, Versand und Dashboard grün)

| Nr. | Abdeckung |
|---|---|
| 01 | Wiederholung 200, Konflikt 409, eine Bestellung (`RepeatTests`); parallele POSTs: DB-Eindeutigkeit + Abfangen in derselben Route (vorhanden); echte Parallelität nur auf PostgreSQL prüfbar – bei der gemeinsamen Abnahme |
| 02 | `0045001234`, leer, Steuerzeichen, zu lang, Notiz-Kompatibilität, Konflikt (`CustomerRefTests`); OC/CI drucken „Your Reference“ nur bei gesetztem Wert |
| 03 | bestehende Tests zu Shopbindung, fremden Aufträgen und Konten |
| 04 | `gross = net + shipping + vat` (`OrderViewTests`); Lagerprüfung bestehend |
| 05 | Buchungstag, Wiederholung, fremde Buchung, Storno, Zukunftsdatum, bezahlt ohne Nachweis, Überweisung (`PaymentTests`) |
| 06 | Etikett 0/3, Teilpaket, vollständig nur mit Übergabezeit, UPS/DHL-Scans (`ShippingTests`, `CardShippedTests`) |
| 07 | Momentaufnahme ändert sich nicht, keine Vorgabewerte (`OrderViewTests`) |
| 08 | zwei CI-Fassungen ohne Auswahl, Freigabe; keine automatische Zweitrechnung (`DocumentTests`, `DutyTests`) |
| 09 | receipt / pdf, Wiederholung, falscher Hash, Konflikt, `source=minerva` (`BackchannelTests`) |
| 10 | Ereignisse nur mit Schalter, nur eigener Shop, einmal je Transaktion (`EventTests`); Signatur bestehend |
| 11 | Altaufträge: Zuständigkeit wie bisher, keine Mail, kein erfundener Vollversand (`DutyTests`, `PaymentTests`) |

## Prüfstand mit dem Code der Website (21.12.2026)

Isoliert auf einem Arbeitsplatzrechner: Minerva mit diesem Stand (leere SQLite-Datenbank, fiktive Artikel, HTTPS mit
eigenem Zertifikat) und eine **unveränderte Kopie des Website-Codes** von sevskiy.de (Stand 19.12., nur gelesen) in
PHP 8.3, eigene Testkonfiguration, alle Schalter auf beiden Seiten an. E-Mails gehen in eine lokale Falle, keine
Verbindung zur produktiven Minerva oder zum Hosting. Die Belegerzeugung der Website (Word-Vorlagen, Renderer, Worker
in `private/`) lief nicht mit; deren Stellen wurden über die öffentlichen Funktionen der Website angesprochen
(`order.php` per HTTP, `shop_doc_sync_order`, `shop_m_sync`, `shop_bridge_export`, `shop_bridge_tick`,
`webhook.php` mit echter Signatur).

**Ergebnis: 40 von 40 Prüfungen bestanden** (01 Wiederholung/Konflikt, 02 Kundenreferenz, 03 auf Bestellung /
abgekündigt, 04 Summen und Abgleich ohne Abweichung, 05 Vorkasse über den Bankabgleich der Website mit Buchungstag,
06 Etikett → Teilpaket → Vollversand mit Übergabezeit, 07 Zolldaten-Momentaufnahme, 08 zwei CI-Fassungen mit
Versionsabruf und Prüfsumme, 09 Versandnachweis einer Minerva-Fassung und einer eigenen OC, 10 Ereignisse,
11 keine E-Mail aus Minerva).

Dabei in Minerva korrigiert (vor der Abnahme, mit Tests):

1. **Kundenreferenz aus `note`:** Die Website schreibt ` | Kunde: ` nur, wenn der Käufer eine Nachricht hinterlässt.
   Ohne diesen Teil gilt jetzt die ganze Notiz als Kopf; nur ein auf 500 Zeichen abgeschnittener Abschnitt
   `Bestell-Nr. Kunde:` geht zur Prüfung. Vorher landete jede Bestellung ohne Käufernachricht in `review`.
2. **`shipment.updated` für den Website-Schlüssel:** Ohne `shipments:read` kam das Ereignis bisher nicht an. Mit
   `bridge_events` genügt jetzt `orders:read` (nur eigene Bestellungen).

Hinweis aus dem Prüfstand: Die Freigabeprüfung der Website für die Rechnung meldete nach Vollversand und Zahlung
korrekt „Bestellbestätigung noch nicht versandt.“ — die OC lief im Prüfstand nicht über den Versand der Website.

## Anonymisierte Anfragen und Antworten (isolierte Testdatenbank)

**01 · POST `orders/`** mit `"order_number": "WS-V2-0123456789ABCDEF01234567"`, `"customer_ref": "0004711-A"`,
`"shipping_cost": "6.90"`, eine Position `TEST-01 × 3 à 10.00` → `201`:
```json
{"id": 1, "order_number": "PO-31728-001", "source": "sevskiy_de", "created": true,
 "site_ref": "WS-V2-0123456789ABCDEF01234567", "customer_ref": "0004711-A", "kind": "order",
 "totals": {"net": "30.00", "shipping": "6.90", "vat_rate": "19.00", "vat": "7.01", "gross": "43.91", "currency": "EUR"},
 "paid_at": null, "payment_date": null, "payment_processing": false, "stock_status": "reserved",
 "shipment_complete": false, "review": [],
 "lines": [{"id": 1, "product_sku": "TEST-01", "qty": 3.0, "unit_price": 10.0, "total_price": 30.0, "shipped_qty": 0.0,
            "hs_code": "85177100", "origin": "DE", "net_weight_g": 51.0, "unit_type": "piece"}]}
```
Identische Wiederholung → `200`, gleiche `id` und `order_number`, `"created": false`. Gleiche `site_ref` mit Menge 4 →
`409`:
```json
{"detail": "…", "code": "site_ref_conflict", "id": 1, "order_number": "PO-31728-001"}
```

**05 · PATCH `orders/1/`** `{"payment_status": "paid", "payment_reference": "FINTS-test-0001", "payment_date": "2026-12-18"}`
→ `200` mit `"payment_date": "2026-12-18"`, `"paid_at": null`; dieselbe Buchung erneut → `200` ohne Änderung;
`FINTS-test-0002` → `409 {"code": "payment_conflict", "payment_reference": "FINTS-test-0001"}`.

**06 · GET `orders/1/`** nach zwei übergebenen Paketen (2 + 1 Stück):
```json
{"status": "shipped", "shipment_complete": true, "shipped_at": "2026-12-12T11:00:00+01:00",
 "lines": [{"id": 1, "qty": 3.0, "shipped_qty": 3.0}],
 "shipments": [{"id": 2, "order": 1, "status": "in_transit", "tracking_number": "TEST-2",
                "shipped_at": "2026-12-12T11:00:00+01:00", "items": [{"line_id": 1, "qty": 1.0}]},
               {"id": 1, "order": 1, "status": "in_transit", "tracking_number": "TEST-1",
                "shipped_at": "2026-12-11T13:00:00+01:00", "items": [{"line_id": 1, "qty": 2.0}]}]}
```
Nur Etikett → `shipped_qty: 0.0`, `shipment_complete: false`; erstes Paket → `2.0`, `false`.

**08 · GET `shop/orders/PO-31728-001/`** mit zwei CI-Fassungen ohne Auswahl:
```json
{"documents": [
  {"kind": "CI", "number": "CI-31728-001", "name": "Rechnung_CI-31728-001.pdf", "original_name": "Rechnung_CI-31728-001.pdf",
   "document_id": "034c6504-…", "version_id": "9ba4d930-…", "source": "minerva", "sha256": "97afc256…",
   "state": "issued", "customer_visible": false, "send_history": [], "send_history_state": "unknown"},
  {"kind": "CI", "number": "CI-31728-001", "name": "Invoice_CI-31728-001.pdf",
   "document_id": "034c6504-…", "version_id": "2e45292e-…", "source": "minerva", "sha256": "fe6c3837…",
   "state": "issued", "customer_visible": false}],
 "documents_total": 2, "documents_truncated": false}
```

**09 · POST `orders/1/shop-documents/`** (Beispiel D, Modus `receipt`) → `201`
`{"receipt_id": "0123456789abcdef0123456789abcdef", "sha256": "ea356968…", "created": true, "source": "webshop", "state": "accepted", "document_id": null, "version_id": null}`;
identische Wiederholung → `200`, gleiche `receipt_id` und `sha256`, `"created": false`; Modus `pdf` mit neuer
`receipt_id` → `201` mit `document_id` / `version_id` der Shopfassung (`source: "webshop"`, im Kundenkonto sichtbar,
Historie enthält beide Belege); falscher Hash → `422 sha256_mismatch`; gleiche `receipt_id` mit anderem Dateinamen →
`409 receipt_conflict`.

## Benötigte Rechte (Schlüssel der Website, an `sevskiy_de` gebunden)

`orders:write` (POST, PATCH, Rückkanal), `orders:read` (Detail, Liste), `shop:read` (Shopkarte, Dokumente,
Versionsabruf), `products:read` (`allow_backorder`). Webhook wie bisher über die Kopplung der Website; die neuen
Ereignisse erhält nur der Webhook dieses Shops und nur mit eingeschaltetem `bridge_events`. Mit `bridge_events`
erhält er auch `shipment.updated` der eigenen Bestellungen ohne `shipments:read` (es genügt `orders:read`) —
kein globaler Zugang zu Sendungen.

## Migration

Nur hinzufügende Migrationen: `sales 0058` (Feld `customer_ref`, Zolldaten je Position), `shipping 0065`
(Übergabezeit je Sendung), `shop 0047` (Schalter, Zuständigkeit, Prüfhinweise, Dokumentversionen, Versandbelege).
Keine Datenmigration, keine Änderung bestehender Daten, alle Schalter aus.

## Rücknahme je Shop

1. In Minerva den betreffenden Schalter ausschalten – ab der nächsten Anfrage antwortet Minerva für diesen Shop wie
   bisher; andere Shops sind nicht betroffen.
2. Zuständigkeit auf „wie bisher“ setzen (gilt für neue Bestellungen); bereits angelegte Bestellungen behalten ihre
   Momentaufnahme und können einzeln in der Auftragskarte umgestellt werden (protokolliert).
3. Gespeicherte Werte (`customer_ref`, Übergabezeiten, Versionen, Belege) bleiben erhalten und werden nicht
   gelöscht.
4. Bei Fehlern: Schalter aus, manuelle Freigabe im Shop bleibt; die protokollierten Vorgänge (Audit-Protokoll,
   Versandbelege, Webhook-Journal) prüfen, ohne Mails, Zahlungen oder Lagerbewegungen zu wiederholen – Minerva
   wiederholt beim Wiedereinschalten nichts.

## Nächste Schritte

1. Einspielen auf den Minerva-Server und Migrationen (durch den Betreiber).
2. Gemeinsame Abnahme im isolierten Testsystem mit eingeschalteten Schaltern (Fälle 01–11), insbesondere parallele
   POSTs auf PostgreSQL.
3. Danach Freigabe pro Shop; offene Punkte (Teilrückzahlung/Streitfall, Klassifikationssystem, Liste fehlender
   Zolldaten, Lieferbedingung/Ausfuhrgrund) gesondert vereinbaren.
