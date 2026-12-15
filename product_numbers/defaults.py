"""Стандартні довідники номерів (як у таблиці Online_Product_Catalogue) — заповнюються, лише коли довідник порожній
(`ensure`, після migrate). Розробників і клієнтів тут немає: вони приходять з імпорту таблиці або додаються в Minerva.

Слова для підбору (`keywords`) — як ще кажуть про тип / частоту українською, англійською, німецькою; людина може
дописати свої в довіднику.
"""
import re
from decimal import Decimal

TYPES = [
    ("AA", "Antenna array", "antenna array, array, patch array, масив антен, антенна решітка, решітка, antennenarray, aoa array"),
    ("AL", "Antenna with LNA", "antenna with lna, active antenna, активна антена, антена з lna, антена з підсилювачем, aktive antenne"),
    ("AN", "Antenna (passive)", "antenna, антена, антенна, ant, antenne, pifa, dipole, диполь, monopole, монополь, patch, патч, loop, helix, спіральна"),
    ("AF", "Amplifier", "amplifier, підсилювач, verstärker"),
    ("AT", "Attenuator", "attenuator, атенюатор, аттенюатор, dämpfungsglied"),
    ("BT", "BIAS TEE", "bias tee, bias-tee, біас ті"),
    ("CA", "Cable Assembly", "cable, cable assembly, кабель, кабельна збірка, pigtail, пігтейл, kabel"),
    ("CN", "Connector", "connector, роз'єм, розʼєм, конектор, stecker, steckverbinder"),
    ("DU", "Duplexer", "duplexer, дуплексер"),
    ("DX", "Diplexer", "diplexer, диплексер"),
    ("FL", "Feed line", "feed line, лінія живлення, фідер"),
    ("FT", "Filter", "filter, фільтр, фильтр, saw, baw, bandpass, lowpass, highpass, смуговий"),
    ("FN", "Feed network", "feed network, мережа живлення, схема живлення решітки"),
    ("GN", "Generator", "generator, генератор, oscillator, vco, осцилятор"),
    ("AD", "Adapter", "adapter, адаптер, перехідник, adapterplatine"),
    ("LA", "LNA", "lna, low noise amplifier, малошумний підсилювач, малошумний"),
    ("MU", "Multiplexer", "multiplexer, мультиплексор, мультиплексер"),
    ("MX", "Mixer", "mixer, змішувач, мікшер, mischer"),
    ("PA", "Power Amplifier", "power amplifier, підсилювач потужності, pa, leistungsverstärker"),
    ("PD", "Power divider", "power divider, splitter, combiner, дільник потужності, дільник, сплітер, leistungsteiler"),
    ("PS", "Phase shifter", "phase shifter, фазообертач, фазовращатель"),
    ("SW", "Switch", "switch, перемикач, комутатор, schalter"),
    ("TB", "Test / eval. board", "test board, eval board, evaluation board, evb, тестова плата, тестова, тест, оціночна плата, демо плата, demo board, testplatine, evaluierungsboard, devkit"),
    ("TM", "Transceiver Module", "transceiver module, transceiver, трансивер, модуль, anchor, анкер, tag, мітка, beacon, маячок, funkmodul"),
    ("RE", "Receiver", "receiver, приймач, empfänger"),
    ("TR", "Transmitter", "transmitter, передавач, sender"),
    ("AP", "Adhesive pad", "adhesive pad, клейка подушка, скотч, klebepad"),
    ("PH", "Plastic holder", "plastic holder, пластиковий тримач, тримач, halter"),
    ("MH", "Metal holder", "metal holder, металевий тримач, кронштейн"),
    ("PC", "Plastic case (housing)", "plastic case, housing, enclosure, корпус, gehäuse"),
    ("PN", "Plastic nut", "plastic nut, гайка, mutter"),
    ("PB", "Plastic bolt", "plastic bolt, болт, гвинт, schraube"),
    ("PW", "Plastic washer", "plastic washer, шайба, unterlegscheibe"),
    ("PP", "Plastic part (others)", "plastic part, пластикова деталь, kunststoffteil"),
]

