"""Tests for pure vanilla vehicle cloning (`ams2kit.kn5.vanilla_clone`).

    python -m unittest tests.test_vanilla_clone -v
"""
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ams2kit import buildphys, cockpit, crd, pak_tool, paks, physics  # noqa: E402
from ams2kit.kn5 import vanilla_clone  # noqa: E402
from test_cockpit import _make_synthetic_cockpit_bin  # noqa: E402


def _make_minimal_vdfm(name: str = "van_gt") -> bytes:
    """Construct a valid serialized-struct `.vdfm` accepted by `physics.write_vdfm` / `serial_layout_ok`."""
    data_sz = physics.VDFM_STRINGS - physics.VDFM_DATA  # 0x1C0
    data_blk = bytearray(data_sz)
    relocs = [f - physics.VDFM_DATA for f in buildphys.VDFM_ALL]
    strtab = name.encode("latin-1") + b"\x00"
    for r in relocs:
        struct.pack_into("<Q", data_blk, r, 0)
    rel_blk = b"".join(struct.pack("<Q", r) for r in relocs)
    blk_blk = b"\x00" * 16

    head = bytearray(0x10)
    head[0:4] = bytes.fromhex("51020104")
    head[4] = 0  # header_pad: table is 0x10 + 4*8 = 0x30 -> aligned to 16

    sec_specs = [
        (data_sz, 0x00, -data_sz % 16),
        (len(strtab), 0x32, -len(strtab) % 16),
        (len(rel_blk), 0x10, -len(rel_blk) % 16),
        (len(blk_blk), 0x50, -len(blk_blk) % 16),
    ]
    tbl = b"".join(struct.pack("<IBBH", sz, kind, pad, 0) for sz, kind, pad in sec_specs)
    out = bytearray(head + tbl)
    out += data_blk + b"\x00" * (-len(data_blk) % 16)
    out += strtab + b"\x00" * (-len(strtab) % 16)
    out += rel_blk + b"\x00" * (-len(rel_blk) % 16)
    out += blk_blk + b"\x00" * (-len(blk_blk) % 16)
    return bytes(out)


def _make_pak(path: Path, name: str, entries: dict[str, bytes]):
    pak = pak_tool.Pak(name=name, entries=[paks.Entry.from_file(k, v, 0) for k, v in entries.items()])
    path.parent.mkdir(parents=True, exist_ok=True)
    paks.write_plain(pak, path)


