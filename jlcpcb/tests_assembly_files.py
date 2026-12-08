"""Файли монтажу JLCPCB: BOM і координати (jlcpcb/services/assembly_files.py), без мережі.

    python manage.py test jlcpcb.tests_assembly_files --settings=tabele.settings_test
"""
from decimal import Decimal

from django.test import SimpleTestCase

from jlcpcb.services import assembly_files as af

JLC_BOM = (
    "Comment,Designator,Footprint,LCSC Part #\n"
    "10k,\"R1,R2,R3\",0603,C25804\n"
    "100nF,C1 C2,0402,C1525\n"
    "STM32F103C8T6,U1,LQFP-48,C8734\n"
    "DNP,R9,0603,\n"
)

ALTIUM_BOM = (
    "Comment\tDescription\tDesignator\tFootprint\tManufacturer Part Number\tQuantity\n"
    "10k\tRes Thick Film 0603 10k 1%\tR1, R2\t0603\tRC0603FR-0710KL\t2\n"
    "USB-C\tUSB C receptacle\tJ1\tUSB-C-SMD\tTYPE-C-31-M-12\t1\n"
)

JLC_CPL = (
    "Designator,Mid X,Mid Y,Layer,Rotation\n"
    "R1,10.5mm,20mm,Top,90\n"
    "R2,11.5mm,20mm,Top,90\n"
    "R3,12.5mm,20mm,Bottom,270\n"
    "C1,5mm,5mm,T,0\n"
    "C2,6mm,5mm,T,-90\n"
    "U1,30mm,30mm,Top,0\n"
    "R9,1mm,1mm,Top,0\n"
    "FID1,2mm,2mm,Top,0\n"
)

ALTIUM_CPL = (
    "Altium Designer Pick and Place Locations\n"
    "C:\\proj\\board.PcbDoc\n"
    "\n"
    "========================================================================================\n"
    "Units used in the file = Metric (mm)\n"
    "\n"
    "\"Designator\",\"Comment\",\"Layer\",\"Footprint\",\"Center-X(mm)\",\"Center-Y(mm)\",\"Rotation\",\"Description\"\n"
    "\"R1\",\"10k\",\"TopLayer\",\"0603\",\"10.500\",\"20.000\",\"90\",\"Res\"\n"
    "\"J1\",\"USB-C\",\"BottomLayer\",\"USB\",\"40.000\",\"2.000\",\"180\",\"USB\"\n"
)

KICAD_POS = (
    "### Footprint positions - created on 2026-12-08 ###\n"
    "## Unit = mm, Angle = deg.\n"
    "## Side : all\n"
    "# Ref     Val                 Package                    PosX       PosY       Rot  Side\n"
    "C1        100nF               C_0402_1005Metric        12.0000   -5.5000    90.0000  top\n"
    "U1        STM32F103C8T6       LQFP-48_7x7mm_P0.5mm     30.0000  -30.0000   180.0000  bottom\n"
    "## End\n"
)


class BomTests(SimpleTestCase):
    def test_jlc_bom_columns_and_lines(self):
        headers, rows, m = af.read_bom(JLC_BOM.encode(), "bom.csv")
        self.assertEqual([m[i] for i in range(4)], ["value", "refs", "footprint", "lcsc"])
        lines = af.bom_lines(headers, rows, m)
        self.assertEqual(len(lines), 4)
        r = lines[0]
        self.assertEqual((r["value"], r["lcsc"], r["footprint"], r["qty_per"]), ("10k", "C25804", "0603", 3))
        self.assertTrue(lines[3]["skip"])                       # «DNP»
        self.assertEqual(lines[1]["qty_per"], 2)                # «C1 C2»

    def test_altium_bom_mpn_not_lcsc(self):
        headers, rows, m = af.read_bom(ALTIUM_BOM.encode(), "bom.txt")
        fields = {f for f in m.values() if f}
        self.assertTrue({"value", "description", "refs", "footprint", "mpn", "qty"} <= fields)
        lines = af.bom_lines(headers, rows, m)
        self.assertEqual(lines[0]["mpn"], "RC0603FR-0710KL")
        self.assertEqual(lines[0]["lcsc"], "")
        self.assertEqual(lines[0]["qty_per"], 2)

    def test_same_part_merged(self):
        text = "Comment,Designator,Footprint,LCSC\n10k,R1,0603,C25804\n10k,R2,0603,C25804\n"
        h, rows, m = af.read_bom(text, "")
        lines = af.bom_lines(h, rows, m)
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["refs"], lines[0]["qty_per"]), ("R1, R2", 2))

    def test_split_refs(self):
        self.assertEqual(af.split_refs("R1, R3-R5 C2"), ["R1", "R3", "R4", "R5", "C2"])
        self.assertEqual(af.split_refs("LED1-3"), ["LED1", "LED2", "LED3"])


