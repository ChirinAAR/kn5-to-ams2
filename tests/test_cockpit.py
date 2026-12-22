"""Cockpit properties (.bin) parser/retarget tests (reads HRDFPERSISTENT.bff read-only).

    python -m unittest tests.test_cockpit -v        (from the repository root)
"""
import math
import os
import struct
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from ams2kit import cockpit, crd, pak_tool, paks  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import GAME  # noqa: E402

PAK = str(GAME / "Pakfiles" / "HRDFPERSISTENT.bff")


def _make_synthetic_cockpit_bin(car_key: str = "testcar", eye=(0.35, 0.72, -0.10), sec=(0.35, 0.75, -0.05),
                                seat=(0.0, 0.0, 0.0, 0.0, 0.0, 0), display="display_test") -> bytes:
    """Build a minimal valid CockpitBin binary payload with pointer relocations at 0x00..0x18."""
    data = bytearray(0x130)
    # Append strings
    s0_off = len(data)
    data += b"GEARSHIFT_CPIT\x00"
    s1_off = len(data)
    data += b"Container\x00"
    s2_off = len(data)
    data += f"{car_key}_Cockpit.vhf\x00".encode("latin-1")
    s3_off = len(data)
    data += f"{display}\x00".encode("latin-1")
    struct.pack_into("<Q", data, cockpit.F_GEARSHIFT_NODE, s0_off)
    struct.pack_into("<Q", data, cockpit.F_CONTAINER, s1_off)
    struct.pack_into("<Q", data, cockpit.F_COCKPIT_VHF, s2_off)
    struct.pack_into("<Q", data, cockpit.F_DISPLAY, s3_off)
    struct.pack_into("<3f", data, cockpit.F_EYE_POS, *eye)
    struct.pack_into("<3f", data, cockpit.F_SEC_CAM, *sec)
    struct.pack_into("<5f", data, cockpit.F_SEAT_VERT_LIMIT, seat[0], seat[1], seat[2], seat[3], seat[4])
    struct.pack_into("<I", data, cockpit.F_SEAT_ADJUST_FLAG, seat[5])

    relocs = struct.pack("<4Q", 0x00, 0x08, 0x10, 0x18)
    head = bytearray(0x18)
    head[0:3] = cockpit.MAGIC
    head[3] = 2  # 1 section + 1
    uid = pak_tool.path_uid(f"vehicles\\{car_key.lower()}\\{car_key.lower()}_cockpit.bin")
    struct.pack_into("<Q", head, 8, uid)
    struct.pack_into("<I", head, 0x10, len(data))
    head[0x15] = -len(data) % 16
    sec_tbl = struct.pack("<II", len(relocs), ((-len(relocs) % 16) << 8) | cockpit.KIND_RELOC)
    out = bytearray(head + sec_tbl)
    out = out.ljust((len(out) + 15) & ~15, b"\0")
    out += data
    out = out.ljust((len(out) + 15) & ~15, b"\0")
    out += relocs
    return bytes(out.ljust((len(out) + 15) & ~15, b"\0"))