class TestVanillaCloneStdlib(unittest.TestCase):
    def test_build_clone_crd_keep_exhaust_vs_strip(self):
        donor_crd = """<?xml version="1.0"?>
<Reflection>
    <class name="VehicleDetails" base="BPersistent">
        <prop name="Name" type="String" />
        <prop name="DLC ID" type="U32" />
        <prop name="Exhaust Position 1" type="Vec3" />
        <prop name="XLASTID" type="U32" />
        <prop name="Cockpit properties" type="String" />
        <prop name="IMSA Cockpit properties" type="String" />
    </class>
    <data class="VehicleDetails" id="0x1">
        <prop name="Name" data="Van_GT" />
        <prop name="DLC ID" data="123" />
        <prop name="Exhaust Position 1" data="0.2,-0.1,1.8" />
        <prop name="XLASTID" data="100" />
        <prop name="Cockpit properties" data="van_gt_cockpit.bin" />
        <prop name="IMSA Cockpit properties" data="van_gt_cockpit.bin" />
    </data>
</Reflection>"""
        vanilla_out = vanilla_clone.build_clone_crd(
            donor_crd, "My_GT", "My GT", "my_gt", "My_GT_Cockpit.bin", 565, keep_exhaust=True,
        )
        self.assertNotIn("DLC ID", vanilla_out)
        self.assertIn("Exhaust Position 1", vanilla_out)
        self.assertEqual(crd.crd_consistency(vanilla_out), [])

        kn5_out = vanilla_clone.build_clone_crd(
            donor_crd, "My_GT", "My GT", "my_gt", "My_GT_Cockpit.bin", 565, keep_exhaust=False,
        )
        self.assertNotIn("DLC ID", kn5_out)
        self.assertNotIn("Exhaust Position 1", kn5_out)
        self.assertEqual(crd.crd_consistency(kn5_out), [])

    def test_clone_vanilla_car_synthetic_end_to_end(self):
        crd_xml = """<?xml version="1.0"?>
<Reflection>
    <class name="VehicleDetails" base="BPersistent">
        <prop name="Name" type="String" />
        <prop name="Vehicle Name" type="String" />
        <prop name="ShortVehicleName" type="String" />
        <prop name="XLASTID" type="U32" />
        <prop name="Vehicle Render Model" type="String" />
        <prop name="Vehicle Physics Model" type="String" />
        <prop name="Vehicle Properties" type="String" />
        <prop name="Vehicle Class" type="String" />
        <prop name="Shadow Texture" type="String" />
        <prop name="Driver Character" type="String" />
        <prop name="Cockpit properties" type="String" />
        <prop name="IMSA Cockpit properties" type="String" />
        <prop name="DLC ID" type="U32" />
        <prop name="Exhaust Position 1" type="Vec3" />
    </class>
    <data class="VehicleDetails" id="0x1">
        <prop name="Name" data="Van_GT" />
        <prop name="Vehicle Name" data="Vanilla GT" />
        <prop name="ShortVehicleName" data="Vanilla GT" />
        <prop name="XLASTID" data="500" />
        <prop name="Vehicle Render Model" data="Van_GT.vhf" />
        <prop name="Vehicle Physics Model" data="Van_GT" />
        <prop name="Vehicle Properties" data="Van_GT" />
        <prop name="Vehicle Class" data="GT3" />
        <prop name="Shadow Texture" data="van_gt_ambsh.dds" />
        <prop name="Driver Character" data="Van_GT" />
        <prop name="Cockpit properties" data="Van_GT_Cockpit.bin" />
        <prop name="IMSA Cockpit properties" data="Van_GT_Cockpit.bin" />
        <prop name="DLC ID" data="777" />
        <prop name="Exhaust Position 1" data="0.3,0.2,1.9" />
    </data>
</Reflection>"""
        vehicle_list = '<?xml version="1.0"?><Reflection><data><prop name="List" data="vehicles\\van_gt\\van_gt.crd" /></data></Reflection>'
        ext_vhf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<CAR Name="Van_GT">\n'
            '  <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="1" subobjects="1">\n'
            '    <SPHERE Centre="0 0.5 0 1" Radius="2.5" />\n'
            '    <MATRIX id="0" Offset="0 0 0" Orientation="0 0 0 1" Scale="1" />\n'
            '    <NODE type="OBJECT" Name="BODY_LODA" MatrixNumber="0" instances="1" userflags="112">\n'
            '      <RESOURCE Filename="vehicles\\van_gt\\van_gt_body_loda.meb" />\n'
            '      <SPHERE Centre="0 0.5 0 1" Radius="2.0" />\n'
            '    </NODE>\n'
            '  </NODE>\n'
            '</CAR>\n'
        )
        cpit_vhf = ext_vhf.replace("van_gt_body_loda.meb", "van_gt_cockpit_cpit.meb")
        rcf_txt = (
            '<?xml version="1.0" encoding="utf-8" ?>\n'
            '<REPLACEMENT_SYSTEM>\n'
            '  <CONFIG>\n'
            '    <USEROVERRIDESFILE VALUE="Vehicles\\Textures\\CustomLiveries\\Overrides\\van_gt\\van_gt.xml" />\n'
            '  </CONFIG>\n'
            '  <CONDITION LIVERY="51">\n'
            '    <REPLACE TEXTURE="vehicles\\textures\\van_gt\\body.dds" NEWTEXTURE="vehicles\\textures\\van_gt\\body.dds" />\n'
            '  </CONDITION>\n'
            '</REPLACEMENT_SYSTEM>\n'
        )
        cbin_bytes = _make_synthetic_cockpit_bin("van_gt", seat=(0.0, 0.0, 0.0, 0.0, 0.0, 0))
        driveline_rg = 'RECORD VAN_GT_DRIVELINE_01 l_driveline\n\tname "VAN_GT"\n\tcontents RWD_MODERN_SEQUENTIAL_2_FLEX_v3\n'

        with tempfile.TemporaryDirectory() as td:
            sb = Path(td) / "ams2"
            (sb / "Pakfiles" / "Vehicles").mkdir(parents=True)
            (sb / "AMS2AVX.exe").write_bytes(b"MZ")
            _make_pak(sb / "Pakfiles" / "BOOTFLOW.bff", "BOOTFLOW", {
                "vehicles\\vehiclelist.lst": b"vehicles\\van_gt\\van_gt.crd\n",
                "vehicles\\van_gt\\van_gt.crd": crd_xml.encode("utf-8"),
                "vehicles\\vehicledata.xml": vehicle_list.encode("utf-8"),
            })
            _make_pak(sb / "Pakfiles" / "PHYSICSPERSISTENT.bff", "PHYSICSPERSISTENT", {
                "vehicles\\physics\\driveline\\driveline.rg": driveline_rg.encode("latin-1"),
                "vehicles\\physics\\statistics\\van_gt.mrdf": b"MRDF_DATA",
                "vehicles\\physics\\vehicles\\van_gt.vdfm": _make_minimal_vdfm("van_gt"),
            })
            _make_pak(sb / "Pakfiles" / "HRDFPERSISTENT.bff", "HRDFPERSISTENT", {
                "vehicles\\van_gt\\van_gt_cockpit.bin": cbin_bytes,
                "vehicles\\van_gt\\van_gt.cdp": b"CDP_DATA",
                "vehicles\\van_gt\\van_gt.cdv": b"CDV_DATA",
                "vehicles\\van_gt\\motecdisplay.bin": b"MOTEC_DATA",
                "vehicles\\van_gt\\pitcontroller.bin": b"PIT_DATA",
                "vehicles\\van_gt\\anims\\configanim.bin": b"CFG_ANIM",
            })
            _make_pak(sb / "Pakfiles" / "GUIVEHICLEIMAGES.bff", "GUIVEHICLEIMAGES", {
                "gui\\vehicleimages\\vehicleimages_van_gt\\van_gt_livery_51.dds": b"DDS_PREV",
            })
            _make_pak(sb / "Pakfiles" / "Vehicles" / "Van_GT.bff", "Van_GT", {
                "vehicles\\van_gt\\van_gt.vhf": ext_vhf.encode("utf-8"),
                "vehicles\\van_gt\\van_gt.vhf.bml": b"BML_SKIP",
                "vehicles\\van_gt\\van_gt.rcf": rcf_txt.encode("utf-8"),
                "vehicles\\van_gt\\van_gt_body_loda.meb": b"MEB_BODY",
                "vehicles\\van_gt\\van_gt_paint.bmt": b"BMT_PAINT",
                "vehicles\\van_gt\\van_gt_ambsh.dds": b"AMBSH",
                "vehicles\\van_gt\\van_gt.csdbin": b"CSD",
                "vehicles\\van_gt\\anims\\driver_van_gt.bab": b"BAB_ANIM",
                "vehicles\\textures\\van_gt\\body.dds": b"DDS_BODY",
                "vehicles\\physics\\chassis\\van_gt.cdfbin": b"CDF",
                "vehicles\\physics\\suspension\\van_gt.sdfbin": b"SDF",
                "vehicles\\physics\\engines\\van_gt.edfbin": b"EDF",
                "vehicles\\physics\\gearbox\\van_gt.gdfbin": b"GDF",
                "vehicles\\physics\\collision\\van_gt.xml": b'<NODE Name="COLLISION_CONVEX_VAN_GT" />',
                "animation\\driver\\van_gt\\van_gt.bab": b"DRV_BAB",
            })
            _make_pak(sb / "Pakfiles" / "Vehicles" / "Van_GT_Cockpit.bff", "Van_GT_Cockpit", {
                "vehicles\\van_gt\\van_gt_cockpit.vhf": cpit_vhf.encode("utf-8"),
                "vehicles\\van_gt\\van_gt_cockpit_cpit.meb": b"MEB_CPIT",
                "vehicles\\textures\\van_gt\\dash.dds": b"DDS_DASH",
            })
            _make_pak(sb / "Pakfiles" / "Vehicles" / "Van_GT_Livery.bff", "Van_GT_Livery", {
                "vehicles\\textures\\van_gt\\livery_01.dds": b"DDS_LIV",
            })

            rep = vanilla_clone.clone_vanilla_car(
                sb, "Van_GT", clone_name="My_GT_Clone", clone_display="My GT Clone", clone_class="GT_Custom", log=lambda *_: None,
            )
            self.assertEqual(rep["mode"], "clone_vanilla")
            self.assertEqual(rep["clone_kind"], "vanilla")
            self.assertEqual(rep["meb_count"], 2)
            self.assertEqual(rep["bmt_count"], 1)
            self.assertEqual(rep["dds_count"], 3)
            self.assertEqual(rep["preview_count"], 1)
            self.assertEqual(rep["crd_validation"], [])

            car_dir = sb / "Vehicles" / "my_gt_clone"
            self.assertTrue((car_dir / "My_GT_Clone.vhf").is_file())
            self.assertFalse((car_dir / "My_GT_Clone.vhf.bml").exists())
            vhf_written = (car_dir / "My_GT_Clone.vhf").read_text(encoding="utf-8")
            self.assertIn("vehicles\\my_gt_clone\\van_gt_body_loda.meb", vhf_written)
            self.assertTrue((car_dir / "van_gt_body_loda.meb").is_file())
            self.assertTrue((car_dir / "van_gt_cockpit_cpit.meb").is_file())
            self.assertTrue((car_dir / "My_GT_Clone_Cockpit.vhf").is_file())
            self.assertTrue((car_dir / "My_GT_Clone_Cockpit.bin").is_file())
            self.assertTrue((car_dir / "my_gt_clone.cdp").is_file())
            self.assertTrue((car_dir / "motecdisplay.bin").is_file())
            self.assertTrue((car_dir / "my_gt_clone.csdbin").is_file())
            self.assertTrue((car_dir / "My_GT_Clone_ambsh.dds").is_file())
            self.assertTrue((sb / "Vehicles" / "Textures" / "my_gt_clone" / "body.dds").is_file())
            self.assertTrue((sb / "Vehicles" / "Textures" / "my_gt_clone" / "livery_01.dds").is_file())
            self.assertTrue((sb / "GUI" / "VehicleImages" / "vehicleimages_my_gt_clone" / "my_gt_clone_livery_51.dds").is_file())
            self.assertTrue((sb / "Pakfiles" / "Vehicles" / "My_GT_Clone.bff").is_file())
            self.assertTrue((sb / "Pakfiles" / "Vehicles" / "My_GT_Clone_Cockpit.bff").is_file())
            self.assertTrue((sb / "Pakfiles" / "Vehicles" / "My_GT_Clone_Livery.bff").is_file())

            # Cloned physics exist independently and VDFM points to my_gt_clone while keeping tyres at van_gt
            vdfm_out = sb / "Vehicles" / "physics" / "vehicles" / "my_gt_clone.vdfm"
            self.assertTrue(vdfm_out.is_file())
            self.assertTrue(physics.serial_layout_ok(vdfm_out.read_bytes()))
            vf = physics.read_vdfm(vdfm_out.read_bytes())
            self.assertEqual(vf["chassis"], "my_gt_clone")
            self.assertEqual(vf["suspension"], "my_gt_clone")
            self.assertEqual(vf["engine"], "my_gt_clone")
            self.assertEqual(vf["gearbox"], "my_gt_clone")
            self.assertEqual(vf["tyres"], "van_gt")
            self.assertTrue((sb / "Vehicles" / "physics" / "chassis" / "my_gt_clone.cdfbin").is_file())
            self.assertTrue((sb / "Vehicles" / "physics" / "suspension" / "my_gt_clone.sdfbin").is_file())
            self.assertTrue((sb / "Vehicles" / "physics" / "engines" / "my_gt_clone.edfbin").is_file())
            self.assertTrue((sb / "Vehicles" / "physics" / "gearbox" / "my_gt_clone.gdfbin").is_file())
            self.assertTrue((sb / "Vehicles" / "physics" / "statistics" / "my_gt_clone.mrdf").is_file())
            col_xml = (sb / "Vehicles" / "physics" / "collision" / "my_gt_clone.xml").read_text(encoding="utf-8")
            self.assertIn("COLLISION_CONVEX_MY_GT_CLONE", col_xml)

            # CRD preserves Exhaust Position 1 and drops DLC ID
            crd_out = (car_dir / "my_gt_clone.crd").read_text(encoding="utf-8")
            self.assertIn("Exhaust Position 1", crd_out)
            self.assertNotIn("DLC ID", crd_out)
            self.assertEqual(crd.crd_consistency(crd_out), [])

            # Cockpit bin keeps valid seat limits & points to My_GT_Clone_Cockpit.vhf
            cb = cockpit.parse((car_dir / "My_GT_Clone_Cockpit.bin").read_bytes())
            self.assertEqual(cb.get_string(cockpit.F_COCKPIT_VHF), "My_GT_Clone_Cockpit.vhf")
            self.assertGreaterEqual(cb.get_seat_limits()["long_max"], 0.15)

            # Registration metadata
            meta = json.loads((sb / "UserData" / "Mods" / "My_GT_Clone" / "_kn5_clone.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["clone_kind"], "vanilla")
            self.assertEqual(
                (sb / "UserData" / "Mods" / "My_GT_Clone" / "vehiclelist.lst").read_text(encoding="utf-8").strip(),
                "vehicles\\my_gt_clone\\my_gt_clone.crd",
            )

            # Re-cloning / uninstall cleanly removes cloned artifacts and leaves BOOTFLOW.bff intact
            vanilla_clone._uninstall_existing_clone("My_GT_Clone", sb)
            self.assertFalse(car_dir.exists())
            self.assertFalse((sb / "Pakfiles" / "Vehicles" / "My_GT_Clone.bff").exists())
            self.assertTrue((sb / "Pakfiles" / "BOOTFLOW.bff").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