class CplTests(SimpleTestCase):
    def test_jlc_cpl(self):
        p = af.read_cpl(JLC_CPL.encode(), "cpl.csv")
        self.assertEqual(len(p), 8)
        self.assertEqual((p[0]["ref"], p[0]["x"], p[0]["side"], p[0]["rot"]), ("R1", Decimal("10.500"), "top",
                                                                               Decimal("90")))
        self.assertEqual(p[2]["side"], "bottom")
        self.assertEqual(p[4]["rot"], Decimal("270"))           # −90 → 270

    def test_altium_preamble(self):
        p = af.read_cpl(ALTIUM_CPL.encode(), "pnp.txt")
        self.assertEqual([x["ref"] for x in p], ["R1", "J1"])
        self.assertEqual((p[1]["side"], p[1]["x"]), ("bottom", Decimal("40.000")))

    def test_kicad_pos(self):
        p = af.read_cpl(KICAD_POS.encode(), "board-all.pos")
        self.assertEqual([(x["ref"], x["side"]) for x in p], [("C1", "top"), ("U1", "bottom")])
        self.assertEqual(p[0]["y"], Decimal("-5.500"))

    def test_mil_units(self):
        p = af.read_cpl("Designator,Mid X,Mid Y,Layer,Rotation\nR1,1000mil,500mil,Top,0\n", "")
        self.assertEqual((p[0]["x"], p[0]["y"]), (Decimal("25.400"), Decimal("12.700")))

    def test_no_columns(self):
        with self.assertRaises(af.AssemblyFileError):
            af.read_cpl("a,b,c\n1,2,3\n", "x.csv")


class CheckTests(SimpleTestCase):
    def test_check(self):
        h, rows, m = af.read_bom(JLC_BOM, "")
        lines = af.bom_lines(h, rows, m)
        res = af.check(lines, af.read_cpl(JLC_CPL, ""))
        self.assertEqual(res["sides"], "both")
        self.assertEqual((res["top"], res["bottom"]), (5, 1))
        self.assertFalse(res["problems"])
        text = " ".join(res["warnings"])
        self.assertIn("FID1", text)                             # координати без BOM
        self.assertIn("R9", text)                               # DNP з координатами

    def test_missing_placement_is_problem(self):
        lines = [{"refs": "R1, R2", "qty_per": 2, "skip": False, "value": "10k"}]
        res = af.check(lines, [{"ref": "R1", "x": 1, "y": 1, "side": "top", "rot": 0}])
        self.assertIn("R2", res["problems"][0])

    def test_files_for_jlc(self):
        h, rows, m = af.read_bom(JLC_BOM, "")
        lines = af.bom_lines(h, rows, m)
        csv_bom = af.bom_file(lines, {2: "C8735"}).decode()
        self.assertIn("STM32F103C8T6,U1,LQFP-48,C8735", csv_bom)   # вибрана заміна
        self.assertNotIn("R9", csv_bom)                           # DNP — не в BOM для JLC
        csv_cpl = af.cpl_file(af.read_cpl(JLC_CPL, "")).decode()
        self.assertIn("R3,12.5mm,20mm,Bottom,270", csv_cpl)