class CockpitSeatAndLinkTest(unittest.TestCase):
    def test_synthetic_roundtrip_and_seat_repair(self):
        raw = _make_synthetic_cockpit_bin(seat=(0.0, 0.2, -0.2, float("nan"), 0.0, 0))
        cb = cockpit.parse(raw)
        self.assertEqual(cb.to_bytes(), raw)

        repaired = cb.ensure_valid_seat_limits()
        self.assertGreaterEqual(repaired["vert_limit"], 0.10)
        self.assertLessEqual(repaired["long_min"], -0.15)
        self.assertGreaterEqual(repaired["long_max"], 0.15)
        self.assertGreater(repaired["long_max"], repaired["long_min"])
        self.assertTrue(math.isfinite(repaired["neutral"]))
        self.assertGreater(repaired["max_range"], 0.0)
        self.assertEqual(repaired["adjustable"], 1)

    def test_eye_position_syncs_sec_cam(self):
        raw = _make_synthetic_cockpit_bin(eye=(0.35, 0.70, -0.10), sec=(0.35, 0.74, -0.05))
        cb = cockpit.parse(raw)
        cb.set_eye_position((0.40, 0.75, -0.20))
        self.assertAlmostEqual(cb.get_eye_position()[0], 0.40, places=5)
        sec = cb.get_sec_cam()
        self.assertAlmostEqual(sec[0], 0.40, places=5)
        self.assertAlmostEqual(sec[1], 0.79, places=5)
        self.assertAlmostEqual(sec[2], -0.15, places=5)

    def test_crd_cockpit_link_validation(self):
        raw = _make_synthetic_cockpit_bin("alpha_gt", seat=(0.15, -0.15, 0.15, 0.0, 0.25, 1))
        good_crd = """<?xml version="1.0"?>
<Reflection>
    <class name="VehicleDetails" base="BPersistent">
        <prop name="Name" type="String" />
        <prop name="XLASTID" type="U32" />
        <prop name="Cockpit properties" type="String" />
    </class>
    <data class="VehicleDetails" id="0x1">
        <prop name="Name" data="Alpha_GT" />
        <prop name="XLASTID" data="558" />
        <prop name="Cockpit properties" data="alpha_gt_cockpit.bin" />
    </data>
</Reflection>"""
        self.assertEqual(crd.validate_crd_cockpit_link(good_crd, raw, "alpha_gt"), [])

        bad_raw = _make_synthetic_cockpit_bin("other_car", seat=(0.0, 0.1, -0.1, 0.0, 0.0, 0))
        issues = crd.validate_crd_cockpit_link(good_crd, bad_raw, "alpha_gt")
        self.assertTrue(any("uid_mismatch" in i for i in issues), issues)
        self.assertTrue(any("seat_long_inverted" in i for i in issues), issues)
        self.assertTrue(any("seat_adjust_flag_disabled" in i for i in issues), issues)

    def test_retarget_cdv_bin_updates_bab_and_uid(self):
        # Synthetic HRDF .cdv binary with reloc 0xb0 (.bas) and reloc 0xb8 (.bab)
        data = bytearray(0xC8)
        s0_off = len(data)
        data += b"animation/driver/driver.bas\x00"
        s1_off = len(data)
        data += b"animation/driver/donor_car/donor_car.bab\x00"
        struct.pack_into("<Q", data, 0xB0, s0_off)
        struct.pack_into("<Q", data, 0xB8, s1_off)
        relocs = struct.pack("<2Q", 0xB0, 0xB8)
        head = bytearray(0x18)
        head[0:3] = cockpit.MAGIC
        head[3] = 2
        struct.pack_into("<Q", head, 8, pak_tool.path_uid(r"vehicles\donor_car\donor_car.cdv"))
        struct.pack_into("<I", head, 0x10, len(data))
        head[0x15] = -len(data) % 16
        sec_tbl = struct.pack("<II", len(relocs), ((-len(relocs) % 16) << 8) | cockpit.KIND_RELOC)
        raw = bytearray(head + sec_tbl)
        raw = raw.ljust((len(raw) + 15) & ~15, b"\0") + data
        raw = raw.ljust((len(raw) + 15) & ~15, b"\0") + relocs
        raw = bytes(raw.ljust((len(raw) + 15) & ~15, b"\0"))

        out = cockpit.retarget_cdv_bin(raw, "sf70h_mod", "animation/driver/sf70h_mod/sf70h_mod.bab")
        cb = cockpit.parse(out)
        self.assertEqual(cb.get_string(0xB0), "animation/driver/driver.bas")
        self.assertEqual(cb.get_string(0xB8), "animation/driver/sf70h_mod/sf70h_mod.bab")
        self.assertEqual(cb.uid, pak_tool.path_uid(r"vehicles\sf70h_mod\sf70h_mod.cdv"))
        self.assertEqual(cb.to_bytes(), out)

    def test_retarget_motec_display_bin_and_cockpit_display_preservation(self):
        from ams2kit import omvt
        from ams2kit.kn5 import kn5_hud

        src_motec = kn5_hud.build_motec_display_bin("porsche_992_gt3r")
        ret_motec = cockpit.retarget_motec_display_bin(src_motec, "corolla_stock_clone")
        cb_m = cockpit.parse(ret_motec)
        self.assertEqual(cb_m.uid, pak_tool.path_uid(r"vehicles\corolla_stock_clone\motecdisplay.bin"))
        self.assertEqual(cb_m.to_bytes(), ret_motec)
        self.assertEqual([n for _, n in cb_m.enum_fixups], ["ON", "OFF", "PAGE1", "PITLIMITER"])
        self.assertEqual(cb_m.get_string(0x00), "_LCD")
        self.assertEqual(cb_m.get_string(0x08), "_LCD_LIGHT")
        self.assertGreater(len(cb_m.section(cockpit.KIND_TYPES)), 0)
        kind_m, txt_m = omvt.unpack_bytes(ret_motec, "motecdisplay.bin")
        self.assertEqual(kind_m, "motecdisplay")
        self.assertIn("PITLIMITER = 0.5 0.5 0", txt_m)
        _, repacked_m = omvt.pack_bytes(txt_m, kind="motecdisplay")
        self.assertEqual(repacked_m, ret_motec)

        raw_cb = _make_synthetic_cockpit_bin("donor_gt3", display="display_donor_gt3")
        new_cb = cockpit.retarget_cockpit_bin(
            raw_cb, "donor_gt3", "my_ac_gt3", "My_AC_GT3", display_name="display_my_ac_gt3",
        )
        parsed = cockpit.parse(new_cb)
        self.assertEqual(parsed.get_string(cockpit.F_DISPLAY), "display_my_ac_gt3")
        self.assertEqual(parsed.get_string(cockpit.F_CONTAINER), "Container")
        self.assertEqual(parsed.get_string(cockpit.F_COCKPIT_VHF), "My_AC_GT3_Cockpit.vhf")
        self.assertEqual(parsed.uid, pak_tool.path_uid(r"vehicles\my_ac_gt3\my_ac_gt3_cockpit.bin"))

    def test_omvt_configure_digital_cockpit_and_pack_unpack_roundtrip(self):
        import tempfile
        from pathlib import Path
        from ams2kit import actions, omvt

        # Build a valid full 304B Q02 v5 cockpit binary with NULL F_DISPLAY (analog donor simulation)
        analog_txt = "\n".join([
            "[cockpit]",
            "version = 5",
            "id = 0011223344556677",
            "gear_shifter = ",
            "model = analog_donor_Cockpit.vhf",
            "display = ",
            "cockpit_camera = 0.35 0.72 -0.1",
            "rear_camera = 0.0 0.9 -1.5",
            "shotgun_camera = -0.35 0.72 -0.1",
            "redline = 6800.0",
        ]) + "\n"
        analog_bin = omvt.cockpit_bin.pack_bytes(analog_txt)
        self.assertIsNone(cockpit.parse(analog_bin).ptr(cockpit.F_DISPLAY))

        upgraded = cockpit.configure_digital_cockpit_bin(
            analog_bin,
            display_name="display_ferrari_296_test",
            rpm_range=(6500.0, 7900.0),
            redline=8100.0,
            car_key="ferrari_296_test",
        )
        cb_u = cockpit.parse(upgraded)
        self.assertEqual(cb_u.get_string(cockpit.F_DISPLAY), "display_ferrari_296_test")
        self.assertEqual(cb_u.uid, pak_tool.path_uid(r"vehicles\ferrari_296_test\ferrari_296_test_cockpit.bin"))
        kind_u, txt_u = omvt.unpack_bytes(upgraded, "ferrari_296_test_cockpit.bin")
        self.assertEqual(kind_u, "cockpit")
        self.assertIn("display = display_ferrari_296_test", txt_u)
        self.assertIn("redline = 8100.0", txt_u)
        self.assertIn("RPMBar = 6500.0 7900.0", txt_u)

        # Roundtrip OMVT directory unpack/pack via actions helpers
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "veh"
            txt_dir = Path(td) / "txt"
            repack_dir = Path(td) / "repack"
            vdir.mkdir()
            (vdir / "ferrari_296_test_cockpit.bin").write_bytes(upgraded)
            (vdir / "motecdisplay.bin").write_bytes(
                omvt.motecdisplay.pack_bytes(
                    "[motecdisplay]\nid = 0102030405060708\nscreen = _LCD\nlight = _LCD_LIGHT\n"
                    "globalSelfIlluminationFactor = 0.5\nstates = ON OFF\npages = PAGE1\n\n[widgets]\nPITLIMITER = 0.5 0.5 0\n"
                )
            )
            (vdir / "ferrari_296_test.cdfbin").write_bytes(
                omvt.dfbin.pack_bytes("[CHASSIS]\nmass=1250.0\n")
            )
            res_u = actions.unpack_vehicle_files(vdir, out_dir=txt_dir)
            self.assertEqual(set(res_u["files"].keys()), {
                "ferrari_296_test_cockpit.bin", "motecdisplay.bin", "ferrari_296_test.cdfbin",
            })
            res_p = actions.pack_vehicle_files(txt_dir, out_dir=repack_dir)
            self.assertTrue((repack_dir / "ferrari_296_test_cockpit.bin").is_file())
            self.assertTrue((repack_dir / "motecdisplay.bin").is_file())
            self.assertTrue((repack_dir / "ferrari_296_test.cdfbin").is_file())
            self.assertEqual((repack_dir / "motecdisplay.bin").read_bytes(), (vdir / "motecdisplay.bin").read_bytes())