APPLICATIONS = [
    ("01", "AM (0.52 - 1.71 MHz)", "am, am radio, am-радіо, середні хвилі, mittelwelle"),
    ("02", "FM (JP: 76-90 MHz, RDW: 87.5-108 MHz)", "fm, fm radio, fm-радіо, укв, ukw"),
    ("03", "DAB  (150 - 240 MHz)", "dab, dab+, цифрове радіо, digitalradio"),
    ("04", "AM/FM/DAB combinations", "am/fm, am/fm/dab, fm/dab, автомобільне радіо, car radio, autoradio, комбінована радіо"),
    ("05", "ISM / TETRA / LoRa (433 MHz)", "433, tetra, 400-470, 450 mhz, lora 433"),
    ("06", "CDMA (450 MHz)", "cdma, cdma450"),
    ("07", "Other applications (below 1 MHz)", "lf, низька частота, 125 khz, 125 кгц, нч"),
    ("08", "ISM, IoT, SIGFOX, LoRa (868 MHz)", "868, sigfox, lora, lorawan, iot 868, srd, uhf rfid"),
    ("09", "ISM, IoT, SIGFOX, LoRa (915 MHz)", "915, lora 915, us ism"),
    ("10", "ISM, IoT, SIGFOX, LoRa (868/915 MHz)", "868/915, 863-928, 863-924, eu/us lora, дводіапазонна lora"),
    ("11", "Multiband LTE, UMTS, GSM (698-2690 MHz)", "lte, umts, gsm, 4g, 3g, 2g, cellular, мобільний зв'язок, nb-iot, cat-m, мобільна"),
    ("12", "5G", "5g, nr, 5g nr, sub-6"),
    ("13", "RFID, NFC (13.56 MHz)", "nfc, rfid 13.56, 13.56, hf rfid, rfid"),
    ("14", "Other applications (1-100 MHz)", "hf, кв, короткі хвилі, 1-100 mhz"),
    ("15", "GNSS (GPS, GLONASS, GALILEO, ...)", "gnss, gps, glonass, galileo, beidou, l1, l5, навігація, супутникова навігація"),
    ("16", "IRIDIUM (1.616 - 1.626 GHz)", "iridium, іридіум, супутниковий зв'язок"),
    ("22", "UWB or broadband solutions", "uwb, broadband, wideband, широкосмуговий, широкосмугова, надширокосмуговий, breitband, ultra-wideband"),
    ("23", "SDARS (2.32-2.345 GHz)", "sdars, siriusxm, sirius, xm radio"),
    ("24", "ISM. WLAN, Bluetooth (2.45 GHz)", "bluetooth, ble, блютуз, блютус, wlan, wifi, wi-fi, вайфай, 2.4 ghz, 2.45, zigbee, thread, aoa, angle of arrival"),
    ("25", "WLAN Dual-Band (2.45 GHz & 5.25 GHz)", "dual-band wifi, dual band wlan, дводіапазонний wifi, 5 ghz wifi, 2.4/5"),
    ("26", "Wireless power transmission (100-200 kHz)", "wireless power, qi, бездротова зарядка, бездротове живлення, wpt, induktiv"),
    ("27", "Multiband (Mixed Standards)", "multiband, мультидіапазонна, комбінована, combo, mixed standards, lte/gnss/wifi"),
    ("28", "5.9 GHz ITS/V2X", "v2x, its, c-v2x, dsrc, 5.9 ghz, car2x"),
]

_UNIT = {"ghz": Decimal(1000), "ггц": Decimal(1000), "mhz": Decimal(1), "мгц": Decimal(1),
         "khz": Decimal("0.001"), "кгц": Decimal("0.001")}
_NUM_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:-|–|/|to|до)?\s*(\d+(?:[.,]\d+)?)?\s*(ghz|mhz|khz|ггц|мгц|кгц)", re.I)
_RANGE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:-|–)\s*(\d+(?:[.,]\d+)?)")
SINGLE_TOLERANCE = Decimal("0.02")      # одна частота в назві (433 MHz) — ±2 %


def band_from_name(name) -> tuple:
    """Частоти в назві → (від, до) у МГц: «AM (0.52 - 1.71 MHz)» → (0.52, 1.71), «(433 MHz)» → (424, 442);
    «below 1 MHz» → (0, 1). Немає — (None, None)."""
    text = str(name or "")
    low = text.lower()
    values = []
    for m in _NUM_RE.finditer(low):
        k = _UNIT[m.group(3).lower()]
        values.append(Decimal(m.group(1).replace(",", ".")) * k)
        if m.group(2):
            values.append(Decimal(m.group(2).replace(",", ".")) * k)
    if not values:
        return None, None
    # «JP: 76-90 MHz, RDW: 87.5-108 MHz» — діапазони без одиниці перед «MHz» теж
    unit = _UNIT[_NUM_RE.findall(low)[-1][2].lower()]
    for m in _RANGE_RE.finditer(low):
        values += [Decimal(m.group(1).replace(",", ".")) * unit, Decimal(m.group(2).replace(",", ".")) * unit]
    lo, hi = min(values), max(values)
    if "below" in low or "нижче" in low:
        return Decimal(0), hi
    if lo == hi:
        return (lo * (1 - SINGLE_TOLERANCE)).quantize(Decimal("0.0001")), (hi * (1 + SINGLE_TOLERANCE)).quantize(
            Decimal("0.0001"))
    return lo, hi


def ensure() -> int:
    """Заповнити порожні довідники типів і частот; → скільки записів додано."""
    from .models import Application, ProductType
    added = 0
    if not ProductType.objects.exists():
        for i, (code, name, words) in enumerate(TYPES):
            ProductType.objects.create(code=code, name=name, keywords=words, order=i)
            added += 1
    if not Application.objects.exists():
        for i, (code, name, words) in enumerate(APPLICATIONS):
            lo, hi = band_from_name(name)
            Application.objects.create(code=code, name=name, keywords=words, order=i, band_from_mhz=lo,
                                       band_to_mhz=hi)
            added += 1
    return added
