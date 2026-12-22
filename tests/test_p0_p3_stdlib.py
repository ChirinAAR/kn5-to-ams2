"""Pure-stdlib P0-P3 regression suite (runs on Emscripten stdlib Python as well as full Python).

    python -m unittest tests.test_p0_p3_stdlib -v
"""
import importlib.util
import io
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ams2kit import cockpit, crd, liveries, materials  # noqa: E402
from ams2kit.kn5 import ac_data  # noqa: E402

HAS_NUMPY = importlib.util.find_spec("numpy") is not None


def _encrypt_acd_entry_bytes(plain: bytes, key_bytes: bytes | str) -> bytes:
    """Encrypt plain bytes using AC's rolling-key scheme so `unpack_acd` decrypts them back."""
    kb_list = list(key_bytes) if isinstance(key_bytes, (bytes, bytearray)) else [ord(c) for c in key_bytes]
    out = bytearray()
    for i, b in enumerate(plain):
        kb = kb_list[i % len(kb_list)]
        enc_b = (b + kb) % 256
        out.extend(struct.pack("<I", enc_b))
    return bytes(out)


class TestAcdAndIniParsers(unittest.TestCase):
    def test_bundled_acd_tool_present(self):
        exe = ac_data._acd_tool_path()
        self.assertIsNotNone(exe, "tools/acd_file/acd_file.exe must be bundled")
        self.assertTrue(exe.is_file())
        self.assertTrue((exe.parent / "acd_or_data.cmd").is_file())

    def test_derive_acd_key_matches_acd_file_exe(self):
        # Exact IL formula in acd_file.exe: range(1, len - 3, 3) on lowercase folder name
        self.assertEqual(ac_data._derive_acd_key("ks_ferrari_f2004"), b"179-44-163-59-166-193-14-53")

    def test_unpack_acd_synthetic_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            car_dir = Path(td) / "ks_ferrari_f2004"
            car_dir.mkdir(parents=True)
            key = ac_data._derive_acd_key(car_dir.name)
            payload_name = b"car.ini"
            plain = b"[HEADER]\nSHORT_NAME=Ferrari F2004\n[GRAPHICS]\nDRIVEREYES=0.0,0.65,0.2\n"
            enc = _encrypt_acd_entry_bytes(plain, key)
            # Negative header int32 + second int32 + entry (name_len, name, entry_len, dword-per-byte data)
            blob = (
                struct.pack("<ii", -1111, 1)
                + struct.pack("<I", len(payload_name))
                + payload_name
                + struct.pack("<I", len(plain))
                + enc
            )
            acd_path = car_dir / "data.acd"
            acd_path.write_bytes(blob)
            out = ac_data.unpack_acd(acd_path, car_dir.name)
            self.assertIn("car.ini", out)
            self.assertEqual(out["car.ini"], plain.decode("utf-8"))

    def test_kunos_and_csp_ini_parsers_and_lod0_resolve(self):
        with tempfile.TemporaryDirectory() as td:
            car_dir = Path(td) / "demo_car"
            (car_dir / "data").mkdir(parents=True)
            (car_dir / "extension").mkdir(parents=True)
            (car_dir / "demo_hi.kn5").write_bytes(b"sc6969\x05\x00\x00\x00")
            (car_dir / "demo_lo.kn5").write_bytes(b"sc6969\x05\x00\x00\x00")

            (car_dir / "data" / "lods.ini").write_text(
                "[LOD_0]\nFILE=demo_hi.kn5\nIN=0\nOUT=15\n"
                "[LOD_1]\nFILE=demo_lo.kn5\nIN=15\nOUT=200\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "car.ini").write_text(
                "[INFO]\nNAME=Demo Car\n[GRAPHICS]\nGRAPHICS_OFFSET=0.0,-0.02,0.05\nDRIVEREYES=-0.35,0.85,0.10\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "lights.ini").write_text(
                "[LIGHT_0]\nNAME=REAR_LAMP\nCOLOR=20,2,2\n[BRAKE_0]\nNAME=REAR_LAMP\nCOLOR=50,0,0\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "mirrors.ini").write_text(
                "[MIRROR_0]\nNAME=GEO_MIRROR_L\n[MIRROR_1]\nNAME=GEO_MIRROR_C\n[MIRROR_2]\nNAME=GEO_MIRROR_R\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "blurred_objects.ini").write_text(
                "[OBJECT_0]\nNAME=RIM_BLUR_LF\nMIN_SPEED=12\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "digital_instruments.ini").write_text(
                "[ITEM_0]\nPARENT=MOTEC_SCREEN\nTYPE=RPM\nPOSITION=0,0,0\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "driver3d.ini").write_text(
                "[MODEL]\nNAME=driver_no_HANS\nPOSITION=0.0,0.01,-0.03\n[STEER_ANIMATION]\nNAME=steer.ksanim\nLOCK=450\n[HIDE_OBJECT_0]\nNAME=DRIVER:HELMET\n",
                encoding="utf-8",
            )
            (car_dir / "data" / "analog_instruments.ini").write_text(
                "[RPM_INDICATOR]\nOBJECT_NAME=ARROW_RPM\n"
                "[PLACE_HOLDER_0]\nOBJECT_NAME=ARROW_OIL_PRESSURE\n"
                "[PLACE_HOLDER_1]\nOBJECT_NAME=ARROW_OIL\n"
                "[PLACE_HOLDER_2]\nOBJECT_NAME=ARROW_FUEL_PRESS\n",
                encoding="utf-8",
            )
            (car_dir / "extension" / "ext_config.ini").write_text(
                "[MODEL_REPLACEMENT_0]\nHIDE=OLD_SPOILER,OLD_ANTENNA\nINSERT=new_wing.kn5\nINSERT_AFTER=BODY\n"
                "[SHADER_REPLACEMENT_0]\nMATERIALS=EXT_PAINT\nSHADER=ksPerPixelMultiMap\nPROP_0=fresnelMaxLevel,0.9\nPROP_1=isAdditive,0\nRESOURCE_0=txDetail,detail.dds\nRESOURCE_FILE_0=detail.dds\n",
                encoding="utf-8",
            )

            acd = ac_data.load_ac_data(car_dir)
            self.assertAlmostEqual(acd["graphics_offset"][1], -0.02, places=4)
            self.assertAlmostEqual(acd["graphics_offset"][2], 0.05, places=4)
            self.assertEqual(acd["mirrors"][0]["name"], "GEO_MIRROR_L")
            self.assertEqual(len(acd["mirrors"]), 3)
            self.assertEqual(acd["mirror_names"], {"geo_mirror_l", "geo_mirror_c", "geo_mirror_r"})
            self.assertIn("REAR_LAMP", [k.upper() for k in acd["combined_brake_lights"]])
            self.assertEqual(acd["digital"]["primary_display_parent"], "MOTEC_SCREEN")
            self.assertEqual(acd["driver3d"]["hide_objects"], ["driver:helmet"])
            self.assertEqual(acd["analog_gauges"]["arrow_rpm"]["kind"], "TACH")
            self.assertEqual(acd["analog_gauges"]["arrow_oil_pressure"]["kind"], "OILP")
            self.assertEqual(acd["analog_gauges"]["arrow_oil"]["kind"], "OILT")
            self.assertEqual(acd["analog_gauges"]["arrow_fuel_press"]["kind"], "FUELP")
            self.assertIn("OLD_SPOILER", acd["csp"]["model_replacements"][0]["hide"])
            sr0 = acd["csp"]["shader_replacements"][0]
            self.assertIn("fresnelMaxLevel", sr0["props"])
            self.assertIn("isAdditive", sr0["props"])
            self.assertEqual(sr0["textures"]["txDetail"], "detail.dds")

            resolved, redirected = ac_data.resolve_primary_kn5(car_dir / "demo_lo.kn5", car_dir, ac_data=acd)
            self.assertTrue(redirected)
            self.assertEqual(resolved.name, "demo_hi.kn5")