@unittest.skipUnless(os.path.exists(PAK), "game not installed")
class CockpitBinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            r = paks.PakReader(PAK)
        except PermissionError as exc:
            raise unittest.SkipTest(f"sandbox blocks reading HRDFPERSISTENT.bff: {exc}")
        cls.files = {p: r.read(p) for p in r.paths if "cockpit" in p.lower() and p.lower().endswith(".bin")}

    def test_roundtrip_and_uid(self):
        self.assertGreater(len(self.files), 300)
        for p, d in self.files.items():
            cb = cockpit.parse(d)
            self.assertEqual(cb.to_bytes(), d, p)
            self.assertEqual(cb.uid, pak_tool.path_uid(p.lower()), p)
            lim = cb.get_seat_limits()
            if lim is not None:
                self.assertGreaterEqual(lim["long_max"], lim["long_min"], p)

    def test_retarget_camaro(self):
        d = self.files[r"vehicles\camaro_ss\camaro_ss_cockpit.bin"]
        n = cockpit.retarget_cockpit_bin(d, "camaro_ss", "byd_seal", "BYD_Seal")
        s = cockpit.parse(n).strings()
        self.assertEqual(s["cockpit_vhf"], "BYD_Seal_Cockpit.vhf")
        self.assertEqual(s["gearshift_node"], "CAMARO_SS_GEARSHIFT_CPIT")
        self.assertEqual(s["display"], "display_camaro_ss")
        self.assertEqual(cockpit.parse(n).uid, pak_tool.path_uid(r"vehicles\byd_seal\byd_seal_cockpit.bin"))
        self.assertEqual(len(n), len(d))   # shorter name: rewritten in place

    def test_retarget_longer_name(self):
        d = self.files[r"vehicles\lamborghini_veneno\lamborghini_veneno_cockpit.bin"]
        n = cockpit.retarget_cockpit_bin(d, "lamborghini_veneno", "a_much_longer_car_name_x", "A_Much_Longer_Car_Name_X")
        cb = cockpit.parse(n)
        self.assertEqual(cb.get_string(cockpit.F_COCKPIT_VHF), "A_Much_Longer_Car_Name_X_Cockpit.vhf")
        self.assertEqual(cb.get_string(cockpit.F_DISPLAY), "display_lamborghini_veneno")
        self.assertEqual(cb.enum_fixups, cockpit.parse(d).enum_fixups)
        self.assertEqual(cb.to_bytes(), n)


if __name__ == "__main__":
    unittest.main()