class TestMaterialsAndLiveriesStdlib(unittest.TestCase):
    def test_templates_opaque_glass_wrap_and_overrides_xml(self):
        self.assertEqual(materials.resolve_material_template("carpaint_livery"), "bodywork2")
        self.assertEqual(materials.resolve_material_template("carbon_weave"), "bodywork_carbon")
        self.assertEqual(materials.resolve_material_template("chrome_metal"), "vehicles_basic_chrome")
        self.assertEqual(materials.resolve_material_template("matte_plastic_rubber"), "bodywork_plastic")

        mtx_opaque = materials.build_mtx_xml(
            "test_opaque", "vehicles_basic_translucent", {"diffuseTexture": "a.dds"}, [], force_opaque=True, alpha_ref=0.5,
        )
        self.assertIn('vehicles_basic.fx', mtx_opaque)
        self.assertIn('<enabled e="false" />', mtx_opaque)
        self.assertIn('ET_STANDARD', mtx_opaque)
        self.assertNotIn("<addressu>", mtx_opaque.lower())
        self.assertEqual(materials.ensure_wrap_samplers(mtx_opaque), mtx_opaque)

        mtx_glass = materials.build_mtx_xml("test_glass", "glass", {"diffuseTexture": "g.dds"}, [])
        self.assertIn('<writeenabled w="false" />', mtx_glass.lower())

        # Fix 1: bodywork2 must be strictly opaque (AlphaBlend=false, no AlphaTest, no FRESNEL_MAPPING/fresnelTexture)
        mtx_body = materials.build_mtx_xml(
            "test_body", "bodywork2",
            {"diff": "body_diff.dds", "spec": "body_spec.dds", "fresnel": "body_fresnel.dds", "vinyls": "body_vinyls.dds"},
            {"fresnelFactor": 0.67},
        )
        self.assertIn('bodywork2.fx', mtx_body)
        self.assertIn('<alphablendparams>\n    <enabled e="false" />\n  </alphablendparams>', mtx_body)
        self.assertNotIn('<alphatestparams>', mtx_body)
        self.assertNotIn('FRESNEL_MAPPING', mtx_body)
        self.assertNotIn('fresnelTexture', mtx_body)
        self.assertNotIn('vinylsTexture', mtx_body)
        self.assertIn('<writeenabled w="true" />', mtx_body.lower())

        # Vanilla-derived shader presets (llantas vs neumáticos, grillas, dashes, relojes, pantallas, LEDs, open-wheel, mecánicos)
        import xml.etree.ElementTree as ET
        expected_shaders = {
            "wheels_rim": ("wheels.fx", "Wheels"),
            "tyres": ("wheels.fx", "Wheels"),
            "grille_radiator": ("vehicles_basic_alphatest.fx", "VehicleBasic_AlphaTest"),
            "grille_mesh_translucent": ("vehicles_basic_translucent.fx", "VehicleBasic_Translucent"),
            "dash_plastic": ("vehicles_basic.fx", "VehicleBasic"),
            "dash_carbon": ("bodywork_carbon_cpit.fx", "Bodywork"),
            "gauges_backlit": ("vehicles_basic.fx", "VehicleBasic"),
            "gauges_glass": ("vehicles_basic_translucent.fx", "VehicleBasic_Translucent_Glassy"),
            "display_lcd": ("hud_solid.fx", "Motec_Emissive"),
            "leds_emissive": ("hud.fx", "HUD_Translucent_Emissive"),
            "leds_steeringwheel": ("vehicles_basic_separated_emission.fx", "VehicleBasic"),
            "openwheel_cockpit": ("vehicles_basic.fx", "VehicleBasic"),
            "openwheel_cockpit_metal": ("vehicles_basic.fx", "VehicleBasic"),
            "mechanical_metal": ("vehicles_basic.fx", "VehicleBasic"),
            "mechanical_exhaust": ("vehicles_basic.fx", "VehicleBasic"),
            "bodywork_chrome": ("bodywork2.fx", "Bodywork"),
            "leather_interior": ("vehicles_basic.fx", "VehicleBasic"),
            "light_lens_glassy": ("vehicles_basic_translucent.fx", "VehicleBasic_Translucent_Glassy"),
        }
        for key, (sh_sub, tech) in expected_shaders.items():
            xml_txt = materials.build_mtx_xml(f"test_{key}", key, {"diff": "d.dds", "spec": "s.dds", "norm": "n.dds"})
            el = ET.fromstring(xml_txt)
            self.assertIn(sh_sub, el.attrib["shader"].lower(), f"{key} shader mismatch")
            self.assertEqual(el.attrib["technique"], tech, f"{key} technique mismatch")
            self.assertEqual(int(el.attrib["numparams"]), len(el.findall("shaderparam")), f"{key} numparams mismatch")
        self.assertIn("DIRT_MAPPING", materials.build_mtx_xml("t", "tyres", {"diff": "d.dds"}))
        self.assertNotIn("DIRT_MAPPING", materials.build_mtx_xml("r", "wheels_rim", {"diff": "d.dds"}))

        # Anti-black-artifact checks: bodywork_plastic uses vehicles_basic.fx, bodywork_carbon omits invalid USE_VINYLS,
        # and bodywork_chrome includes compiled USE_CRUMPLE_MAP.
        mtx_plastic = materials.build_mtx_xml("p", "bodywork_plastic", {"diff": "d.dds"})
        self.assertIn("vehicles_basic.fx", mtx_plastic)
        self.assertNotIn("bodywork_carbon.fx", mtx_plastic)
        mtx_carbon = materials.build_mtx_xml("c", "bodywork_carbon", {"diff": "d.dds"})
        self.assertIn("USE_CRUMPLE_MAP", mtx_carbon)
        self.assertNotIn("USE_VINYLS", mtx_carbon)
        self.assertNotIn("vinylsTexture", mtx_carbon)
        mtx_chrome = materials.build_mtx_xml("ch", "bodywork_chrome", {"diff": "d.dds"})
        self.assertIn("USE_CRUMPLE_MAP", mtx_chrome)

        # Fix 1 (V2): build_rcf must always expose primary paint slot as NAME="BODY" even when multiple textures exist
        from ams2kit.kn5 import kn5_vhf
        rcf = kn5_vhf.build_rcf(
            "demo_car", "Demo Car",
            [
                {"diffuse": "vehicles\\textures\\demo_car\\body_diff.dds"},
                {"diffuse": "vehicles\\textures\\demo_car\\wing_diff.dds"},
            ],
            liveries=[{
                "id": 51,
                "name": "Selected Skin",
                "replaces": [
                    ("vehicles\\textures\\demo_car\\body_diff.dds", "vehicles\\textures\\demo_car\\skins\\livery_51_body.dds"),
                ],
            }],
        )
        self.assertIn('TEXTURE="vehicles\\textures\\demo_car\\body_diff.dds" NEWTEXTURE="vehicles\\textures\\demo_car\\body_diff.dds" NAME="BODY"', rcf)
        self.assertIn('NEWTEXTURE="vehicles\\textures\\demo_car\\skins\\livery_51_body.dds"', rcf)

        ov_xml = liveries.build_overrides_xml(
            "demo_gt3",
            [{
                "id": 51,
                "name": "Demo #01",
                "replaces": [("vehicles\\textures\\demo_gt3\\livery_01.dds", "vehicles\\textures\\demo_gt3\\skin1.dds")],
                "carbon_rel": "vehicles\\textures\\demo_gt3\\carbon.dds",
            }],
            has_carbon_layer=True,
        )
        self.assertIn("<USER_OVERRIDES>", ov_xml)
        self.assertIn('NAME="BODY"', ov_xml)
        self.assertIn('NAME="CARBON"', ov_xml)
        self.assertIn('BASELIVERY="Default"', ov_xml)


@unittest.skipUnless(HAS_NUMPY, "numpy required for mod_swap import")
class TestModSwapCrdStdlib(unittest.TestCase):
    def test_build_clone_crd_strips_drop_props(self):
        from ams2kit.kn5 import mod_swap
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
        <prop name="Name" data="Donor" />
        <prop name="DLC ID" data="999" />
        <prop name="Exhaust Position 1" data="0,0,1" />
        <prop name="XLASTID" data="100" />
        <prop name="Cockpit properties" data="donor_cockpit.bin" />
        <prop name="IMSA Cockpit properties" data="donor_cockpit.bin" />
    </data>
</Reflection>"""
        out = mod_swap._build_clone_crd(donor_crd, "NewCar", "New Car", "newcar", "NewCar_Cockpit.bin", 560)
        self.assertNotIn("DLC ID", out)
        self.assertNotIn("Exhaust Position 1", out)
        self.assertIn('name="IMSA Cockpit properties" data="NewCar_Cockpit.bin"', out)
        self.assertEqual(crd.crd_consistency(out), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
