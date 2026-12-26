"""Unit and end-to-end integration tests for the zero-Blender KN5 -> AMS 2 direct porting pipeline."""
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ams2kit import cockpit, donor, materials, pak_tool, textures
from ams2kit.kn5 import ac_data, kn5_build, kn5_classify, kn5_geometry, kn5_hud, kn5_read, kn5_vhf, mod_swap
from ams2kit.mesh import meb_read

KN5_SAMPLE_DIR = Path(r"c:\Users\Usuario\Desktop\analizar\KN5 assetto corsa")
AMS2_MODS_DIR = Path(r"c:\Users\Usuario\Desktop\analizar\mods AMS 2")


class TestCoreUpgrades(unittest.TestCase):
    def test_dxt1_dxt5_roundtrip(self):
        x = np.linspace(0, 255, 64, dtype=np.uint8)
        y = np.linspace(0, 255, 64, dtype=np.uint8)
        xx, yy = np.meshgrid(x, y)
        rgba = np.stack([xx, yy, 255 - xx, (xx // 2 + yy // 2).astype(np.uint8)], axis=-1)

        d1 = textures.dds_dxt1(rgba)
        d5 = textures.dds_dxt5(rgba)
        self.assertTrue(textures.is_ams2_dds(d1, require_mips=True))
        self.assertTrue(textures.is_ams2_dds(d5, require_mips=True))
        self.assertEqual(textures.dds_info(d1)["fourcc"], "DXT1")
        self.assertEqual(textures.dds_info(d5)["fourcc"], "DXT5")

        im1 = np.asarray(Image.open(io.BytesIO(d1)).convert("RGBA"))
        im5 = np.asarray(Image.open(io.BytesIO(d5)).convert("RGBA"))
        self.assertLess(np.abs(im1[..., :3].astype(float) - rgba[..., :3].astype(float)).mean(), 4.5)
        self.assertLess(np.abs(im5[..., 3].astype(float) - rgba[..., 3].astype(float)).mean(), 3.0)

    def test_mtx_xml_all_shaders(self):
        for sh in materials.MTX_SHADERS:
            xml = materials.build_mtx_xml("TEST_MAT", sh, {
                "diff": r"vehicles\textures\test\a_diff.dds",
                "spec": r"vehicles\textures\test\a_spec.dds",
                "norm": r"vehicles\textures\test\a_norm.dds",
                "glow": r"vehicles\textures\test\a_glow.dds",
            })
            root = ET.fromstring(xml)
            self.assertEqual(root.tag, "material")
            self.assertEqual(int(root.attrib["numparams"]), len(root.findall("shaderparam")))

    def test_vhf_surgical_patches(self):
        sample_vhf = '''<?xml version="1.0" encoding="utf-8"?>
<CAR Name="Test" ExporterVersion="Test">
    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="2" subobjects="1">
        <SPHERE Centre="0 0 0 1" Radius="2.0" />
        <MATRIX id="0" Offset="0 0 0" Orientation="0 0 0 1" Scale="1" />
        <MATRIX id="1" Offset="0.3 0.7 -0.3" Orientation="0 0 0 1" Scale="1" parent="0" />
        <NODE type="OBJECT" Name="TEST_STEERINGWHEEL_CPIT" MatrixNumber="1" instances="1" userflags="112">
            <RESOURCE Filename="vehicles\\test\\sw.meb" />
            <SPHERE Centre="0 0 0 1" Radius="0.2" />
        </NODE>
    </NODE>
</CAR>'''
        patched, n_add = kn5_vhf.vhf_append_objects(sample_vhf, [{
            "name": "TEST_BODY2_LODA",
            "filename": r"vehicles\test\test_body2_loda.meb",
            "sphere": [0.0, 0.5, 0.0, 1.5],
        }])
        self.assertEqual(n_add, 1)
        patched, n_sw = kn5_vhf.vhf_update_steering_matrix(patched, (-0.37, 0.77, -0.21), (-0.1, 0.0, 0.0, 0.995))
        self.assertEqual(n_sw, 1)
        root = ET.fromstring(patched)
        h = root.find("NODE")
        self.assertEqual(h.attrib["matrices"], "3")
        self.assertEqual(h.attrib["subobjects"], "2")

    @unittest.skipUnless(AMS2_MODS_DIR.is_dir(), "AMS2 reference mods not present")
    def test_meb_read_nonzero_flags_and_cockpit_eye(self):
        # Porsche 992 Road previously failed in stock meb_read because ibuf flags == 2
        meb_p = AMS2_MODS_DIR / r"Porsche 992 Road\vehicles\porsche_992_GTtouring\POR_911_GT3_BODY_CPIT.meb"
        if meb_p.exists():
            m = meb_read.load(str(meb_p))
            self.assertGreater(m.num_verts, 0)
        # Test cockpit.bin eye position read/write round-trip
        cb_p = AMS2_MODS_DIR / r"Porsche 992 GT3 Cup\vehicles\porsche_992_cup\porsche_992_cup_cockpit.bin"
        if cb_p.exists():
            raw = cb_p.read_bytes()
            mod = cockpit.retarget_cockpit_bin(raw, "porsche_992_cup", "test_car", eye_position=(-0.37, 1.05, 0.25))
            parsed = cockpit.parse(mod)
            eye = parsed.get_eye_position()
            self.assertAlmostEqual(eye[0], -0.37, places=4)
            self.assertAlmostEqual(eye[1], 1.05, places=4)
            self.assertAlmostEqual(eye[2], 0.25, places=4)

    def test_donor_driveline_case_and_fallback(self):
        sample_rg = (
            "RECORD RWD_GT3CUP_2 l_driveline\n"
            "\tname \"PORSCHE_991_CUP2\"\n"
            "\tcontents RWD_MODERN_SEQUENTIAL_2_FLEX_v3\n"
            "\tdl:minhz\t6000\n\n"
            "RECORD RWD_GT2_PANOZ l_driveline\n"
            "\tname \"Panoz_Esperante_GTLM\"\n"
            "\tcontents RWD_MODERN_SEQUENTIAL_GTPROTO_FLEX_FR\n"
        )
        # Case-insensitive lookup for mixed-case driveline.rg names
        rec1 = donor.driveline_record(sample_rg, "Panoz_Esperante_GTLM")
        self.assertIn("RWD_GT2_PANOZ", rec1)
        # Fallback when car["physics"] differs from driveline record name
        rec2 = donor._find_driveline_record(
            sample_rg, {"name": "porsche_991_cup2", "physics": "Porsche_991_GT3_2"}, log=lambda *a: None
        )
        self.assertIn("PORSCHE_991_CUP2", rec2)

    def test_pot_dds_and_txdetail_polarity(self):
        # Non-power-of-two image (e.g. 905x845 PLASTIC.dds) must be resized to POT (1024x1024)
        non_pot = np.full((100, 90, 4), [20, 20, 20, 255], dtype=np.uint8)
        d = textures.dds_dxt1(non_pot)
        info = textures.dds_info(d)
        self.assertTrue(textures._is_pot(info["width"]) and textures._is_pot(info["height"]))
        self.assertTrue(textures.is_ams2_dds(d, require_mips=True))

        # Kunos txDetail polarity: diff.A = 0 -> 100% txDetail tint applied!
        ao_white = np.full((16, 16, 4), [200, 200, 200, 0], dtype=np.uint8)
        det_dark = np.full((64, 64, 4), [30, 30, 30, 255], dtype=np.uint8)
        conv = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt5(ao_white),
            detail_bytes=textures.dds_dxt1(det_dark),
            props={"useDetail": (1.0, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "detailUVMultiplier": (4.0, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            bake_detail=True,
        )
        im = np.asarray(Image.open(io.BytesIO(conv["diff"])).convert("RGBA"))
        # Expect dark ~24 RGB, NOT bright ~200 RGB!
        self.assertLess(im[..., :3].mean(), 45.0)
        self.assertGreaterEqual(im.shape[0], 64)

    def test_verified_mtx_shader_signatures(self):
        # bodywork_carbon uses verified a155_carbon_mult800.mtx defines (ORANGE_PEEL+EXTRA_DIRT+USE_CRUMPLE_MAP+FLAT_CLEARCOAT),
        # while bodywork_plastic keeps 18-param matte plastic signature without ORANGE_PEEL/USE_CRUMPLE_MAP.
        carb = ET.fromstring(materials.build_mtx_xml("C", "bodywork_carbon", {}))
        c_defs = {d.attrib["name"] for d in carb.findall("define")}
        c_params = {p.attrib["name"] for p in carb.findall("shaderparam")}
        self.assertIn("USE_CRUMPLE_MAP", c_defs)
        self.assertIn("ORANGE_PEEL", c_defs)
        self.assertNotIn("raceCarPaint", c_params)
        self.assertIn("FLAT_CLEARCOAT", c_defs)
        self.assertIn("clearCoatColour", c_params)

        # vehicles_basic_alphatest must emit <alphatestparams> & VehicleBasic_AlphaTest technique
        at = ET.fromstring(materials.build_mtx_xml("A", "vehicles_basic_alphatest", {}))
        self.assertEqual(at.attrib["technique"], "VehicleBasic_AlphaTest")
        self.assertIsNotNone(at.find("alphatestparams"))

    def test_visual_defect_fixes_paint_shadow_carbon_white_lightglows(self):
        # 1. L8 ambient shadow format (DDPF_LUMINANCE=0x20000, 8bpp, 1 mip, 0 edges, 250 center)
        gray = np.zeros((128, 128), dtype=np.uint8)
        gray[40:88, 40:88] = 245
        l8 = textures.dds_l8(gray)
        info = textures.dds_info(l8)
        self.assertEqual(info["bpp"], 8)
        self.assertEqual(info["pf_flags"], 0x20000)
        self.assertEqual(info["mips"], 1)

        # 2. Bodywork2 paint: calibrated non-chrome Fresnel (~0.67) and non-255 spec alpha
        dummy_map = np.full((16, 16, 4), [126, 255, 126, 255], dtype=np.uint8)
        paint_diff = np.full((64, 64, 4), [180, 20, 20, 255], dtype=np.uint8)
        conv_p = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt1(paint_diff),
            maps_bytes=textures.dds_dxt5(dummy_map),
            props={"fresnelC": (0.0, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "fresnelMaxLevel": (0.2, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            ams_shader="bodywork2",
        )
        self.assertAlmostEqual(conv_p["params"]["fresnelFactor"], 0.67, places=2)
        sp_im = np.asarray(Image.open(io.BytesIO(conv_p["spec"])).convert("RGBA"))
        self.assertLess(sp_im[..., 3].mean(), 120.0)

        # 3. High-frequency detail (e.g. INT_Carbon mult=420): hardware UV tiling + AO map returned
        ao = np.full((64, 64, 4), [90, 90, 90, 0], dtype=np.uint8)
        carb = np.full((128, 128, 4), [24, 24, 24, 255], dtype=np.uint8)
        cnorm = np.full((64, 64, 4), [150, 150, 245, 255], dtype=np.uint8)
        conv_c = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt5(ao),
            detail_bytes=textures.dds_dxt1(carb),
            detail_norm_bytes=textures.dds_dxt1(cnorm),
            props={"useDetail": (1.0, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "detailUVMultiplier": (420.0, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            ams_shader="bodywork_carbon_cpit",
            bake_detail=True,
        )
        self.assertAlmostEqual(conv_c["uv_scale"], 420.0, places=1)
        self.assertIsNotNone(conv_c["ao_rgb"])
        self.assertTrue(conv_c["has_normal"])

        # 4. Low ksDiffuse/ksAmbient interior material (INT_Electronics 0.10) attenuated from 255 white -> dark grey
        white_img = np.full((32, 32, 4), [255, 255, 255, 255], dtype=np.uint8)
        conv_i = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt1(white_img),
            props={"ksDiffuse": (0.1, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "ksAmbient": (0.1, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            ams_shader="vehicles_basic",
        )
        im_i = np.asarray(Image.open(io.BytesIO(conv_i["diff"])).convert("RGBA"))
        self.assertLess(im_i[..., :3].mean(), 120.0)

        # 5. Lightglows billboard quads must have non-collapsed 4-corner POSITION0 & positive culling sphere
        lg = kn5_geometry.build_lightglows_meb(
            [{"pos_ams2": (0.6, 0.7, 2.0), "light_id": 5.0, "intensity": -3.0, "size": 0.16}],
            "test_lightglows_r_loda.meb", "TEST_LIGHTGLOWS_R_LODA", r"vehicles\test\flares.mtx",
            is_front=False, encrypt_pos=False,
        )
        self.assertGreater(lg.sphere[3], 0.1)
        pos = np.frombuffer(next(s for s in lg.streams if s.name == "POSITION0").raw, dtype="<f4").reshape(-1, 3)
        self.assertGreater(float(np.ptp(pos[:, 0])), 0.1)
        self.assertEqual(lg.ibufs[0].indices, (2, 3, 1, 1, 0, 2))

    def test_round2_visual_and_geometry_fixes(self):
        from ams2kit.kn5 import kn5_decimate

        # 1. Live mirror preset (1:1 generic_mirror.mtx) & exterior plastic preset (1:1 porsche_992_cup_plastic_black.mtx)
        mir = ET.fromstring(materials.build_mtx_xml("MIR", "mirror", {}, cull="EBFCT_NONE"))
        self.assertEqual(mir.attrib["technique"], "HUD")
        self.assertEqual(int(mir.attrib["numparams"]), 10)
        mp = {p.attrib["name"]: p.find("value").attrib["v"] for p in mir.findall("shaderparam")}
        self.assertEqual(mp["diffuseTexture"], r"Vehicles\Textures\COMMON_MIRROR.dds")

        pl = ET.fromstring(materials.build_mtx_xml("PL", "bodywork_plastic", {}))
        pl_defs = {d.attrib["name"] for d in pl.findall("define")}
        self.assertIn("vehicles_basic.fx", pl.attrib["shader"].lower())
        self.assertTrue({"USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL", "SPECULAR_CONSTANT"}.issubset(pl_defs))

        # 2. Repeating micro-pattern detail with detailUVMultiplier=0 or 1 still uses hardware tiling; colour atlas does NOT
        ao_zero = np.full((32, 32, 4), [90, 90, 90, 0], dtype=np.uint8)
        leather = np.full((64, 64, 4), [16, 16, 16, 255], dtype=np.uint8)
        dnorm = np.full((32, 32, 4), [140, 140, 245, 255], dtype=np.uint8)
        c_dash = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt5(ao_zero), detail_bytes=textures.dds_dxt1(leather),
            detail_norm_bytes=textures.dds_dxt1(dnorm),
            props={"useDetail": (1.0, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "detailUVMultiplier": (0.0, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            ams_shader="vehicles_basic", mat_name="INT_Dash", detail_name="leather2.dds",
        )
        self.assertGreaterEqual(c_dash["uv_scale"], 20.0)
        self.assertTrue(c_dash["has_normal"])
        self.assertGreaterEqual(np.asarray(Image.open(io.BytesIO(c_dash["diff"])).convert("RGBA"))[..., :3].mean(), 35.0)

        atlas = np.zeros((64, 64, 4), dtype=np.uint8)
        atlas[:, :32, :3] = [255, 20, 20]
        atlas[:, 32:, :3] = [20, 20, 255]
        atlas[..., 3] = 255
        c_atlas = textures.ac_maps_to_ams2(
            diff_bytes=textures.dds_dxt5(ao_zero), detail_bytes=textures.dds_dxt1(atlas),
            props={"useDetail": (1.0, (0, 0), (0, 0, 0), (0, 0, 0, 0)), "detailUVMultiplier": (1.0, (0, 0), (0, 0, 0), (0, 0, 0, 0))},
            ams_shader="vehicles_basic", mat_name="INT_Steer", detail_name="INT_Steer_Colour.dds",
        )
        self.assertEqual(c_atlas["uv_scale"], 1.0)

        # 3. Exhaust non-light white placeholder -> metallic steel; genuine WHITE stays white
        white16 = textures.dds_dxt1(np.full((16, 16, 4), [255, 255, 255, 255], dtype=np.uint8))
        c_ex = textures.ac_maps_to_ams2(diff_bytes=white16, ams_shader="vehicles_basic", is_light=False, mat_name="GREY")
        ex_luma = np.asarray(Image.open(io.BytesIO(c_ex["diff"])).convert("RGBA"))[..., :3].mean()
        self.assertTrue(95.0 <= ex_luma <= 150.0)
        self.assertAlmostEqual(c_ex["params"]["globalEMapFactor"], 0.58, places=2)
        c_wh = textures.ac_maps_to_ams2(diff_bytes=white16, ams_shader="vehicles_basic", is_light=False, mat_name="WHITE")
        self.assertGreater(np.asarray(Image.open(io.BytesIO(c_wh["diff"])).convert("RGBA"))[..., :3].mean(), 240.0)

        # 4. Glass calibration: empty GLASS.dds -> A~34, opaque dark headlight lens -> A<=96, interior glass clear
        zero_glass = textures.dds_dxt5(np.zeros((16, 16, 4), dtype=np.uint8))
        c_gl = textures.ac_maps_to_ams2(diff_bytes=zero_glass, ams_shader="glass", keep_alpha=True, mat_name="GLASS")
        self.assertEqual(c_gl["params"]["maxSpecPower"], 1024.0)
        self.assertEqual(c_gl["params"]["globalEMapFactor"], 1.0)
        self.assertGreaterEqual(np.asarray(Image.open(io.BytesIO(c_gl["diff"])).convert("RGBA"))[..., 3].mean(), 25.0)

        dark_lens = np.full((32, 32, 4), [0, 0, 0, 230], dtype=np.uint8)
        c_hl = textures.ac_maps_to_ams2(diff_bytes=textures.dds_dxt5(dark_lens), ams_shader="glass", keep_alpha=True, mat_name="FRONT_GLASS_LIGHTS")
        self.assertLessEqual(np.asarray(Image.open(io.BytesIO(c_hl["diff"])).convert("RGBA"))[..., 3].max(), 105)

        # 5. Octant-safe decimation never produces zero-length normals on double-sided thin panels
        pos = np.array([
            [0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0],
            [0, 0, 0.001], [0, 1, 0.001], [1, 0, 0.001], [1, 1, 0.001],
        ], dtype=np.float32)
        nrm = np.array([[0, 0, 1]] * 4 + [[0, 0, -1]] * 4, dtype=np.float32)
        uv = np.zeros((8, 2), dtype=np.float32)
        tris = np.array([[0, 1, 2], [1, 3, 2], [4, 5, 6], [6, 5, 7]], dtype=np.int64)
        tmat = np.zeros(4, dtype=np.int64)
        _, dn, _, dt, _, _ = kn5_decimate.decimate_arrays(pos, nrm, uv, tris, tmat, 0.5)
        self.assertGreater(len(dt), 0)
        self.assertGreater(float(np.linalg.norm(dn, axis=1).min()), 0.99)

        # 6. Brake disc stream layout matches vanilla AMS 2 (TEXCOORD0 float3 + TEXCOORD1 light_id/-0.6)
        disc_arrs = {
            "pos": np.array([[0, 0, 0], [0.18, 0, 0], [0, 0.18, 0]], dtype=np.float32),
            "nrm": np.array([[0, 0, 1]] * 3, dtype=np.float32),
            "uv_meb": np.array([[0, 0], [1, 0], [0, 1]], dtype=np.float32),
            "tris": np.array([[0, 1, 2]], dtype=np.int64),
            "tri_mat": np.array([0], dtype=np.int64),
            "mats": [r"vehicles\test\disc.mtx"],
        }
        dm = kn5_geometry.build_meb_from_arrays(disc_arrs, "test_disc_rr_loda.meb", "TEST_DISC_RR_LODA", role_kind="disc", corner="RR", encrypt_pos=False)
        smap = {(s.semantic, s.index): s.fmt for s in dm.streams}
        self.assertEqual(smap[(3, 0)], 2)
        self.assertEqual(smap[(3, 1)], 1)
        tc1 = np.frombuffer(dm.stream(3, 1).raw, dtype="<f4").reshape(-1, 2)
        self.assertAlmostEqual(float(tc1[0, 0]), 16.0, places=3)
        self.assertAlmostEqual(float(tc1[0, 1]), -0.6, places=3)

        # 7. AMS 2 light IDs: BRAKE=3/4, TAIL=5/6, RAIN=20 + redlight glow override on WHITE.dds
        self.assertEqual(kn5_geometry.DEFAULT_LIGHT_IDS["BRAKE_L"][0], 3.0)
        self.assertEqual(kn5_geometry.DEFAULT_LIGHT_IDS["BRAKE_R"][0], 4.0)
        self.assertEqual(kn5_geometry.DEFAULT_LIGHT_IDS["TAIL_L"][0], 5.0)
        self.assertEqual(kn5_geometry.DEFAULT_LIGHT_IDS["TAIL_R"][0], 6.0)
        self.assertEqual(kn5_geometry.DEFAULT_LIGHT_IDS["RAIN"][0], 20.0)
        c_rl = textures.ac_maps_to_ams2(
            diff_bytes=white16, ams_shader="vehicles_basic_lights", is_light=True,
            mat_name="GREY", force_glow_rgb=(255, 18, 12),
        )
        gl_arr = np.asarray(Image.open(io.BytesIO(c_rl["glow"])).convert("RGBA"))
        self.assertGreater(gl_arr[..., 0].mean(), 200.0)
        self.assertLess(gl_arr[..., 1].mean(), 40.0)
        self.assertLess(gl_arr[..., 2].mean(), 40.0)

    def test_cockpit_bin_non_minimal_padding(self):
        # Verify cockpit.parse() & retarget_cockpit_bin() handle community mods whose data pad byte
        # is non-minimal (e.g. 0x12 instead of 0x02, as in ruf_ctr_yellowbird_cockpit.bin).
        from ams2kit import game as game_mod
        g = game_mod.find_game()
        if not g:
            self.skipTest("AMS 2 installation not present")
        for rel in (
            r"Vehicles\porsche_992_cup\porsche_992_cup_cockpit.bin",
            r"Vehicles\ruf_ctr_yellowbird\ruf_ctr_yellowbird_cockpit.bin",
        ):
            p = g / rel
            if not p.is_file():
                continue
            raw = p.read_bytes()
            cb = cockpit.parse(raw)
            self.assertTrue(cb.get_string(cockpit.F_COCKPIT_VHF))
            self.assertIsNotNone(cb.get_eye_position())
            out = cockpit.retarget_cockpit_bin(
                raw, p.parent.name, "test_clone", "Test_Clone",
                vhf_name="Test_Clone_Cockpit.vhf", eye_position=(0.31, 1.02, 0.22),
            )
            cb2 = cockpit.parse(out)
            self.assertEqual(cb2.get_string(cockpit.F_COCKPIT_VHF), "Test_Clone_Cockpit.vhf")
            self.assertAlmostEqual(cb2.get_eye_position()[0], 0.31, places=4)

    @unittest.skipUnless(AMS2_MODS_DIR.is_dir(), "AMS2 reference mods not present")
    def test_mod_swap_inspect_and_vanilla_guard(self):
        p992 = AMS2_MODS_DIR / "Porsche 992 GT3 Cup"
        if p992.is_dir():
            info = mod_swap.inspect_mod(p992)
            self.assertEqual(len(info["cars"]), 1)
            self.assertTrue(info["cars"][0]["can_align_wheels"])
            self.assertTrue(info["cars"][0]["has_mod_tyres"])
        gte = AMS2_MODS_DIR / "GTE"
        if gte.is_dir():
            info_g = mod_swap.inspect_mod(gte)
            self.assertGreater(len(info_g["cars"]), 1)

    def test_installed_mods_replace_restore_and_clone_uninstall_sandbox(self):
        """Full sandbox test of Option 3 (replace + backup/restore AND clone + uninstall) without touching real AMS 2."""
        import shutil
        from ams2kit import crd as crd_mod, game as game_mod, physics as phys_mod
        real_g = game_mod.find_game()
        kn5_p = KN5_SAMPLE_DIR / "bmw_m3_e30.kn5"
        if not (real_g and (real_g / "UserData" / "Mods" / "Porsche_992_Cup").is_dir() and kn5_p.is_file()):
            self.skipTest("Installed Porsche_992_Cup mod or bmw_m3_e30.kn5 sample not present")

        with tempfile.TemporaryDirectory(prefix="ams2_opt3_") as tmp:
            fake = Path(tmp) / "FakeAMS2"
            (fake / "AMS2AVX.exe").parent.mkdir(parents=True, exist_ok=True)
            (fake / "AMS2AVX.exe").write_bytes(b"MZ")
            shutil.copytree(real_g / "UserData" / "Mods" / "Porsche_992_Cup", fake / "UserData" / "Mods" / "Porsche_992_Cup")
            shutil.copytree(real_g / "Vehicles" / "porsche_992_cup", fake / "Vehicles" / "porsche_992_cup")
            for sub in ("vehicles", "statistics", "suspension", "chassis"):
                src_sub = real_g / "Vehicles" / "physics" / sub
                dst_sub = fake / "Vehicles" / "physics" / sub
                dst_sub.mkdir(parents=True, exist_ok=True)
                for f in src_sub.glob("*992*"):
                    shutil.copy2(f, dst_sub / f.name)
            (fake / "Pakfiles" / "Vehicles").mkdir(parents=True, exist_ok=True)
            for bff in ("Porsche_992_cup.bff", "Porsche_992_cup_Cockpit.bff"):
                (fake / "Pakfiles" / "Vehicles" / bff).write_bytes(b"FAKEBFF")
            vi_src = real_g / "GUI" / "VehicleImages" / "vehicleimages_porsche_992_cup"
            if vi_src.is_dir():
                vi_dst = fake / "GUI" / "VehicleImages" / "vehicleimages_porsche_992_cup"
                vi_dst.mkdir(parents=True, exist_ok=True)
                for d in list(vi_src.glob("*.dds"))[:2]:
                    shutil.copy2(d, vi_dst / d.name)

            # 1. Vanilla root must be rejected by inspect_mod, subfolder auto-resolves to installed mod
            with self.assertRaises(mod_swap.ModSwapError):
                mod_swap.inspect_mod(fake)
            sub_info = mod_swap.inspect_mod(fake / "Vehicles" / "porsche_992_cup")
            self.assertEqual(sub_info["source_kind"], "installed")
            self.assertEqual(len(sub_info["cars"]), 1)

            orig_vhf_bytes = (fake / "Vehicles" / "porsche_992_cup" / "porsche_992_cup.vhf").read_bytes()
            orig_vdfm_bytes = (fake / "Vehicles" / "physics" / "vehicles" / "porsche_992_cup2.vdfm").read_bytes()

            # 2. Clone mode + uninstall_clone
            rep_c = mod_swap.swap_mod_3d(
                fake, kn5_p, target_mode="clone",
                car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                clone_name="BMW_E30_Test", clone_display="BMW M3 E30 Test",
                keep_mod_tyres=True, max_tex_dim=512, generate_lods=False, log=lambda *a: None,
            )
            self.assertEqual(rep_c["mode"], "clone")
            self.assertEqual(len(mod_swap.list_installed_mods(fake)["cars"]), 2)
            self.assertEqual((fake / "Vehicles" / "porsche_992_cup" / "porsche_992_cup.vhf").read_bytes(), orig_vhf_bytes)
            self.assertEqual(crd_mod.crd_consistency((fake / "Vehicles" / "bmw_e30_test" / "bmw_e30_test.crd").read_text(encoding="utf-8")), [])
            self.assertTrue(phys_mod.serial_layout_ok((fake / "Vehicles" / "physics" / "vehicles" / "bmw_e30_test.vdfm").read_bytes()))
            rcf_txt = (fake / "Vehicles" / "bmw_e30_test" / "bmw_e30_test.rcf").read_text(encoding="utf-8")
            self.assertIn("common_tire_diff.dds", rcf_txt)
            self.assertIn('INPUT NAME="TIRE"', rcf_txt)
            mod_swap.uninstall_clone("BMW_E30_Test", fake, log=lambda *a: None)
            self.assertEqual(len(mod_swap.list_installed_mods(fake)["cars"]), 1)
            self.assertFalse((fake / "Vehicles" / "bmw_e30_test").exists())
            self.assertFalse((fake / "Vehicles" / "Textures" / "bmw_e30_test").exists())

            # 3. Replace mode + restore_mod_3d
            rep_r = mod_swap.swap_mod_3d(
                fake, kn5_p, target_mode="replace",
                car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                max_tex_dim=512, generate_lods=False, log=lambda *a: None,
            )
            self.assertEqual(rep_r["mode"], "replace")
            self.assertTrue(rep_r["has_backup"])
            self.assertNotEqual((fake / "Vehicles" / "porsche_992_cup" / "porsche_992_cup.vhf").read_bytes(), orig_vhf_bytes)
            mod_swap.restore_mod_3d(fake, "Vehicles/porsche_992_cup", log=lambda *a: None)
            self.assertEqual((fake / "Vehicles" / "porsche_992_cup" / "porsche_992_cup.vhf").read_bytes(), orig_vhf_bytes)
            self.assertEqual((fake / "Vehicles" / "physics" / "vehicles" / "porsche_992_cup2.vdfm").read_bytes(), orig_vdfm_bytes)
            self.assertEqual(list((fake / "Vehicles" / "porsche_992_cup").glob("kn5_*")), [])
            self.assertEqual(list((fake / "Vehicles" / "Textures" / "porsche_992_cup").glob("kn5_*")), [])


@unittest.skipUnless(KN5_SAMPLE_DIR.is_dir(), "KN5 sample folder not present")
class TestRealKn5Suite(unittest.TestCase):
    def test_all_eight_kn5_encryption_detection(self):
        clean_expected = {
            "14_nismo_nissan_gtr.kn5", "Alfa_Romeo_155_V6.kn5", "bmw_m3_e30.kn5",
            "cim_2008_bmw_sauber.kn5", "ferrari_458_gt2.kn5", "ferrari_488_gte.kn5",
            "ven_porsche_911_cup_992_2.kn5",
        }
        encrypted_expected = {"bentley_continental_gt3_2018.kn5"}

        for fn in clean_expected:
            kf = kn5_read.parse_kn5(KN5_SAMPLE_DIR / fn, load_textures=False)
            self.assertFalse(kf.encryption["encrypted"], fn)
            self.assertEqual(kf.remaining_bytes, 0, fn)

        for fn in encrypted_expected:
            with self.assertRaises(kn5_read.Kn5EncryptedError):
                kn5_read.parse_kn5(KN5_SAMPLE_DIR / fn, load_textures=False)
            rep = kn5_read.inspect_kn5(KN5_SAMPLE_DIR / fn)
            self.assertTrue(rep["encrypted"])
            self.assertTrue(any("acd.checksum" in r for r in rep["encryption"]["reasons"]))

    def test_rhd_and_analog_gauge_classification(self):
        gtr = kn5_read.parse_kn5(KN5_SAMPLE_DIR / "14_nismo_nissan_gtr.kn5", load_textures=False)
        p_gtr = kn5_classify.classify_kn5(gtr)
        self.assertEqual(p_gtr.drive_side, "RHD")
        self.assertTrue(any(r.startswith("NEEDLE_") for r in p_gtr.by_role))

        e30 = kn5_read.parse_kn5(KN5_SAMPLE_DIR / "bmw_m3_e30.kn5", load_textures=False)
        p_e30 = kn5_classify.classify_kn5(e30)
        self.assertEqual(p_e30.drive_side, "LHD")
        self.assertIn("NEEDLE_TACH_CPIT", p_e30.by_role)
        self.assertIn("NEEDLE_SPEED_CPIT", p_e30.by_role)
        self.assertIn("LIGHTS", p_e30.by_role)

    def _verify_standalone_output(self, kn5_name: str, car_key: str, expect_split: bool = False):
        with tempfile.TemporaryDirectory(prefix="kn5_test_") as tmp:
            rep = kn5_build.convert_standalone(
                KN5_SAMPLE_DIR / kn5_name, tmp,
                car_name=car_key, compressed_dds=True, max_tex_dim=1024,
                encrypt_pos=True, generate_lods=True, log=lambda *a: None,
            )
            out = Path(tmp)
            veh = out / "Vehicles" / car_key
            # Verify VHF + Cockpit VHF + RCF XML validity
            ext_xml = ET.fromstring((veh / f"{car_key}.vhf").read_text(encoding="utf-8"))
            cpit_xml = ET.fromstring((veh / f"{car_key}_cockpit.vhf").read_text(encoding="utf-8"))
            ET.fromstring((veh / f"{car_key}.rcf").read_text(encoding="utf-8"))
            self.assertEqual(ext_xml.tag, "CAR")
            self.assertEqual(cpit_xml.tag, "CAR")

            # Verify EVERY generated .meb parses back cleanly with valid uint16 vertex count & bounds
            mebs = list(veh.glob("*.meb"))
            self.assertGreater(len(mebs), 10)
            for mp in mebs:
                m = meb_read.load(str(mp))
                self.assertLessEqual(m.num_verts, 65535, mp.name)
                probs, _ = meb_read.check(m)
                if "lightglows" not in mp.name.lower():
                    self.assertEqual(probs, [], f"{mp.name}: {probs}")

            # Verify EVERY generated .mtx parses as valid XML
            mtxs = list(veh.glob("*.mtx"))
            self.assertGreater(len(mtxs), 5)
            for mx in mtxs:
                ET.fromstring(mx.read_text(encoding="utf-8"))

            # Verify EVERY generated .dds has a valid DDS header
            ddss = list((out / "Vehicles").rglob("*.dds"))
            self.assertGreater(len(ddss), 5)
            for dp in ddss:
                self.assertTrue(textures.is_ams2_dds(dp.read_bytes()), dp.name)

            # Verify high-poly partitioning occurred when expected (>65k verts)
            if expect_split:
                body_or_int_parts = [m.name for m in mebs if ("body2" in m.name or "interior2" in m.name)]
                self.assertTrue(body_or_int_parts, f"expected auto-split parts for {kn5_name}")

            return rep

    def test_e2e_ferrari_488_gte(self):
        rep = self._verify_standalone_output("ferrari_488_gte.kn5", "ferrari_488_gte_kn5", expect_split=False)
        self.assertGreater(rep["meb_count"], 20)

    def test_e2e_porsche_992_cup_high_poly_split(self):
        # 728k triangles -> tests >65k vertex auto-partitioning across multiple .meb files
        rep = self._verify_standalone_output("ven_porsche_911_cup_992_2.kn5", "porsche_992_cup_kn5", expect_split=True)
        self.assertGreater(rep["meb_count"], 30)

    def test_e2e_bmw_m3_e30_analog_needles_and_lights(self):
        rep = self._verify_standalone_output("bmw_m3_e30.kn5", "bmw_m3_e30_kn5", expect_split=False)
        self.assertTrue(any("needle_tach_cpit.meb" in k for k in rep["mebs"]))
        self.assertTrue(any("lightglows_f_loda.meb" in k for k in rep["mebs"]))
        self.assertTrue(any("lightglows_r_loda.meb" in k for k in rep["mebs"]))

    @unittest.skipUnless(AMS2_MODS_DIR.is_dir(), "AMS2 reference mods not present")
    def test_e2e_ams2kit_donor_project_integration(self):
        """End-to-end test of build_for_project() against a real AMS 2 donor pak (zero Blender)."""
        from ams2kit import pak_tool, project as project_mod
        donor_src = AMS2_MODS_DIR / r"Porsche 992 GT3 Cup\vehicles\porsche_992_cup"
        if not donor_src.is_dir():
            self.skipTest("Porsche 992 GT3 Cup donor reference missing")

        with tempfile.TemporaryDirectory(prefix="kn5_proj_") as tmp:
            root = Path(tmp) / "Test_488"
            pr = project_mod.new_project(root, "Test_488", "porsche_992_cup", display_name="Ferrari 488 Test")
            (pr.donor_dir / "paks").mkdir(parents=True, exist_ok=True)

            # Pack real AMS 2 donor .meb + .vhf files into plain unencrypted donor .bff paks
            main_entries, cpit_entries = [], []
            for f in sorted(donor_src.glob("*.meb")):
                rel = f"vehicles\\porsche_992_cup\\{f.name.lower()}"
                ent = pak_tool.Entry.from_file(rel, f.read_bytes())
                if "_cpit" in f.name.lower():
                    cpit_entries.append(ent)
                else:
                    main_entries.append(ent)
            main_entries.append(pak_tool.Entry.from_file(
                r"vehicles\porsche_992_cup\porsche_992_cup.vhf",
                (donor_src / "porsche_992_cup.vhf").read_bytes(),
            ))
            cpit_entries.append(pak_tool.Entry.from_file(
                r"vehicles\porsche_992_cup\porsche_992_cup_cockpit.vhf",
                (donor_src / "porsche_992_cup_cockpit.vhf").read_bytes(),
            ))
            pak_tool.write_pak(pak_tool.Pak("porsche_992_cup", main_entries), pr.donor_dir / "paks" / "porsche_992_cup.bff")
            pak_tool.write_pak(pak_tool.Pak("porsche_992_cup_Cockpit", cpit_entries), pr.donor_dir / "paks" / "porsche_992_cup_Cockpit.bff")
            vdfm_src = AMS2_MODS_DIR / r"Porsche 992 GT3 Cup\vehicles\physics\vehicles\porsche_992_cup.vdfm"
            if vdfm_src.exists():
                vdfm_dst = pr.donor_dir / "files" / "vehicles" / "physics" / "vehicles" / "porsche_992_cup.vdfm"
                vdfm_dst.parent.mkdir(parents=True, exist_ok=True)
                vdfm_dst.write_bytes(vdfm_src.read_bytes())
            (pr.donor_dir / "donor.json").write_text(json.dumps({
                "key": "porsche_992_cup", "name": "porsche_992_cup",
                "physics_key": "porsche_992_cup",
                "folder": r"vehicles\porsche_992_cup",
                "pak": "porsche_992_cup.bff", "cockpit": "porsche_992_cup_Cockpit.bff",
            }), encoding="utf-8")

            # Run direct zero-Blender KN5 -> ams2kit project build on Ferrari 488 GTE
            res = kn5_build.build_for_project(
                pr, KN5_SAMPLE_DIR / "ferrari_488_gte.kn5",
                compressed_dds=True, max_tex_dim=512, apply_specs=True, log=lambda *a: None,
            )
            self.assertGreater(res["built_slots"], 10)
            self.assertGreater(res["assets"], 20)
            self.assertTrue((pr.build_dir / "meshes" / "pak_manifest.json").exists())
            self.assertTrue((pr.build_dir / "meshes" / "kn5_extras.json").exists())

            # Verify Specs auto-populated
            pr2 = project_mod.Project(root)
            self.assertGreater(pr2.cfg["chassis"]["wheelbase_m"], 2.0)
            self.assertTrue(pr2.cfg["chassis"]["tyre_size"])

            # Verify donor VHF + Cockpit VHF patch cleanly with overflow nodes & steering matrix
            extras = json.loads((pr.build_dir / "meshes" / "kn5_extras.json").read_text(encoding="utf-8"))
            ext_vhf = (donor_src / "porsche_992_cup.vhf").read_text(encoding="utf-8")
            ext_vhf, _ = kn5_vhf.vhf_append_objects(ext_vhf, extras["extra_ext_vhf_nodes"])
            ext_vhf, sk = kn5_vhf.vhf_update_steering_matrix(ext_vhf, extras["steer_pose_ams2"]["offset"], extras["steer_pose_ams2"]["quat"])
            self.assertGreaterEqual(sk, 1)
            ET.fromstring(ext_vhf)


class TestNewFeatures(unittest.TestCase):
    def test_live_shader_editor_updates_mtx_in_place(self):
        from ams2kit import materials as mats_mod
        from ams2kit.kn5 import mod_swap

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            car_dir = root / "Vehicles" / "test_car"
            car_dir.mkdir(parents=True)
            mtx1 = car_dir / "body_paint.mtx"
            mtx2 = car_dir / "dash_carbon.mtx"
            mtx1.write_text(
                mats_mod.build_mtx_xml("body_paint", "bodywork2", {"diffuse": r"vehicles\textures\test\body.dds"}),
                encoding="utf-8",
            )
            mtx2.write_text(
                mats_mod.build_mtx_xml("dash_carbon", "bodywork_plastic", {"diffuse": r"vehicles\textures\test\carbon.dds"}),
                encoding="utf-8",
            )

            listed = mod_swap.list_car_shaders(root, "Vehicles/test_car")
            self.assertEqual(len(listed["materials"]), 2)
            # Also resolve directly when picking car folder, mod root, or UserData/Mods/<mod> without car_dir_rel
            listed_direct = mod_swap.list_car_shaders(car_dir)
            self.assertEqual(len(listed_direct["materials"]), 2)
            listed_root = mod_swap.list_car_shaders(root)
            self.assertEqual(len(listed_root["materials"]), 2)
            by_file = {s["filename"]: s for s in listed["materials"]}
            self.assertEqual(by_file["body_paint.mtx"]["shader_key"], "bodywork2")

            res = mod_swap.update_car_shaders(
                root,
                "Vehicles/test_car",
                [{
                    "filename": "body_paint.mtx",
                    "shader_key": "glass",
                    "cull": "EBFCT_NONE",
                    "params": {"fresnelFactor": 0.42, "globalSpecularFactor": 0.75},
                }],
                log=lambda *_: None,
            )
            self.assertEqual(len(res["updated"]), 1)

            listed2 = mod_swap.list_car_shaders(root, "Vehicles/test_car")
            updated_body = next(s for s in listed2["materials"] if s["filename"] == "body_paint.mtx")
            self.assertEqual(updated_body["shader_key"], "glass")
            self.assertEqual(updated_body["cull"], "EBFCT_NONE")
            self.assertAlmostEqual(updated_body["params"]["fresnelFactor"], 0.42, places=3)
            self.assertAlmostEqual(updated_body["params"]["globalSpecularFactor"], 0.75, places=3)
            ET.fromstring(mtx1.read_text(encoding="utf-8"))

    def test_ac_exact_wheel_and_tyre_physics_alignment(self):
        from ams2kit import game, paks, physics as phys_mod, tyres as tyres_mod
        from ams2kit.kn5 import kn5_classify, mod_swap

        g = game.find_game()
        if not g:
            self.skipTest("AMS 2 not installed")
        pak_car = g / "Pakfiles" / "Vehicles" / "Porsche_996_GT3RSR.bff"
        pak_phys = g / "Pakfiles" / "PHYSICSPERSISTENT.bff"
        if not pak_car.is_file() or not pak_phys.is_file():
            self.skipTest("Porsche_996_GT3RSR.bff not present")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdf_p = root / "Vehicles" / "physics" / "suspension" / "test_car.sdfbin"
            vdfm_p = root / "Vehicles" / "physics" / "vehicles" / "test_car.vdfm"
            sdf_p.parent.mkdir(parents=True, exist_ok=True)
            vdfm_p.parent.mkdir(parents=True, exist_ok=True)

            with paks.PakReader(pak_car) as cp:
                sdf_entry = next(n for n in cp.paths if n.lower().endswith(".sdfbin"))
                sdf_p.write_bytes(cp.read(sdf_entry))
            with paks.PakReader(pak_phys) as pp:
                vdfm_entry = next(n for n in pp.paths if n.lower().endswith("porsche_996_gt3rsr.vdfm"))
                vdfm_p.write_bytes(pp.read(vdfm_entry))

            plan = kn5_classify.ClassificationPlan(
                assignments=[],
                by_role={},
                material_shaders={},
                wheel_centres_ac={},
                dimensions={"wheelbase_m": 2.51, "track_front_m": 1.54, "track_rear_m": 1.52},
                wheel_centres_ams2={
                    "FL": (-0.77, 0.34, 1.255),
                    "FR": (0.77, 0.34, 1.255),
                    "RL": (-0.76, 0.35, -1.255),
                    "RR": (0.76, 0.35, -1.255),
                },
                tyre_dims={
                    "FL": {"width_m": 0.305, "diameter_m": 0.680, "rim_diameter_in": 18.0},
                    "FR": {"width_m": 0.305, "diameter_m": 0.680, "rim_diameter_in": 18.0},
                    "RL": {"width_m": 0.325, "diameter_m": 0.700, "rim_diameter_in": 18.0},
                    "RR": {"width_m": 0.325, "diameter_m": 0.700, "rim_diameter_in": 18.0},
                },
            )

            res = mod_swap._align_mod_wheels(
                root,
                "Vehicles/physics/suspension/test_car.sdfbin",
                None,
                "Vehicles/physics/vehicles/test_car.vdfm",
                {"wheelbase_m": 2.90, "track_front_m": 1.80, "track_rear_m": 1.80},
                plan,
                log=lambda *_: None,
            )
            self.assertTrue(res["aligned"])

            sus2 = phys_mod.Suspension(sdf_p.read_bytes())
            tf2, tr2 = sus2.tracks
            self.assertAlmostEqual(sus2.wheelbase, 2.51, places=3)
            self.assertAlmostEqual(tf2, 1.54, places=3)
            self.assertAlmostEqual(tr2, 1.52, places=3)

            w2 = tyres_mod.read_vdfm_wheels(vdfm_p.read_bytes())
            self.assertAlmostEqual(w2["FL"]["width"], 0.305, places=3)
            self.assertAlmostEqual(w2["FL"]["diameter"], 0.680, places=3)
            self.assertAlmostEqual(w2["RL"]["width"], 0.325, places=3)
            self.assertAlmostEqual(w2["RL"]["diameter"], 0.700, places=3)
            self.assertAlmostEqual(w2["FL"]["pos"][0], -0.77, places=3)
            self.assertAlmostEqual(w2["FL"]["pos"][2], 1.255, places=3)

    def test_vanilla_car_rejects_replace_mode(self):
        from ams2kit import game
        from ams2kit.kn5 import mod_swap

        g = game.find_game()
        if not g:
            self.skipTest("AMS 2 not installed")
        cars = game.list_cars(g)
        if not cars:
            self.skipTest("No vanilla cars found")
        with tempfile.NamedTemporaryFile(suffix=".kn5") as tf:
            with self.assertRaises(mod_swap.ModSwapError):
                mod_swap.swap_mod_3d(
                    g, tf.name,
                    car_crd_rel=f"vanilla:{cars[0]['name']}",
                    target_mode="replace",
                )

    def test_vhf_lod_distances_and_driver_bab_reposition(self):
        import struct
        from ams2kit import game, paks
        from ams2kit.kn5 import kn5_vhf, mod_swap

        xml_1 = kn5_vhf.build_exterior_vhf("test", [{
            "name": "TEST_BODY_LOD0", "offset": (0, 0, 0), "quat": (0, 0, 0, 1),
            "lods": [{"name": "TEST_BODY_LODA", "filename": "a.meb", "sphere": (0, 0, 0, 1)}],
        }])
        self.assertIn('<CONTROL Distances="0 " />', xml_1)

        xml_2 = kn5_vhf.build_exterior_vhf("test", [{
            "name": "TEST_BODY_LOD0", "offset": (0, 0, 0), "quat": (0, 0, 0, 1),
            "lods": [
                {"name": "TEST_BODY_LODA", "filename": "a.meb", "sphere": (0, 0, 0, 1)},
                {"name": "TEST_BODY_LODB", "filename": "b.meb", "sphere": (0, 0, 0, 1)},
            ],
        }])
        self.assertIn('<CONTROL Distances="350 0 " />', xml_2)

        g = game.find_game()
        if g and (g / "Pakfiles" / "Vehicles" / "Formula_Classic_G1M1.bff").is_file():
            with paks.PakReader(g / "Pakfiles" / "Vehicles" / "Formula_Classic_G1M1.bff") as p:
                bab = p.read(r"animation\driver\formula_classic_g1m1\formula_classic_g1m1.bab")
            shifted = mod_swap._reposition_driver_bab(bab, (0.12, -0.15, 0.08))
            idx = shifted.find(b"translation_main")
            px, py, pz = struct.unpack_from("<3f", shifted, idx + 32)
            self.assertAlmostEqual(px, 0.12, places=4)
            self.assertAlmostEqual(py, -0.15, places=4)
            self.assertAlmostEqual(pz, 0.08, places=4)

    def test_multi_livery_ac_skins_and_rcf(self):
        from PIL import Image
        from ams2kit.kn5 import ac_data, kn5_vhf, mod_swap

        with tempfile.TemporaryDirectory() as td:
            ac_dir = Path(td) / "ac_car"
            s1 = ac_dir / "skins" / "01_red"
            s2 = ac_dir / "skins" / "02_blue"
            s3 = ac_dir / "skins" / "03_default"
            for d in (s1, s2, s3):
                d.mkdir(parents=True)
            Image.new("RGBA", (64, 64), (220, 20, 20, 255)).save(s1 / "PAINT.png")
            Image.new("RGB", (128, 72), (200, 30, 30)).save(s1 / "preview.jpg")
            (s1 / "ui_skin.json").write_text('{"skinname":"Red Works","number":"14"}', encoding="utf-8")
            Image.new("RGBA", (64, 64), (20, 40, 220, 255)).save(s2 / "PAINT.png")
            (s2 / "ui_skin.json").write_text('{"skinname":"Blue Team","number":"99"}', encoding="utf-8")
            Image.new("RGB", (128, 72), (90, 90, 90)).save(s3 / "preview.jpg")

            skins = ac_data.list_ac_skins(ac_dir, ["PAINT.dds"])
            self.assertEqual(len(skins), 3)
            self.assertEqual(skins[0]["display_name"], "#14 Red Works")
            self.assertIsNotNone(skins[0]["preview"])

            dds_b = mod_swap._build_livery_preview_dds(s1 / "preview.jpg")
            self.assertIsNotNone(dds_b)
            self.assertEqual(dds_b[:4], b"DDS ")

            liveries = [
                {"id": 51, "name": "#14 Red Works", "replaces": [(r"vehicles\textures\car\paint.dds", r"vehicles\textures\car\skins\liv51.dds")]},
                {"id": 52, "name": "#99 Blue Team", "replaces": [(r"vehicles\textures\car\paint.dds", r"vehicles\textures\car\skins\liv52.dds")]},
                {"id": 53, "name": "03_default", "replaces": []},
            ]
            rcf = kn5_vhf.build_rcf("car", "My Car", [{"diffuse": r"vehicles\textures\car\paint.dds"}], liveries=liveries)
            root = ET.fromstring(rcf)
            liv_input = root.find("./INPUTS/INPUT[@NAME='LIVERY']")
            self.assertEqual(liv_input.attrib["OPTIONS"], "3")
            names = [el.attrib for el in root.findall("./NAMES[@INPUT='LIVERY']/NAME")]
            self.assertEqual([(n["LIVERY"], n["NAME"]) for n in names], [("51", "#14 Red Works"), ("52", "#99 Blue Team"), ("53", "03_default")])
            conds = root.findall("./CONDITION")
            self.assertEqual(len(conds), 3)

    def test_export_clone_zip_packages_all_required_files(self):
        import zipfile
        from ams2kit.kn5 import mod_swap

        with tempfile.TemporaryDirectory() as td:
            g = Path(td)
            mod_name = "my_test_clone"
            key = "my_test_clone"
            # Minimal clone artifacts
            (g / "Vehicles" / key).mkdir(parents=True)
            (g / "Vehicles" / key / f"{key}.crd").write_text("<crd/>", encoding="utf-8")
            (g / "Vehicles" / key / f"{key}.vhf").write_text("<CAR/>", encoding="utf-8")
            (g / "Vehicles" / key / f"{key}.rcf").write_text(
                '<REPLACEMENT_SYSTEM><CONDITION LIVERY="51"><REPLACE TEXTURE="vehicles\\textures\\common_tire.dds" NEWTEXTURE="vehicles\\textures\\donor_tire.dds" /></CONDITION></REPLACEMENT_SYSTEM>',
                encoding="utf-8",
            )
            (g / "Vehicles" / "Textures" / key / "skins").mkdir(parents=True)
            (g / "Vehicles" / "Textures" / key / "body.dds").write_bytes(b"DDS ")
            (g / "Vehicles" / "Textures" / key / "skins" / "livery_51_body.dds").write_bytes(b"DDS ")
            (g / "Vehicles" / "Textures" / "donor_tire.dds").write_bytes(b"DDS ")
            (g / "Vehicles" / "physics" / "vehicles").mkdir(parents=True)
            (g / "Vehicles" / "physics" / "vehicles" / f"{key}.vdfm").write_bytes(b"VDFM")
            (g / "Pakfiles" / "Vehicles").mkdir(parents=True)
            (g / "Pakfiles" / "Vehicles" / f"{mod_name}.bff").write_bytes(b"PAK ")
            (g / "GUI" / "VehicleImages" / f"vehicleimages_{key}").mkdir(parents=True)
            (g / "GUI" / "VehicleImages" / f"vehicleimages_{key}" / f"{key}_livery_51.dds").write_bytes(b"DDS ")
            (g / "Animation" / "Driver" / key).mkdir(parents=True)
            (g / "Animation" / "Driver" / key / f"{key}.bab").write_bytes(b"BAB ")

            umod = g / "UserData" / "Mods" / mod_name
            umod.mkdir(parents=True)
            (umod / f"{mod_name}.xml").write_text("<Reflection/>", encoding="utf-8")
            (umod / "vehiclelist.lst").write_text(f"vehicles\\{key}\\{key}.crd\n", encoding="utf-8")
            (umod / "driveline.rg").write_text("RECORD X l_driveline\n", encoding="latin-1")
            (umod / "_kn5_clone.json").write_text(json.dumps({
                "mod_name": mod_name,
                "display_name": "My Test Clone",
                "created_files": [
                    f"Vehicles/physics/vehicles/{key}.vdfm",
                    f"Pakfiles/Vehicles/{mod_name}.bff",
                    f"Animation/Driver/{key}/{key}.bab",
                ],
                "created_dirs": [
                    f"Vehicles/{key}",
                    f"Vehicles/Textures/{key}",
                    f"GUI/VehicleImages/vehicleimages_{key}",
                    f"Animation/Driver/{key}",
                ],
            }), encoding="utf-8")

            out_zip = Path(td) / "out" / f"{mod_name}_AMS2CM.zip"
            res = mod_swap.export_clone_zip(mod_name, out_zip_path=out_zip, gamedir=g, log=lambda *_: None)
            self.assertTrue(out_zip.is_file())
            with zipfile.ZipFile(out_zip) as z:
                names = set(z.namelist())
            for req in (
                f"Vehicles/{key}/{key}.crd",
                f"Vehicles/{key}/{key}.vhf",
                f"Vehicles/Textures/{key}/body.dds",
                f"Vehicles/Textures/{key}/skins/livery_51_body.dds",
                "Vehicles/Textures/donor_tire.dds",
                f"Vehicles/physics/vehicles/{key}.vdfm",
                f"Pakfiles/Vehicles/{mod_name}.bff",
                f"GUI/VehicleImages/vehicleimages_{key}/{key}_livery_51.dds",
                f"Animation/Driver/{key}/{key}.bab",
                f"UserData/Mods/{mod_name}/{mod_name}.xml",
                f"UserData/Mods/{mod_name}/vehiclelist.lst",
                f"UserData/Mods/{mod_name}/driveline.rg",
            ):
                self.assertIn(req, names)
            self.assertEqual(res["file_count"], len(names))

    def test_discover_ac_lod_kn5s_patterns_and_e2e_real_lods(self):
        import shutil
        from unittest import mock
        from ams2kit import game
        from ams2kit.kn5 import ac_data, kn5_decimate, kn5_read, mod_swap

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for sub, files in (
                ("m3", ["car.kn5", "car_LOD_B.kn5", "car_LOD_C.kn5", "car_LOD_D.kn5", "collider.kn5"]),
                ("short", ["ab.kn5", "ab_B.kn5", "ab_C.kn5", "collider.kn5"]),
                ("num", ["m1.kn5", "m1_LOD_1.kn5", "m1_LOD_2.kn5"]),
                ("gra", ["m3_grA.kn5", "m3_grB.kn5", "m3_grC.kn5", "collider.kn5"]),
            ):
                d = root / sub
                d.mkdir(parents=True)
                for fn in files:
                    (d / fn).write_bytes(b"sc6969")
            self.assertEqual([x["tag"] for x in ac_data.discover_ac_lod_kn5s(root / "m3" / "car.kn5")], ["lodb", "lodc", "lodd"])
            self.assertEqual([x["name"] for x in ac_data.discover_ac_lod_kn5s(root / "short" / "ab.kn5")], ["ab_B.kn5", "ab_C.kn5"])
            self.assertEqual([x["name"] for x in ac_data.discover_ac_lod_kn5s(root / "num" / "m1.kn5")], ["m1_LOD_1.kn5", "m1_LOD_2.kn5"])
            self.assertEqual([x["name"] for x in ac_data.discover_ac_lod_kn5s(root / "gra" / "m3_grA.kn5")], ["m3_grB.kn5", "m3_grC.kn5"])

        # Real AC car with LOD B/C/D (e.g. bmw_m3_e30 or abarth500) -> verify LODA/B/C/D emitted without decimation
        ac_cars = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars")
        sample = next((ac_cars / n for n in ("bmw_m3_e30", "abarth500") if (ac_cars / n / f"{n}.kn5").is_file()), None)
        g_real = game.find_game()
        if sample is not None and g_real and (g_real / "Vehicles" / "porsche_992_cup").is_dir():
            kn5_p = sample / f"{sample.name}.kn5"
            info = kn5_read.inspect_kn5(kn5_p, sample)
            self.assertEqual([x["tag"] for x in info["ac_lods"]], ["lodb", "lodc", "lodd"])
            with tempfile.TemporaryDirectory() as td:
                sg = Path(td) / "ams2"
                (sg / "Pakfiles" / "Vehicles").mkdir(parents=True)
                for pf in ("PHYSICSPERSISTENT.bff", "BOOTFLOW.bff"):
                    (sg / "Pakfiles" / pf).write_bytes(b"PAK ")
                shutil.copytree(g_real / "Vehicles" / "porsche_992_cup", sg / "Vehicles" / "porsche_992_cup")
                shutil.copytree(g_real / "UserData" / "Mods" / "Porsche_992_Cup", sg / "UserData" / "Mods" / "Porsche_992_Cup")
                for sub in ("chassis", "suspension", "vehicles", "statistics"):
                    (sg / "Vehicles" / "physics" / sub).mkdir(parents=True, exist_ok=True)
                    for f in (g_real / "Vehicles" / "physics" / sub).glob("*porsche_992_cup*"):
                        shutil.copy2(f, sg / "Vehicles" / "physics" / sub / f.name)
                for pbf in (g_real / "Pakfiles" / "Vehicles").glob("*porsche_992_cup*"):
                    shutil.copy2(pbf, sg / "Pakfiles" / "Vehicles" / pbf.name)
                with mock.patch.object(kn5_decimate, "decimate_arrays", wraps=kn5_decimate.decimate_arrays) as dec_spy:
                    res = mod_swap.swap_mod_3d(
                        sg, kn5_p, target_mode="clone",
                        car_crd_rel="vehicles/porsche_992_cup/porsche_992_cup.crd",
                        clone_name="ac_lod_test", clone_display="AC LOD Test",
                        ac_dir=sample, max_tex_dim=1024, compressed_dds=True,
                        generate_lods=True, log=lambda *_: None,
                    )
                    self.assertEqual(dec_spy.call_count, 0, "Should NOT decimate when real AC LOD .kn5s exist")
                self.assertEqual(res["ac_lods_used"], ["lodb", "lodc", "lodd"])
                vhf_txt = (sg / "Vehicles" / "ac_lod_test" / "ac_lod_test.vhf").read_text(encoding="utf-8")
                root_xml = ET.fromstring(vhf_txt)
                body_node = next(n for n in root_xml.find("NODE").findall("NODE") if "BODY_LOD" in n.attrib.get("Name", ""))
                lod_names = [ch.attrib.get("Name", "") for ch in body_node.findall("NODE")]
                self.assertTrue(any(n.endswith("_LODA") for n in lod_names))
                self.assertTrue(any(n.endswith("_LODB") for n in lod_names))
                self.assertTrue(any(n.endswith("_LODC") for n in lod_names))
                self.assertTrue(any(n.endswith("_LODD") for n in lod_names))

    def test_ac_centrale_decrypt_trailer_and_dx10_decoders(self):
        from ams2kit import dds_dx10
        from ams2kit.kn5 import kn5_read

        # 1. Clean AC_CENTRALE_DECRYPT watermark with real textures/geometry must NOT trigger Kn5EncryptedError
        real_tex = [kn5_read.Kn5Texture("a.dds", 1, b"X" * 2048)] * 4
        clean_nodes = [kn5_read.Kn5Node(
            index=0, parent=None, depth=0, node_class=2, name="BODY", active=True,
            pos=np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32),
            nrm=np.array([[0, 0, 1], [0, 0, 1], [0, 0, 1]], dtype=np.float32),
            indices=np.array([0, 1, 2], dtype=np.uint16),
        )]
        enc_ok = kn5_read._check_encryption(real_tex, clean_nodes, 19, b"AC_CENTRALE_DECRYPT")
        self.assertFalse(enc_ok["encrypted"])
        self.assertEqual(enc_ok["reasons"], [])

        # Real CSP encryption indicators must still raise/flag encrypted
        enc_chk = kn5_read._check_encryption(real_tex, clean_nodes, 32, b"acd.checksum\x00")
        self.assertTrue(enc_chk["encrypted"])
        enc_big = kn5_read._check_encryption(real_tex, clean_nodes, 256, b"AC_CENTRALE_DECRYPT")
        self.assertTrue(enc_big["encrypted"])

        # 2. BC7 Mode 6 synthetic solid color block -> (R=173, G=85, B=255, A=255)
        # Mode 6 = 0b1000000 (bit 6 = 1): ep0=ep1= (86,42,127,127) with P0=P1=1 -> unq = 173, 85, 255, 255
        val = (1 << 6)  # mode bits: 6 zeros then 1
        pos = 7
        for comp in (86, 86, 42, 42, 127, 127, 127, 127):
            val |= (comp << pos)
            pos += 7
        val |= (1 << pos) | (1 << (pos + 1))  # P0=1, P1=1
        blk = int(val).to_bytes(16, "little")
        out_bc7 = dds_dx10.decode_bc7(blk, 4, 4)
        self.assertEqual(out_bc7.shape, (4, 4, 4))
        self.assertTrue(np.all(out_bc7[..., 0] == 173))
        self.assertTrue(np.all(out_bc7[..., 1] == 85))
        self.assertTrue(np.all(out_bc7[..., 2] == 255))
        self.assertTrue(np.all(out_bc7[..., 3] == 255))

        # 3. BC5 normal map (nx=128, ny=128 -> nz ~ +1.0 -> B=255)
        bc5_blk = bytes([128, 128, 0, 0, 0, 0, 0, 0, 128, 128, 0, 0, 0, 0, 0, 0])
        out_bc5 = dds_dx10.decode_bc5(bc5_blk, 4, 4)
        self.assertTrue(np.all(out_bc5[..., 0] == 128))
        self.assertTrue(np.all(out_bc5[..., 1] == 128))
        self.assertTrue(np.all(out_bc5[..., 2] == 255))

    def test_decrypted_kn5_samples_inspect_and_sandbox_swap(self):
        import shutil
        from ams2kit import game
        from ams2kit.kn5 import kn5_classify, kn5_read, mod_swap

        dec_dir = Path(r"c:\Users\Usuario\Desktop\analizar\kn5 desencriptados")
        if not dec_dir.is_dir():
            self.skipTest("Decrypted KN5 test samples not present")
        kn5s = sorted(dec_dir.glob("*.kn5"))
        self.assertGreaterEqual(len(kn5s), 3)

        for kp in kn5s:
            info = kn5_read.inspect_kn5(kp)
            self.assertFalse(info["encrypted"], f"{kp.name} flagged encrypted: {info}")
            self.assertGreater(info["meshes"], 50)
            self.assertGreater(info["textures"], 20)
            self.assertGreater(info["total_tris"], 100000)

            parsed = kn5_read.parse_kn5(kp)
            for t in parsed.textures:
                arr = textures.decode_image_bytes(t.data)
                self.assertIsNotNone(arr, f"Failed to decode texture {t.name} in {kp.name}")

            plan = kn5_classify.classify_kn5(parsed)
            if "bentley" in kp.name.lower():
                self.assertAlmostEqual(plan.ground_y_offset, 0.0, places=4)
                light_nodes = {a.node_name for a in plan.by_role.get("LIGHTS", [])}
                self.assertNotIn("EXT_Exhaust_Emissive", light_nodes)
                self.assertNotIn("EXT_Headlight_Cover", light_nodes)
            if "ferrari" in kp.name.lower():
                self.assertAlmostEqual(plan.ground_y_offset, 0.0334, delta=0.005)
            if "stockcar2025" in kp.name.lower():
                self.assertGreater(len(plan.by_role.get("INTERIOR_CPIT", [])), 10)
                self.assertGreater(len(plan.by_role.get("DISPLAY_CPIT", [])), 0)
                self.assertAlmostEqual(plan.ground_y_offset, 0.1497, delta=0.003)
                self.assertGreater(plan.wheel_centres_ams2["FL"][1], 0.355)

        g_real = game.find_game()
        if g_real and (g_real / "Vehicles" / "porsche_992_cup").is_dir():
            for kp in kn5s:
                with tempfile.TemporaryDirectory() as td:
                    sg = Path(td) / "ams2"
                    (sg / "Pakfiles" / "Vehicles").mkdir(parents=True)
                    for pf in ("PHYSICSPERSISTENT.bff", "BOOTFLOW.bff"):
                        (sg / "Pakfiles" / pf).write_bytes(b"PAK ")
                    shutil.copytree(g_real / "Vehicles" / "porsche_992_cup", sg / "Vehicles" / "porsche_992_cup")
                    shutil.copytree(g_real / "UserData" / "Mods" / "Porsche_992_Cup", sg / "UserData" / "Mods" / "Porsche_992_Cup")
                    for sub in ("chassis", "suspension", "vehicles", "statistics"):
                        (sg / "Vehicles" / "physics" / sub).mkdir(parents=True, exist_ok=True)
                        for f in (g_real / "Vehicles" / "physics" / sub).glob("*porsche_992_cup*"):
                            shutil.copy2(f, sg / "Vehicles" / "physics" / sub / f.name)
                    for pbf in (g_real / "Pakfiles" / "Vehicles").glob("*porsche_992_cup*"):
                        shutil.copy2(pbf, sg / "Pakfiles" / "Vehicles" / pbf.name)

                    ck = kp.stem.lower()[:16]
                    res = mod_swap.swap_mod_3d(
                        sg, kp, target_mode="clone",
                        car_crd_rel="vehicles/porsche_992_cup/porsche_992_cup.crd",
                        clone_name=ck, clone_display=f"Test {ck}",
                        max_tex_dim=1024, compressed_dds=True,
                        generate_lods=False, log=lambda *_: None,
                    )
                    self.assertTrue((sg / res["vhf_written"]).is_file())
                    self.assertTrue((sg / res["cockpit_vhf_written"]).is_file())
                    self.assertGreater(res["dds_count"], 10)
                    self.assertGreater(res["mtx_count"], 10)
                    self.assertGreater(res["meb_count"], 10)
                    if "stockcar2025" in kp.name.lower():
                        from ams2kit import tyres as tyres_mod
                        vdfm_w = tyres_mod.read_vdfm_wheels((sg / "Vehicles" / "physics" / "vehicles" / f"{ck}.vdfm").read_bytes())
                        self.assertGreater(vdfm_w["FL"]["pos"][1], 0.355)
                        self.assertAlmostEqual(vdfm_w["FL"]["pos"][1], vdfm_w["FL"]["diameter"] * 0.5, delta=0.005)
                        body_mebs = sorted((sg / "Vehicles" / ck).glob("*_body*_loda.meb"))
                        self.assertTrue(body_mebs)
                        min_body_y = min(
                            float(np.asarray(meb_read.parse(bp.read_bytes(), bp.name).decoded(0), dtype=np.float32)[:, 1].min())
                            for bp in body_mebs
                        )
                        self.assertGreater(min_body_y, 0.08)

    def test_vertical_ground_normalization_and_idempotency(self):
        from ams2kit.kn5 import kn5_read, kn5_classify

        def _make_synth_car(fl_bot, rl_bot, body_min=None):
            rad = 0.36
            fy = fl_bot + rad
            ry = rl_bot + rad
            if body_min is None:
                body_min = fl_bot + 0.095
            texs = [kn5_read.Kn5Texture("t.dds", 1, b"X" * 2048)]
            mats = [
                kn5_read.Kn5Material(0, "BodyPaint", "ksPerPixelMultiMap", 0, 0, 0, {}, []),
                kn5_read.Kn5Material(1, "TyreMat", "ksTyres", 0, 0, 0, {}, []),
            ]
            nodes = [
                kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True, children=[1, 2, 3, 4, 5, 6]),
            ]
            def _tri(idx, parent, name, mid, y_lo, y_hi):
                n = kn5_read.Kn5Node(
                    idx, parent, 1, 2, name, True, mat_id=mid,
                    pos=np.array([[0.0, y_lo, 0.0], [0.2, y_lo, 0.1], [0.0, y_hi, 0.2]], dtype=np.float32),
                    nrm=np.array([[0.0, 1.0, 0.0]] * 3, dtype=np.float32),
                    uv=np.zeros((3, 2), dtype=np.float32),
                    indices=np.array([0, 1, 2], dtype=np.uint16),
                )
                return n
            nodes.append(_tri(1, 0, "BODY_MESH", 0, body_min, body_min + 1.2))
            for i, (wname, cy) in enumerate((("WHEEL_LF", fy), ("WHEEL_RF", fy), ("WHEEL_LR", ry), ("WHEEL_RR", ry)), start=2):
                wm = np.eye(4, dtype=np.float64)
                wm[3, :3] = [0.8 if "L" in wname else -0.8, cy, 1.4 if "F" in wname else -1.4]
                wd = kn5_read.Kn5Node(len(nodes), 0, 1, 1, wname, True, children=[len(nodes) + 1], local_matrix=wm.copy(), world_matrix=wm.copy())
                tn = kn5_read.Kn5Node(
                    len(nodes) + 1, len(nodes), 2, 2, f"TYRE_{i}", True, mat_id=1,
                    pos=np.array([[0.0, -rad, 0.0], [0.1, 0.0, rad], [0.0, rad, 0.0]], dtype=np.float32),
                    nrm=np.array([[1.0, 0.0, 0.0]] * 3, dtype=np.float32),
                    uv=np.zeros((3, 2), dtype=np.float32),
                    indices=np.array([0, 1, 2], dtype=np.uint16),
                    world_matrix=wm.copy(),
                )
                nodes.extend([wd, tn])
            sm = np.eye(4, dtype=np.float64)
            sm[3, :3] = [0.39, 0.59, -0.15]
            nodes.append(kn5_read.Kn5Node(len(nodes), 0, 1, 1, "STEER_HR", True, local_matrix=sm.copy(), world_matrix=sm.copy()))
            return kn5_read.Kn5File(Path("synth.kn5"), 6, None, texs, {}, mats, nodes, 0, b"", {"encrypted": False, "reasons": []})

        # 1. Sunken car (-0.15m): lifted +0.15m cleanly AND idempotent on re-classify + shifts eye_ac
        kf_sunk = _make_synth_car(-0.15, -0.15)
        acd = {"lights": {}, "analog_gauges": {}, "specs": {"eye_ac": [0.39, 0.98, -0.53]}}
        p1 = kn5_classify.classify_kn5(kf_sunk, ac_data=acd)
        self.assertAlmostEqual(p1.ground_y_offset, 0.15, places=4)
        self.assertAlmostEqual(p1.wheel_centres_ams2["FL"][1], 0.51 - 0.15, places=4)  # 0.21 + 0.15 = 0.36
        self.assertAlmostEqual(p1.eye_ams2[1], 1.13, places=3)  # 0.98 + 0.15
        self.assertAlmostEqual(float(p1.steer_pivot_ac[3, 1]), 0.74, places=4)
        p2 = kn5_classify.classify_kn5(kf_sunk, ac_data=acd)
        self.assertAlmostEqual(p2.ground_y_offset, 0.15, places=4)
        self.assertAlmostEqual(p2.wheel_centres_ams2["FL"][1], 0.36, places=4)

        # 2. Floating car (+0.055m): lowered -0.055m cleanly
        kf_flt = _make_synth_car(+0.055, +0.055)
        p_flt = kn5_classify.classify_kn5(kf_flt)
        self.assertAlmostEqual(p_flt.ground_y_offset, -0.055, places=4)
        self.assertAlmostEqual(p_flt.wheel_centres_ams2["FL"][1], 0.36, places=4)

        # 3. Normal / staggered cars (front at ground, rear slightly sunk): left untouched (0.0m)
        self.assertAlmostEqual(kn5_classify.classify_kn5(_make_synth_car(-0.004, -0.004)).ground_y_offset, 0.0, places=5)
        self.assertAlmostEqual(kn5_classify.classify_kn5(_make_synth_car(+0.002, -0.036)).ground_y_offset, 0.0, places=5)

        # 4. Verify real AC sunken/floating cars if AC install is present
        ac_cars = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars")
        for car_dir_name in ("stockcar_tracker_2026", "mclaren_mp412c"):
            dpath = ac_cars / car_dir_name
            kn5s = sorted(p for p in dpath.glob("*.kn5") if "lod" not in p.stem.lower() and "collider" not in p.stem.lower()) if dpath.is_dir() else []
            if kn5s:
                rk = kn5_read.parse_kn5(kn5s[0], load_textures=False)
                rp = kn5_classify.classify_kn5(rk)
                tpts = np.concatenate([rk.world_positions(rk.nodes[a.node_idx]) for a in rp.by_role["TYRE_FL"]], axis=0)
                self.assertAlmostEqual(float(tpts[:, 1].min()), 0.0, delta=0.005)

    def test_elms2025_quality_upgrades(self):
        from ams2kit.kn5 import kn5_classify, kn5_materials, kn5_read

        # 1. All new shader presets & ELMS-calibrated XML signatures
        bw = ET.fromstring(materials.build_mtx_xml("BODY_PAINT", "bodywork2", {}))
        bw_p = {p.attrib["name"]: p.find("value").attrib["v"] for p in bw.findall("shaderparam")}
        self.assertEqual(bw_p["raceCarPaint"], "true")

        bw_met = ET.fromstring(materials.build_mtx_xml("BODY_MET", "bodywork2", {}, params={"metallic": True}))
        bw_met_d = {d.attrib["name"] for d in bw_met.findall("define")}
        bw_met_p = {p.attrib["name"] for p in bw_met.findall("shaderparam")}
        self.assertTrue({"METALLIC", "USE_VINYLS"}.issubset(bw_met_d))
        self.assertIn("metallicColour", bw_met_p)

        carb_ext = ET.fromstring(materials.build_mtx_xml("EXT_CARBON", "bodywork_carbon", {}))
        ce_defs = {d.attrib["name"] for d in carb_ext.findall("define")}
        self.assertTrue({"ORANGE_PEEL", "EXTRA_DIRT", "FLAT_CLEARCOAT", "USE_CRUMPLE_MAP"}.issubset(ce_defs))

        carb_cpit = ET.fromstring(materials.build_mtx_xml("CPIT_CARBON", "bodywork_carbon_cpit", {}))
        self.assertIn("MATTE", {d.attrib["name"] for d in carb_cpit.findall("define")})

        alc = ET.fromstring(materials.build_mtx_xml("ALC", "vehicles_basic_alcantara", {}))
        self.assertTrue({"ALCANTARA", "SPECULAR_CONSTANT"}.issubset({d.attrib["name"] for d in alc.findall("define")}))

        pla = ET.fromstring(materials.build_mtx_xml("PLA", "vehicles_basic_plastic", {}))
        pla_p = {p.attrib["name"]: p.find("value").attrib["v"] for p in pla.findall("shaderparam")}
        self.assertAlmostEqual(float(pla_p["specularConstantAlpha"]), 0.2, places=2)

        chr_xml = ET.fromstring(materials.build_mtx_xml("CHR", "vehicles_basic_chrome", {}))
        chr_p = {p.attrib["name"]: p.find("value").attrib["v"] for p in chr_xml.findall("shaderparam")}
        self.assertEqual(chr_p["maxSpecPower"], "512")
        self.assertEqual(chr_p["specularConstantAlpha"], "1")

        gl_mtx = ET.fromstring(materials.build_mtx_xml("GL", "glass", {}))
        self.assertEqual(gl_mtx.attrib["technique"], "Glass")
        self.assertEqual(int(gl_mtx.attrib["numparams"]), 10)
        self.assertEqual({d.attrib["name"] for d in gl_mtx.findall("define")}, {"SPECULAR_MAPPING", "RAIN_SUPPORT"})

        ws = ET.fromstring(materials.build_mtx_xml("WS", "glass_windscreen", {}))
        self.assertEqual(ws.attrib["technique"], "Glass_Windscreen")
        self.assertEqual(int(ws.attrib["numparams"]), len(ws.findall("shaderparam")))
        self.assertTrue({"REFLECTION_MAPPING", "ALLOW_VINYLS", "USE_VINYLS_BACKSIDE", "RAIN_SUPPORT", "RAINSTREAK_SUPPORT", "GECKO_CRACKS"}.issubset({d.attrib["name"] for d in ws.findall("define")}))

        wh = ET.fromstring(materials.build_mtx_xml("WH", "wheels", {}))
        self.assertIn("DIRT_MAPPING", {d.attrib["name"] for d in wh.findall("define")})

        # 2. Classification of Alcantara, Chrome/Exhaust, Interior Plastic, and reverted Glass
        m_alc = kn5_read.Kn5Material(0, "INT_Alcantara_Trim", "ksPerPixel", 0, 0, 0, {}, [])
        m_int_pl = kn5_read.Kn5Material(1, "INT_Dash_Plastic", "ksPerPixel", 0, 0, 0, {}, [])
        m_chr = kn5_read.Kn5Material(2, "EXT_Exhaust_Pipe", "ksPerPixel", 0, 0, 0, {}, [])
        m_ws = kn5_read.Kn5Material(3, "EXT_Windscreen", "ksWindscreen", 1, 0, 0, {}, [])
        m_sg = kn5_read.Kn5Material(4, "EXT_Side_Glass", "ksPerPixel", 1, 0, 0, {}, [])
        self.assertEqual(kn5_classify._choose_ams2_shader(m_alc, "INTERIOR_CPIT", ""), "vehicles_basic_alcantara")
        self.assertEqual(kn5_classify._choose_ams2_shader(m_int_pl, "INTERIOR_CPIT", ""), "dash_plastic")
        self.assertIn(kn5_classify._choose_ams2_shader(m_chr, "BODY", ""), ("mechanical_exhaust", "vehicles_basic_chrome"))
        self.assertEqual(kn5_classify._choose_ams2_shader(m_ws, "WINDOWS_LODA", ""), "glass")
        self.assertEqual(kn5_classify._choose_ams2_shader(m_ws, "WINDOWS_CPIT", ""), "glass")
        self.assertEqual(kn5_classify._choose_ams2_shader(m_sg, "WINDOWS_LODA", ""), "glass")

        # 3. Rim/disc blur_spec generation + brake disc thermal glow + glass premultiplication
        rim_tex = np.full((64, 64, 4), [90, 90, 95, 255], dtype=np.uint8)
        rim_tex[:, 28:36, :3] = 200
        rim_maps = np.full((64, 64, 4), [60, 40, 20, 255], dtype=np.uint8)
        rim_maps[:, 28:36, :3] = [210, 180, 160]
        disc_tex = np.full((64, 64, 4), [30, 30, 32, 255], dtype=np.uint8)
        yy, xx = np.mgrid[0:64, 0:64].astype(np.float32) - 31.5
        rr = np.sqrt(xx * xx + yy * yy)
        disc_tex[(rr > 14) & (rr < 28), :3] = [120, 120, 125]
        tex_objs = [
            kn5_read.Kn5Texture("rim.dds", 1, textures.dds_dxt1(rim_tex)),
            kn5_read.Kn5Texture("disc.dds", 1, textures.dds_dxt1(disc_tex)),
            kn5_read.Kn5Texture("rim_maps.dds", 1, textures.dds_dxt1(rim_maps)),
        ]
        m_rim = kn5_read.Kn5Material(
            0, "Rim_Mat", "ksPerPixelMultiMap", 0, 0, 0, {},
            [("txDiffuse", 0, "rim.dds"), ("txMaps", 1, "rim_maps.dds")],
        )
        m_disc = kn5_read.Kn5Material(1, "Brake_Disc", "ksPerPixelMultiMap", 0, 0, 0, {}, [("txDiffuse", 0, "disc.dds")])

        def _make_quad(idx, parent, name, mid, y_lo, y_hi, ny=1.0):
            return kn5_read.Kn5Node(
                idx, parent, 2, 2, name, True, mat_id=mid,
                pos=np.array([[0.0, y_lo, 0.0], [0.2, y_lo, 0.0], [0.2, y_hi, 0.2], [0.0, y_hi, 0.2]], dtype=np.float32),
                nrm=np.array([[0.0, ny, 0.0]] * 4, dtype=np.float32),
                uv=np.array([[0.0, -1.0], [1.0, -1.0], [1.0, 0.0], [0.0, 0.0]], dtype=np.float32),
                indices=np.array([0, 1, 2, 0, 2, 3], dtype=np.uint16),
            )

        kf = kn5_read.Kn5File(
            Path("elms_test.kn5"), 6, None, tex_objs, {"rim.dds": tex_objs[0], "disc.dds": tex_objs[1], "rim_maps.dds": tex_objs[2]},
            [m_rim, m_disc, kn5_read.Kn5Material(2, "Headlight_L", "ksPerPixelAT", 0, 0, 0, {}, [])],
            [
                kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True, children=[1, 2, 3, 4]),
                _make_quad(1, 0, "WHEEL_LF_RIM", 0, 0.2, 0.4),
                _make_quad(2, 0, "DISC_LF", 1, 0.2, 0.4),
                _make_quad(3, 0, "HEADLIGHT_L_MESH", 2, 0.5, 0.6),
                _make_quad(4, 0, "BODY_SPLITTER_BOT", 0, 0.05, 0.06, ny=-1.0),
            ],
            0, b"", {"encrypted": False, "reasons": []},
        )
        plan = kn5_classify.classify_kn5(kf)
        plan.material_shaders[0] = "wheels"
        plan.material_shaders[1] = "wheels_disc"
        mat_res = kn5_materials.convert_materials(kf, plan, "test_elms", compressed_dds=False, log=lambda *_: None)
        rim_mtx = ET.fromstring(mat_res["mtx_files"][mat_res["mat_paths"][0]].decode("utf-8"))
        rim_texs = {p.attrib["name"]: p.find("value").attrib["v"] for p in rim_mtx.findall("shaderparam") if p.attrib["type"] == "EPT_TEXTURE"}
        self.assertIn("_blur_diff.dds", rim_texs["blurredDiffuseTexture"])
        self.assertIn("_blur_spec.dds", rim_texs["blurredSpecularTexture"])

        disc_mtx = ET.fromstring(mat_res["mtx_files"][mat_res["mat_paths"][1]].decode("utf-8"))
        disc_texs = {p.attrib["name"]: p.find("value").attrib["v"] for p in disc_mtx.findall("shaderparam") if p.attrib["type"] == "EPT_TEXTURE"}
        self.assertIn("_glow.dds", disc_texs["emissiveTexture"])
        glow_arr = np.asarray(Image.open(io.BytesIO(mat_res["dds_files"][disc_texs["emissiveTexture"]])).convert("RGBA"))
        self.assertGreater(float(glow_arr[..., 0].max()), 150.0)
        self.assertLess(float(glow_arr[..., 2].max()), 30.0)

        # Reverted exterior glass specular calibration (`225/240` + fresnelFactor=0.67 + globalEMapFactor=1.0)
        cg = textures.ac_maps_to_ams2(diff_bytes=textures.dds_dxt5(np.zeros((16, 16, 4), dtype=np.uint8)), ams_shader="glass", keep_alpha=True, mat_name="EXT_WINDOW")
        cg_spec = np.asarray(Image.open(io.BytesIO(cg["spec"])).convert("RGBA"))
        self.assertGreater(float(cg_spec[..., :3].mean()), 215.0)
        self.assertEqual(cg["params"]["fresnelFactor"], 0.67)
        self.assertEqual(cg["params"]["globalEMapFactor"], 1.0)

        # 4. Lights TEXCOORD2 stream + geometric COLOR0 AO + height-weighted ambient shadow
        arrs_l = kn5_geometry._extract_group_arrays(
            kf,
            [kn5_classify.MeshAssignment(3, "HEADLIGHT_L_MESH", 2, "Headlight_L", "ksPerPixelAT", "LIGHTS", light_kind="HEADLIGHT_L")],
            {2: "l.mtx"},
        )
        lmeb = kn5_geometry.build_meb_from_arrays(arrs_l, "l.meb", "L_LODA", role_kind="lights", encrypt_pos=False)
        lsmap = {(s.semantic, s.index): s.fmt for s in lmeb.streams}
        self.assertIn((3, 2), lsmap)
        self.assertIn((3, 4), lsmap)

        col_up = kn5_geometry._compute_vertex_ao("BODY", np.array([[0.0, 1.1, 0.0]]), np.array([[0.0, 1.1, 0.0]]), np.array([[0.0, 1.0, 0.0]]), 0.0, "")
        col_dn = kn5_geometry._compute_vertex_ao("BODY", np.array([[0.0, 0.05, 0.0]]), np.array([[0.0, 0.05, 0.0]]), np.array([[0.0, -1.0, 0.0]]), 0.0, "")
        self.assertGreater(float(col_up[0]), float(col_dn[0]) + 0.15)
        self.assertAlmostEqual(float(kn5_geometry._compute_vertex_ao("DISPLAY_CPIT", np.zeros((1, 3)), np.zeros((1, 3)), np.array([[0, -1, 0]]), 0.0, "")[0]), 1.0)
        amb = kn5_geometry.build_ambient_shadow_dds(kf)
        self.assertEqual(textures.dds_info(amb)["bpp"], 8)

        # 5. Live shader editor preset round-trip
        with tempfile.TemporaryDirectory() as td:
            p_alc = Path(td) / "alc.mtx"
            p_alc.write_text(materials.build_mtx_xml("ALC", "vehicles_basic_alcantara", {}), encoding="utf-8")
            self.assertEqual(mod_swap._parse_mtx_file(p_alc)["shader_key"], "vehicles_basic_alcantara")
            p_chr = Path(td) / "chr.mtx"
            p_chr.write_text(materials.build_mtx_xml("CHR", "vehicles_basic_chrome", {}), encoding="utf-8")
            self.assertEqual(mod_swap._parse_mtx_file(p_chr)["shader_key"], "vehicles_basic_chrome")
            p_pla = Path(td) / "pla.mtx"
            p_pla.write_text(materials.build_mtx_xml("PLA", "vehicles_basic_plastic", {}), encoding="utf-8")
            self.assertEqual(mod_swap._parse_mtx_file(p_pla)["shader_key"], "vehicles_basic_plastic")
            p_ws = Path(td) / "ws.mtx"
            p_ws.write_text(materials.build_mtx_xml("WS", "glass_windscreen", {}), encoding="utf-8")
            self.assertEqual(mod_swap._parse_mtx_file(p_ws)["shader_key"], "glass_windscreen")
            # Auto-repair stale bodywork_carbon XML missing USE_CRUMPLE_MAP when re-saving via Shader Editor
            broken_cb = materials.build_mtx_xml("BROKEN_CB", "bodywork_carbon", {}).replace('  <define name="USE_CRUMPLE_MAP" />\n', "")
            p_cb = Path(td) / "cb.mtx"
            p_cb.write_text(broken_cb, encoding="utf-8")
            mod_swap.update_car_shaders(td, ".", [{"filename": "cb.mtx", "shader_key": "bodywork_carbon", "cull": "EBFCT_NONE"}])
            repaired_defs = {d.attrib["name"] for d in ET.fromstring(p_cb.read_text(encoding="utf-8")).findall("define")}
            self.assertIn("USE_CRUMPLE_MAP", repaired_defs)


class TestDisplayAndGauges(unittest.TestCase):
    @staticmethod
    def _quad_node(idx, parent, name, mid, pts, *, nrm_z=1.0, uv=None):
        p = np.asarray(pts, dtype=np.float32)
        n = np.tile(np.array([0.0, 0.0, nrm_z], dtype=np.float32), (len(p), 1))
        if uv is None:
            uv_arr = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]], dtype=np.float32)
        else:
            uv_arr = np.asarray(uv, dtype=np.float32)
        tan = np.tile(np.array([1.0, 0.0, 0.0], dtype=np.float32), (len(p), 1))
        tris = np.array([0, 1, 2, 0, 2, 3], dtype=np.uint16)
        return kn5_read.Kn5Node(
            idx, parent, 2, 2, name, True, mat_id=mid,
            pos=p, nrm=n, uv=uv_arr, tan=tan, indices=tris,
        )

    @staticmethod
    def _dummy_node(idx, parent, name):
        return kn5_read.Kn5Node(idx, parent, 1 if parent is not None else 0, 1, name, True)

    @staticmethod
    def _build_synthetic_cockpit_bin(gauges: list, display_name: str = "display_dummy") -> cockpit.CockpitBin:
        """Build a valid minimal `CockpitBin` with `F_DISPLAY`, `relocs`, and gauge sweep tables."""
        data = bytearray(0x40)
        relocs = []
        fixups = []
        enum_pool = bytearray()

        def add_enum(name: str) -> int:
            off = len(enum_pool)
            enum_pool.extend(name.encode("ascii") + b"\0")
            return off

        def align4():
            while len(data) % 4:
                data.append(0)

        # F_DISPLAY (0x18) string pointer
        disp_off = len(data)
        data.extend(display_name.encode("latin-1") + b"\0")
        struct.pack_into("<Q", data, cockpit.F_DISPLAY, disp_off)
        relocs.append(cockpit.F_DISPLAY)

        for ename, min_v, step_v, pts in gauges:
            align4()
            rec_off = len(data)
            data.extend(b"\0" * 0x28)
            pts_off = len(data)
            for v, d in pts:
                data.extend(struct.pack("<2f", float(v), float(d)))
            struct.pack_into("<ffI", data, rec_off + 0x10, float(min_v), float(step_v), len(pts))
            struct.pack_into("<Q", data, rec_off + 0x20, pts_off)
            relocs.append(rec_off + 0x20)
            fixups.append((rec_off, add_enum(ename)))

        # Build sections
        sec_reloc = b"".join(struct.pack("<Q", r) for r in relocs)
        sec_fixup = b"".join(struct.pack("<QQ", f_off, s_off) for f_off, s_off in fixups)
        sec_enum = bytes(enum_pool)
        secs = [
            (cockpit.KIND_RELOC, sec_reloc),
            (cockpit.KIND_ENUMSTR, sec_enum),
            (cockpit.KIND_FIXUP, sec_fixup),
        ]
        head = bytearray(0x18)
        head[:3] = cockpit.MAGIC
        head[3] = len(secs) + 1
        struct.pack_into("<Q", head, 8, 0x123456789ABCDEF0)
        struct.pack_into("<I", head, 0x10, len(data))
        head[0x15] = (-len(data)) % 16

        out = bytearray(head)
        for kind, raw in secs:
            tag = kind | (((-len(raw)) % 16) << 8)
            out.extend(struct.pack("<II", len(raw), tag))
        while len(out) % 16:
            out.append(0)
        out.extend(data)
        for _kind, raw in secs:
            while len(out) % 16:
                out.append(0)
            out.extend(raw)
        while len(out) % 16:
            out.append(0)
        return cockpit.CockpitBin(bytes(out))

    def test_ac_data_digital_and_analog_instruments(self):
        with tempfile.TemporaryDirectory() as td:
            car_dir = Path(td) / "ac_car"
            data_dir = car_dir / "data"
            data_dir.mkdir(parents=True)
            (data_dir / "digital_instruments.ini").write_text(
                "[ITEM_0]\nPARENT=Geo_Display_001_001\nTYPE=RPM\nRPM_MIN=1200\nRPM_MAX=8500\n"
                "[ITEM_1]\nPARENT=FT_RPM_BAR\nTYPE=RPM_GRAPH\n"
                "[LED_0]\nOBJECT_NAME=RPM_LED_0\nRPM_SWITCH=5500\nBLINK_SWITCH=9000\n"
                "[LED_1]\nOBJECT_NAME=RPM_LED_LIMITER_1\nTYPE=LIMITER\n"
                "[RPM_SERIE_0]\nPREFIX=lrpm\nSTART_INDEX=0\nEND_INDEX=3\nRPM_START=5000\nRPM_END=8200\n",
                encoding="utf-8",
            )
            (data_dir / "analog_instruments.ini").write_text(
                "[RPM_INDICATOR]\nOBJECT_NAME=GEO_Arrow_RPM\nMIN_VALUE=0\nMAX_VALUE=9000\nSTEP=0.03\nZERO=0\n"
                "[SPEED_INDICATOR]\nOBJECT_NAME=GEO_Arrow_Speed\nLUT=(|0=0|120=90|260=215|)\n"
                "[OIL_PRESSURE]\nOBJECT_NAME=GEO_Arrow_OilP\nMIN_VALUE=0\nMAX_VALUE=100\nSTEP=0.9\n"
                "[OIL_TEMP]\nOBJECT_NAME=GEO_Arrow_OilT\nMIN_VALUE=40\nMAX_VALUE=140\nSTEP=0.9\n"
                "[FUEL_PRESSURE]\nOBJECT_NAME=GEO_Arrow_FuelP\nMIN_VALUE=0\nMAX_VALUE=8\nSTEP=11.25\n",
                encoding="utf-8",
            )
            acd = ac_data.load_ac_data(car_dir)

            dig = acd["digital"]
            self.assertEqual(dig["display_parents"], ["Geo_Display_001_001"])
            self.assertEqual(dig["rpm_graph_parents"], ["FT_RPM_BAR"])
            self.assertEqual([x["name"] for x in dig["rpm_leds"]], ["RPM_LED_0"])
            self.assertEqual(dig["warn_leds"], ["RPM_LED_LIMITER_1"])
            self.assertEqual(len(dig["rpm_series"]), 1)
            self.assertEqual(dig["rpm_series"][0]["names"], ["lrpm0", "lrpm1", "lrpm2", "lrpm3"])
            self.assertEqual(dig["rpm_min"], 1200.0)
            self.assertEqual(dig["rpm_max"], 9000.0)

            aspecs = acd["analog_specs"]
            self.assertIn("TACH", aspecs)
            self.assertAlmostEqual(aspecs["TACH"]["max_val"], 9000.0)
            self.assertAlmostEqual(aspecs["TACH"]["sweep_deg"], 270.0, delta=0.1)
            self.assertIn("SPEED", aspecs)
            self.assertAlmostEqual(aspecs["SPEED"]["max_val"], 260.0)
            self.assertAlmostEqual(aspecs["SPEED"]["sweep_deg"], 215.0, delta=0.1)
            for k in ("OILP", "OILT", "FUELP"):
                self.assertIn(k, aspecs)

    def test_display_classification_and_needle_priority(self):
        # Synthetic tree covering:
        # - ancestor housing exclusion (Belt_Trim inside Geo_Display stays INTERIOR_CPIT)
        # - Geo_Display_Screen (2 tris) = LCD, RPM_LED_0 = RPM_LED, RPM_LED_LIMITER_1 = WARN_LED
        # - STEER_HR -> tela ('LCD') & lrpm0 ('RPM_LED') kept in STEERINGWHEEL_CPIT
        # - telaft.001 housing (large mesh) kept out of DISPLAY_CPIT vs 2-tri telaft.002 screen
        # - ARROW_WATER -> GEO_Arrow_Fuel1 with INT_DISPLAY_SelfIllum material goes to NEEDLE_WATER_CPIT
        blank_tex = textures.dds_dxt1(np.full((8, 8, 4), 200, dtype=np.uint8))
        mats = [
            kn5_read.Kn5Material(0, "INT_Display", "ksPerPixelAT", 0, 0, 0, {}, [("txDiffuse", 0, "d.dds")]),
            kn5_read.Kn5Material(1, "INT_Trim", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "d.dds")]),
            kn5_read.Kn5Material(2, "INT_DISPLAY_SelfIllum", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "d.dds")]),
        ]

        # Build high-poly housing mesh (40 tris > 32 bezel threshold) for Belt_Trim and telaft.001
        hi_pos = np.array([[0.0, 0.0, 0.0], [0.1, 0.0, 0.0], [0.1, 0.1, 0.0]] * 40, dtype=np.float32)
        hi_nrm = np.tile(np.array([0.0, 0.0, -1.0], dtype=np.float32), (120, 1))
        hi_uv = np.zeros((120, 2), dtype=np.float32)
        hi_tan = np.tile(np.array([1.0, 0.0, 0.0], dtype=np.float32), (120, 1))
        hi_tris = np.arange(120, dtype=np.uint16)

        nodes = [
            kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True),
            self._dummy_node(1, 0, "COCKPIT_HR"),
            self._dummy_node(2, 1, "Geo_Display"),
            self._quad_node(3, 2, "Geo_Display_001_001", 0, [[-0.08, 0.65, 0.3], [0.08, 0.65, 0.3], [0.08, 0.73, 0.3], [-0.08, 0.73, 0.3]]),
            kn5_read.Kn5Node(4, 2, 2, 2, "Belt_Trim", True, mat_id=1, pos=hi_pos, nrm=hi_nrm, uv=hi_uv, tan=hi_tan, indices=hi_tris),
            self._quad_node(5, 2, "RPM_LED_0", 0, [[-0.06, 0.74, 0.3], [-0.05, 0.74, 0.3], [-0.05, 0.745, 0.3], [-0.06, 0.745, 0.3]]),
            self._quad_node(6, 2, "RPM_LED_LIMITER_1", 0, [[-0.08, 0.71, 0.3], [-0.07, 0.71, 0.3], [-0.07, 0.72, 0.3], [-0.08, 0.72, 0.3]]),
            kn5_read.Kn5Node(7, 1, 2, 2, "telaft.001", True, mat_id=1, pos=hi_pos, nrm=hi_nrm, uv=hi_uv, tan=hi_tan, indices=hi_tris),
            self._quad_node(8, 1, "telaft.002", 0, [[-0.05, 0.68, 0.3], [0.05, 0.68, 0.3], [0.05, 0.72, 0.3], [-0.05, 0.72, 0.3]]),
            self._dummy_node(9, 1, "STEER_HR"),
            self._quad_node(10, 9, "tela", 0, [[-0.04, 0.60, 0.25], [0.04, 0.60, 0.25], [0.04, 0.65, 0.25], [-0.04, 0.65, 0.25]]),
            self._quad_node(11, 9, "lrpm0", 0, [[-0.04, 0.66, 0.25], [-0.03, 0.66, 0.25], [-0.03, 0.665, 0.25], [-0.04, 0.665, 0.25]]),
            self._dummy_node(12, 1, "ARROW_WATER"),
            self._quad_node(13, 12, "GEO_Arrow_Fuel1", 2, [[0.15, 0.65, 0.3], [0.16, 0.65, 0.3], [0.16, 0.69, 0.3], [0.15, 0.69, 0.3]]),
            self._quad_node(14, 0, "FL_BODY", 1, [[-0.8, 0.0, -1.5], [0.8, 0.0, -1.5], [0.8, 1.2, 1.5], [-0.8, 1.2, 1.5]]),
        ]
        kn5 = kn5_read.Kn5File(
            Path("synth.kn5"), 5, None, [kn5_read.Kn5Texture("d.dds", 1, blank_tex)], {"d.dds": kn5_read.Kn5Texture("d.dds", 1, blank_tex)},
            mats, nodes, 0, b"", {},
        )
        for n in kn5.nodes:
            if n.parent is not None:
                kn5.nodes[n.parent].children.append(n.index)

        self.assertEqual(kn5_classify.classify_display_node(kn5, 3), "LCD")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 4), "")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 5), "RPM_LED")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 6), "WARN_LED")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 7), "")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 8), "LCD")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 10), "LCD")
        self.assertEqual(kn5_classify.classify_display_node(kn5, 11), "RPM_LED")

        plan = kn5_classify.classify_kn5(kn5)
        disp_names = {a.node_name for a in plan.by_role.get("DISPLAY_CPIT", [])}
        sw_names = {a.node_name for a in plan.by_role.get("STEERINGWHEEL_CPIT", [])}
        int_names = {a.node_name for a in plan.by_role.get("INTERIOR_CPIT", [])}
        water_needles = {a.node_name for a in plan.by_role.get("NEEDLE_WATER_CPIT", [])}
        self.assertEqual(disp_names, {"Geo_Display_001_001", "RPM_LED_0", "RPM_LED_LIMITER_1", "telaft.002"})
        self.assertEqual(sw_names, {"tela", "lrpm0"})
        self.assertIn("Belt_Trim", int_names)
        self.assertIn("telaft.001", int_names)
        self.assertEqual(water_needles, {"GEO_Arrow_Fuel1"})

        # Real-car regression checks when available locally
        dec_dir = Path(r"C:\Users\Usuario\Desktop\analizar\kn5 desencriptados")
        f488 = dec_dir / "ferrari_488_gte_decrypted.kn5"
        if f488.is_file():
            kf = kn5_read.parse_kn5(f488)
            pf = kn5_classify.classify_kn5(kf)
            f_disp = {a.node_name for a in pf.by_role.get("DISPLAY_CPIT", [])}
            self.assertEqual(len(f_disp), 16)
            self.assertNotIn("Geo_Display_001_001_002", f_disp)
            self.assertIn("Geo_Display_001_001", f_disp)
            self.assertEqual(
                kn5_classify.classify_display_node(kf, next(a.node_idx for a in pf.by_role["DISPLAY_CPIT"] if a.node_name == "RPM_LED_LIMITER_1")),
                "WARN_LED",
            )
            self.assertFalse(any("belt" in n.lower() or "door" in n.lower() for n in f_disp))

        sc = dec_dir / "stockcar2025_decrypted.kn5"
        if sc.is_file():
            ks = kn5_read.parse_kn5(sc)
            sc_ac = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\stockcar_corolla_2026")
            asc = ac_data.load_ac_data(sc_ac) if sc_ac.is_dir() else None
            ps = kn5_classify.classify_kn5(ks, ac_data=asc)
            s_disp = {a.node_name for a in ps.by_role.get("DISPLAY_CPIT", [])}
            s_skip = {a.node_name for a in ps.by_role.get("SKIP", [])}
            s_sw_disp = {
                a.node_name: kn5_classify.classify_display_node(ks, a.node_idx, ac_data=asc)
                for a in ps.by_role.get("STEERINGWHEEL_CPIT", [])
                if kn5_classify.classify_display_node(ks, a.node_idx, ac_data=asc)
            }
            self.assertIn("telaft.002", s_disp)
            self.assertNotIn("telaft.001", s_disp)
            self.assertNotIn("MIRRORFT", s_disp)
            self.assertEqual(s_sw_disp.get("tela"), "LCD")
            self.assertEqual(sum(1 for k, v in s_sw_disp.items() if k.startswith("lrpm") and v == "RPM_LED"), 14)
            # Coplanar overlay & backing skipped cleanly, while tela inherits meudedinhos & MIRRORFT uses mirror shader
            self.assertIn("dedostela", s_skip)
            self.assertIn("fundotela", s_skip)
            self.assertIn("MIRRORFT", {ks.nodes[ni].name for ni in ps.mirror_nodes})
            self.assertIn("tela", {ks.nodes[ni].name for ni in ps.display_bg_overrides})
            self.assertIn("tela", {ks.nodes[ni].name for ni in ps.display_z_nudges})
            self.assertIn("MIRRORFT", {ks.nodes[ni].name for ni in ps.display_z_nudges})

        gin_kn5 = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\Ginetta_G61_Evo\gineta_g61.kn5")
        if gin_kn5.is_file():
            kg = kn5_read.parse_kn5(gin_kn5)
            ag = ac_data.load_ac_data(gin_kn5.parent)
            self.assertGreaterEqual(len(ag.get("digital", {}).get("items", [])), 15)
            pg = kn5_classify.classify_kn5(kg, ac_data=ag)
            g_disp = {a.node_name for a in pg.by_role.get("DISPLAY_CPIT", [])}
            g_sw = {
                a.node_name: kn5_classify.classify_display_node(kg, a.node_idx, ac_data=ag)
                for a in pg.by_role.get("STEERINGWHEEL_CPIT", [])
                if kn5_classify.classify_display_node(kg, a.node_idx, ac_data=ag)
            }
            self.assertEqual(g_sw.get("SWDISPLAY"), "LCD")
            self.assertEqual(sum(1 for k, v in g_sw.items() if k.upper().startswith("RPMLED") and v == "RPM_LED"), 5)
            self.assertIn("RACELOGIC", g_disp)
            self.assertNotIn("DISPLAY_FLAGS", g_disp)
            self.assertNotIn("GEAR", g_disp)

        giul_kn5 = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\alfa_romeo_giulietta_qv\alfa_romeo_giulietta_qv.kn5")
        if giul_kn5.is_file():
            kg = kn5_read.parse_kn5(giul_kn5)
            ag = ac_data.load_ac_data(giul_kn5.parent)
            pg = kn5_classify.classify_kn5(kg, ac_data=ag)
            self.assertEqual([a.node_name for a in pg.by_role.get("NEEDLE_WATER_CPIT", [])], ["GEO_Arrow_Fuel1"])
            self.assertEqual([a.node_name for a in pg.by_role.get("NEEDLE_TACH_CPIT", [])], ["GEO_Arrow_RPM"])

    def test_display_uv_mapping_and_vanilla_layouts(self):
        # 1. Upright & tilted LCD UV orientation (top edge maps near dv0, bottom near dv1)
        rect = (0.10, 0.20, 0.90, 0.85)
        p_loc = np.array([
            [0.10, 0.10, 0.02],   # top-left in AMS2 (+X left, +Y top)
            [-0.10, 0.10, 0.02],  # top-right (-X right, +Y top)
            [-0.10, -0.05, 0.0],  # bottom-right
            [0.10, -0.05, 0.0],   # bottom-left
        ], dtype=np.float32)
        n_loc = np.tile(np.array([0.0, 0.0, 1.0], dtype=np.float32), (4, 1))
        uv_zero = np.zeros((4, 2), dtype=np.float32)
        uv_lcd = kn5_geometry._map_lcd_uvs(p_loc, n_loc, uv_zero, rect)
        self.assertGreaterEqual(float(uv_lcd[:, 0].min()), 0.10 - 1e-4)
        self.assertLessEqual(float(uv_lcd[:, 0].max()), 0.90 + 1e-4)
        self.assertGreaterEqual(float(uv_lcd[:, 1].min()), 0.20 - 1e-4)
        self.assertLessEqual(float(uv_lcd[:, 1].max()), 0.85 + 1e-4)
        # Top edge (+Y=0.10) has smaller v (dv0) than bottom edge (-Y=-0.05 -> dv1), and +X left -> du0
        self.assertLess(float(uv_lcd[0, 1]), float(uv_lcd[3, 1]))
        self.assertLess(float(uv_lcd[0, 0]), float(uv_lcd[1, 0]))

        # 2. Degenerate (0,0) LED UVs get inset cleanly onto target LED rect
        led_rect = (0.30, 0.02, 0.34, 0.08)
        p_led = np.array([[0.0, 0.0, 0.0], [-0.01, 0.0, 0.0], [-0.01, -0.01, 0.0], [0.0, -0.01, 0.0]], dtype=np.float32)
        uv_led = kn5_geometry._map_led_uvs(p_led, np.zeros((4, 2), dtype=np.float32), led_rect)
        self.assertGreater(float(uv_led[:, 0].min()), 0.30)
        self.assertLess(float(uv_led[:, 0].max()), 0.34)
        self.assertGreater(float(uv_led[:, 1].min()), 0.02)
        self.assertLess(float(uv_led[:, 1].max()), 0.08)
        self.assertGreater(float(np.ptp(uv_led[:, 0])), 0.01)

        # 3. Synthetic multi-ibuf Meb extraction (LCD + scaled 0.1x RPM LEDs + Warn LEDs)
        pos_list, uv_list, tris_list, tri_mat_list = [], [], [], []
        mats_out = ["display_lcd", "display_lcd_light"]
        v_cursor = 0

        def add_quad_group(mat_idx, corners_xy, uv_rect):
            nonlocal v_cursor
            u0, v0, u1, v1 = uv_rect
            for x, y in corners_xy:
                pos_list.append([x, y, 0.0])
            uv_list.extend([[u0, v0], [u1, v0], [u1, v1], [u0, v1]])
            tris_list.extend([[v_cursor, v_cursor + 1, v_cursor + 2], [v_cursor, v_cursor + 2, v_cursor + 3]])
            tri_mat_list.extend([mat_idx, mat_idx])
            v_cursor += 4

        add_quad_group(0, [[0.01, 0.008], [-0.01, 0.008], [-0.01, -0.008], [0.01, -0.008]], (0.05, 0.20, 0.95, 0.90))
        for i in range(4):
            cx = 0.008 - i * 0.005
            add_quad_group(
                1,
                [[cx + 0.001, 0.010], [cx - 0.001, 0.010], [cx - 0.001, 0.009], [cx + 0.001, 0.009]],
                (0.05 + i * 0.15, 0.02, 0.10 + i * 0.15, 0.08),
            )
        for j in range(2):
            cx = 0.006 - j * 0.010
            add_quad_group(
                1,
                [[cx + 0.001, 0.007], [cx - 0.001, 0.007], [cx - 0.001, 0.006], [cx + 0.001, 0.006]],
                (0.10 + j * 0.20, 0.12, 0.15 + j * 0.20, 0.18),
            )
        pos_arr = np.array(pos_list, dtype=np.float32)
        nrm_arr = np.tile(np.array([0.0, 0.0, 1.0], dtype=np.float32), (len(pos_arr), 1))
        arrs_synth = {
            "pos": pos_arr,
            "nrm": nrm_arr,
            "uv_meb": np.array(uv_list, dtype=np.float32),
            "tris": np.array(tris_list, dtype=np.int64),
            "tri_mat": np.array(tri_mat_list, dtype=np.int64),
            "mats": mats_out,
        }
        meb_synth = kn5_geometry.build_meb_from_arrays(arrs_synth, "synth_display_cpit.meb", "SYNTH_DISPLAY", role_kind="display")
        lay_synth = kn5_geometry.extract_display_layout_from_meb(meb_synth)
        self.assertIsNotNone(lay_synth)
        self.assertAlmostEqual(lay_synth["lcd_uv"][0], 0.05, delta=0.01)
        self.assertAlmostEqual(lay_synth["lcd_uv"][3], 0.90, delta=0.01)
        self.assertEqual(len(lay_synth["rpm_leds"]), 4)
        self.assertEqual(len(lay_synth["warn_leds"]), 2)

        # 4. Real vanilla multi-ibuf/steering-wheel/scale MEBs when AMS 2 is installed
        pak_veh = Path(r"D:\SteamLibrary\steamapps\common\Automobilista 2\Pakfiles\Vehicles")
        if pak_veh.is_dir():
            from ams2kit import paks
            checks = [
                ("Porsche_992_GT3R_Cockpit.bff", "display", 15, 10),
                ("McLaren_720S_GT3_Evo_Cockpit.bff", "display", 10, 8),
                ("Porsche_992_Cup_Cockpit.bff", "display", 6, 5),
                ("Alpine_A110_GT4_Evo_Cockpit.bff", "steeringwheel", 10, 0),
                ("Cupra_Leon_Competicion_TCR_Cockpit.bff", "interior2", 20, 10),
            ]
            for bff_name, m_kw, min_rpm, min_warn in checks:
                bp = pak_veh / bff_name
                if not bp.is_file():
                    continue
                with paks.PakReader(bp) as r:
                    mp = next((p for p in r.paths if p.lower().endswith(".meb") and m_kw in p.lower()), None)
                    self.assertIsNotNone(mp, bff_name)
                    lay = kn5_geometry.extract_display_layout_from_meb(meb_read.parse(r.read(mp), mp.rsplit("\\", 1)[-1]))
                    self.assertIsNotNone(lay, f"{bff_name}:{mp}")
                    self.assertGreaterEqual(len(lay["rpm_leds"]), min_rpm, bff_name)
                    self.assertGreaterEqual(len(lay["warn_leds"]), min_warn, bff_name)

    def test_cockpit_bin_gauge_calibration(self):
        # Synthetic digital-style CockpitBin: eGauge_Tach=(0,0) & dummy eGauge_Speed=(100 @ 90 deg)
        cb_dig = self._build_synthetic_cockpit_bin([
            ("eGauge_Tach", 0.0, 0.0, [(0.0, 0.0), (0.0, 0.0)]),
            ("eGauge_Speed", 0.0, 100.0, [(100.0, 90.0)]),
            ("eGauge_Boost", 0.0, 0.0, [(0.0, 0.0)]),
            ("eGauge_WaterTemp", 0.0, 0.0, [(0.0, 0.0)]),
        ])
        patched = cockpit.calibrate_gauges(
            cb_dig,
            ["NEEDLE_TACH_CPIT", "NEEDLE_SPEED_CPIT", "NEEDLE_BOOST_CPIT", "NEEDLE_WATER_CPIT"],
            analog_specs=None,
            rev_limit=7300.0,
        )
        self.assertEqual(set(patched), {"eGauge_Tach", "eGauge_Speed", "eGauge_Boost", "eGauge_WaterTemp"})
        rt = cockpit.CockpitBin(cb_dig.to_bytes())
        g_map = cockpit.get_gauges(rt)
        self.assertAlmostEqual(g_map["eGauge_Tach"]["points"][-1][0], 8000.0)
        self.assertGreater(g_map["eGauge_Tach"]["points"][-1][1], 100.0)
        # Dummy 100 @ 90 speedo must be upgraded to 280 km/h @ 240 deg
        self.assertAlmostEqual(g_map["eGauge_Speed"]["points"][-1][0], 280.0)
        self.assertAlmostEqual(g_map["eGauge_Speed"]["points"][-1][1], 240.0)

        # With explicit unpacked AC analog_specs
        cb_spec = self._build_synthetic_cockpit_bin([
            ("eGauge_Tach", 0.0, 0.0, [(0.0, 0.0)]),
            ("eGauge_Speed", 0.0, 0.0, [(0.0, 0.0)]),
            ("eGauge_OilPressure", 0.0, 0.0, [(0.0, 0.0)]),
            ("eGauge_OilTemp", 0.0, 0.0, [(0.0, 0.0)]),
            ("eGauge_FuelPressure", 0.0, 0.0, [(0.0, 0.0)]),
        ])
        specs = {
            "TACH": {"min_val": 0.0, "max_val": 9500.0, "sweep_deg": 270.0},
            "SPEED": {"min_val": 0.0, "max_val": 240.0, "sweep_deg": 230.0},
            "OILP": {"min_val": 0.0, "max_val": 8.0, "sweep_deg": 120.0},
            "OILT": {"min_val": 50.0, "max_val": 150.0, "sweep_deg": 110.0},
            "FUELP": {"min_val": 0.0, "max_val": 6.0, "sweep_deg": 100.0},
        }
        cockpit.calibrate_gauges(
            cb_spec,
            ["NEEDLE_TACH_CPIT", "NEEDLE_SPEED_CPIT", "NEEDLE_OILP_CPIT", "NEEDLE_OILT_CPIT", "NEEDLE_FUELP_CPIT"],
            analog_specs=specs,
        )
        g_spec = cockpit.get_gauges(cockpit.CockpitBin(cb_spec.to_bytes()))
        self.assertAlmostEqual(g_spec["eGauge_Tach"]["points"][-1][0], 9500.0)
        self.assertAlmostEqual(g_spec["eGauge_Tach"]["points"][-1][1], 270.0)
        self.assertAlmostEqual(g_spec["eGauge_Speed"]["points"][-1][0], 240.0)
        self.assertAlmostEqual(g_spec["eGauge_OilTemp"]["min_val"], 50.0)

    def test_mod_swap_display_steeringwheel_and_gauges_sandbox(self):
        import shutil
        ams2_real = Path(r"D:\SteamLibrary\steamapps\common\Automobilista 2")
        dec_dir = Path(r"C:\Users\Usuario\Desktop\analizar\kn5 desencriptados")
        f488 = dec_dir / "ferrari_488_gte_decrypted.kn5"
        sc25 = dec_dir / "stockcar2025_decrypted.kn5"
        abarth = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\abarth500\abarth500.kn5")
        if not (ams2_real.is_dir() and f488.is_file()):
            self.skipTest("AMS 2 install or decrypted KN5 samples absent on this host")

        def make_sandbox(root: Path, car_folder: str, mod_name: str, *, with_gt3_bff: bool = False):
            root.mkdir(parents=True, exist_ok=True)
            (root / "AMS2AVX.exe").write_bytes(b"")
            src_car = ams2_real / "Vehicles" / car_folder
            dst_car = root / "Vehicles" / car_folder
            dst_car.mkdir(parents=True, exist_ok=True)
            keep_exts = {".crd", ".vhf", ".bml", ".bin", ".meb", ".mtx", ".sdf", ".cdf", ".vdfm", ".rcf", ".xml", ".cfg", ".cdp", ".cdv", ".cgp", ".vdp"}
            for p in src_car.rglob("*"):
                if p.is_file() and p.suffix.lower() in keep_exts:
                    rel = p.relative_to(src_car)
                    (dst_car / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst_car / rel)
            src_mod = ams2_real / "UserData" / "Mods" / mod_name
            dst_mod = root / "UserData" / "Mods" / mod_name
            shutil.copytree(src_mod, dst_mod, dirs_exist_ok=True)
            if with_gt3_bff:
                gt3 = ams2_real / "Pakfiles" / "Vehicles" / "Porsche_992_GT3R_Cockpit.bff"
                if gt3.is_file():
                    (root / "Pakfiles" / "Vehicles").mkdir(parents=True, exist_ok=True)
                    shutil.copy2(gt3, root / "Pakfiles" / "Vehicles" / gt3.name)

        # Case A: Ferrari 488 over Porsche 992 Cup -> separate _display_cpit & _display_lights_cpit with hud_solid + common_mfd_diffuse
        with tempfile.TemporaryDirectory() as td:
            sb = Path(td) / "ams2"
            make_sandbox(sb, "porsche_992_cup", "Porsche_992_Cup")
            rep = mod_swap.swap_mod_3d(
                sb, f488, target_mode="replace",
                car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                import_all_skins=False, generate_lods=False, log=lambda *_: None,
            )
            car_dir = Path(rep["out_dir"])
            disp_meb = car_dir / "kn5_ferrari_488__display_cpit.meb"
            lights_meb = car_dir / "kn5_ferrari_488__display_lights_cpit.meb"
            self.assertTrue(disp_meb.is_file())
            self.assertTrue(lights_meb.is_file())
            disp_meb_obj = meb_read.parse(disp_meb.read_bytes(), disp_meb.name)
            self.assertTrue(all(ib.material.lower().endswith("_lcd.mtx") for ib in disp_meb_obj.ibufs))
            self.assertTrue(all(ib.material.lower().endswith("_lcd_light.mtx") for ib in meb_read.parse(lights_meb.read_bytes(), lights_meb.name).ibufs))
            lcd_mtx = sb / disp_meb_obj.ibufs[0].material.replace("\\", "/")
            self.assertTrue(lcd_mtx.is_file(), f"Missing LCD MTX: {lcd_mtx}")
            lcd_txt = lcd_mtx.read_text(encoding="utf-8")
            self.assertIn("Motec_Emissive", lcd_txt)
            self.assertIn("COMMON_MFD_DIFFUSE.DDS", lcd_txt.upper())
            cb_p992 = cockpit.CockpitBin((car_dir / "porsche_992_cup_cockpit.bin").read_bytes())
            self.assertEqual(cb_p992.get_string(cockpit.F_DISPLAY), "display_porsche_992_cup")
            self.assertTrue((sb / "GUI" / "display_porsche_992_cup.bgui").is_file())
            self.assertTrue((sb / "GUI" / "display_porsche_992_cup.dds").is_file())
            self.assertGreater(len(kn5_hud.parse_bgui_widgets((sb / "GUI" / "display_porsche_992_cup.bgui").read_bytes())), 0)
            self.assertTrue((car_dir / "motecdisplay.bin").is_file())

        # Case B: Ferrari 488 over analog Ruf CTR Yellowbird -> custom AC HUD wins AND explicit fallback still works
        with tempfile.TemporaryDirectory() as td:
            sb = Path(td) / "ams2"
            make_sandbox(sb, "ruf_ctr_yellowbird", "ruf_ctr_yellowbird", with_gt3_bff=True)
            rep_ruf = mod_swap.swap_mod_3d(
                sb, f488, target_mode="replace",
                car_crd_rel="Vehicles/ruf_ctr_yellowbird/ruf_ctr_yellowbird.crd",
                import_all_skins=False, generate_lods=False, log=lambda *_: None,
            )
            cb_ruf = cockpit.CockpitBin((Path(rep_ruf["out_dir"]) / "ruf_ctr_yellowbird_cockpit.bin").read_bytes())
            self.assertEqual(cb_ruf.get_string(cockpit.F_DISPLAY), "display_ruf_ctr_yellowbird")
            self.assertTrue((sb / "GUI" / "display_ruf_ctr_yellowbird.bgui").is_file())
            self.assertTrue((sb / "GUI" / "display_ruf_ctr_yellowbird.dds").is_file())
            self.assertTrue((Path(rep_ruf["out_dir"]) / "motecdisplay.bin").is_file())

            # Verify explicit fallback mode (custom_hud_name="") extracts donor/Universal MFD layout & motecdisplay.bin
            kf = kn5_read.parse_kn5(f488)
            pf = kn5_classify.classify_kn5(kf)
            ci_ruf = next(c for c in mod_swap.list_installed_mods(ams2_real)["cars"] if "ruf_ctr_yellowbird" in c["crd_rel"].lower())
            lay_real = mod_swap._ensure_display_and_telemetry(
                kf, ams2_real, "installed", ci_ruf, pf, {}, None,
                custom_hud_name="", log=lambda *_: None,
            )
            self.assertEqual(lay_real.get("fallback_display_name"), "display_porsche_992_gt3r")
            self.assertGreater(len(lay_real.get("motec_bytes", b"")), 0)

        # Case C: Stock Car 2025 over Porsche 992 Cup -> STEERINGWHEEL_CPIT includes both _lcd.mtx & _lcd_light.mtx
        if sc25.is_file():
            with tempfile.TemporaryDirectory() as td:
                sb = Path(td) / "ams2"
                make_sandbox(sb, "porsche_992_cup", "Porsche_992_Cup")
                rep_sc = mod_swap.swap_mod_3d(
                    sb, sc25, target_mode="replace",
                    car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                    import_all_skins=False, generate_lods=False, log=lambda *_: None,
                )
                sw_path = next(Path(rep_sc["out_dir"]).glob("*steeringwheel_cpit*.meb"))
                sw_meb = meb_read.parse(sw_path.read_bytes(), sw_path.name)
                sw_mats = [ib.material.lower() for ib in sw_meb.ibufs]
                self.assertTrue(any(m.endswith("_lcd.mtx") for m in sw_mats))
                self.assertTrue(any(m.endswith("_lcd_light.mtx") for m in sw_mats))

        # Case D: Abarth 500 analog gauges over digital Porsche 992 Cup -> NEEDLE_* with userflags=2147483680 & active gauge sweeps
        if abarth.is_file():
            with tempfile.TemporaryDirectory() as td:
                sb = Path(td) / "ams2"
                make_sandbox(sb, "porsche_992_cup", "Porsche_992_Cup")
                rep_ab = mod_swap.swap_mod_3d(
                    sb, abarth, target_mode="replace",
                    car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                    import_all_skins=False, generate_lods=False, log=lambda *_: None,
                )
                cpit_vhf = (Path(rep_ab["out_dir"]) / "porsche_992_cup_cockpit.vhf").read_text(encoding="utf-8")
                root_vhf = ET.fromstring(cpit_vhf)
                needle_objs = [
                    n for n in root_vhf.findall(".//NODE")
                    if n.attrib.get("type") == "OBJECT" and "NEEDLE_" in (n.attrib.get("Name") or "")
                ]
                self.assertGreaterEqual(len(needle_objs), 2)
                for no in needle_objs:
                    self.assertEqual(no.attrib.get("userflags"), "2147483680")
                cb_ab = cockpit.CockpitBin((Path(rep_ab["out_dir"]) / "porsche_992_cup_cockpit.bin").read_bytes())
                g_ab = cockpit.get_gauges(cb_ab)
                self.assertGreater(g_ab["eGauge_Tach"]["points"][-1][1], 100.0)
                self.assertGreater(g_ab["eGauge_Speed"]["points"][-1][0], 150.0)

    def test_acd_unpack_and_custom_hud_builder(self):
        # 1. Synthetic Kunos data.acd XOR decryption + INI parsing
        def pack_synthetic_acd(folder_name: str, files: dict[str, bytes]) -> bytes:
            key = ac_data._derive_acd_key(folder_name)
            buf = bytearray(struct.pack("<ii", -1111, 1))
            klen = len(key)
            for fname, payload in files.items():
                nb = fname.encode("utf-8")
                buf.extend(struct.pack("<I", len(nb)))
                buf.extend(nb)
                buf.extend(struct.pack("<I", len(payload)))
                for idx, b in enumerate(payload):
                    buf.extend(struct.pack("<I", (b + key[idx % klen]) & 0xFF))
            return bytes(buf)

        dig_ini = (
            "[ITEM_0]\nPARENT=SWDISPLAY\nTYPE=GEAR\nPOSITION=0.5, 0.5, 0.0\nSIZE=0.02\nCOLOR=255, 255, 255\nALIGN=CENTER\n"
            "[ITEM_1]\nPARENT=DASH_LCD\nTYPE=SPEED\nPOSITION=0.2, 0.4, 0.0\nSIZE=0.015\nCOLOR=255, 180, 0\n"
            "[LED_0]\nOBJECT_NAME=RPM_LED_0\nRPM_SWITCH=5000\nCOLOR=0, 255, 0\n"
            "[LED_1]\nOBJECT_NAME=RPM_LED_1\nRPM_SWITCH=7500\nCOLOR=255, 0, 0\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as td:
            car_dir = Path(td) / "synth_car"
            car_dir.mkdir()
            (car_dir / "data.acd").write_bytes(pack_synthetic_acd("synth_car", {"digital_instruments.ini": dig_ini}))
            loaded = ac_data.load_ac_data(car_dir)
            self.assertIn("data.acd:digital_instruments.ini", loaded["found_files"])
            self.assertEqual(len(loaded["digital"]["items"]), 2)
            self.assertEqual(len(loaded["digital"]["rpm_leds"]), 2)

            # Synthetic 2-screen KN5 (steering wheel SWDISPLAY + dash DASH_LCD + 2 RPM_LEDs)
            blank_tex = textures.dds_dxt1(np.full((8, 8, 4), 120, dtype=np.uint8))
            mats = [kn5_read.Kn5Material(0, "INT_Display", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "d.dds")])]
            nodes = [
                kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True),
                self._dummy_node(1, 0, "COCKPIT_HR"),
                self._dummy_node(2, 1, "STEER_HR"),
                self._quad_node(3, 2, "SWDISPLAY", 0, [[-0.05, 0.60, 0.25], [0.05, 0.60, 0.25], [0.05, 0.65, 0.25], [-0.05, 0.65, 0.25]]),
                self._quad_node(4, 1, "DASH_LCD", 0, [[-0.08, 0.68, 0.35], [0.08, 0.68, 0.35], [0.08, 0.74, 0.35], [-0.08, 0.74, 0.35]]),
                self._quad_node(5, 1, "RPM_LED_0", 0, [[-0.03, 0.75, 0.35], [-0.01, 0.75, 0.35], [-0.01, 0.76, 0.35], [-0.03, 0.76, 0.35]]),
                self._quad_node(6, 1, "RPM_LED_1", 0, [[0.01, 0.75, 0.35], [0.03, 0.75, 0.35], [0.03, 0.76, 0.35], [0.01, 0.76, 0.35]]),
            ]
            kn5 = kn5_read.Kn5File(
                Path("synth.kn5"), 5, None,
                [kn5_read.Kn5Texture("d.dds", 1, blank_tex)],
                {"d.dds": kn5_read.Kn5Texture("d.dds", 1, blank_tex)},
                mats, nodes, 0, b"", {},
            )
            for n in kn5.nodes:
                if n.parent is not None:
                    kn5.nodes[n.parent].children.append(n.index)
            plan = kn5_classify.classify_kn5(kn5, ac_data=loaded)
            hud = kn5_hud.build_custom_ac_hud(kn5, plan, "display_synth_car", ac_data=loaded, car_key="synth_car")
            self.assertIsNotNone(hud)
            self.assertEqual(hud["panel_count"], 2)
            self.assertEqual(len(hud["panel_uv_rects"]), 2)
            # Separate non-overlapping V-bands on the 1024x1024 atlas
            r0, r1 = hud["panel_uv_rects"][3], hud["panel_uv_rects"][4]
            self.assertLess(r0[3], r1[1])
            self.assertTrue(hud["dds_bytes"].startswith(b"DDS "))
            widgets = kn5_hud.parse_bgui_widgets(hud["bgui_bytes"])
            w_by_name = {w["name"]: w for w in widgets}
            self.assertIn("display_background", w_by_name)
            self.assertIn("Gear", w_by_name)
            self.assertIn("Speed", w_by_name)
            # Vanilla BGUI binary compliance: Layer_page1=0, Layer_on=1, all functional containers=-1 & vis3=0
            self.assertEqual(w_by_name["Layer_page1"]["layer_state_idx"], 0)
            self.assertEqual(w_by_name["Layer_on"]["layer_state_idx"], 1)
            for cname in (
                "RPMbarContainer",
                "PitLimiterActiveContainer",
                "PITLIMITER",
                "TCStateContainer",
                "display_led_slip_rl",
                "ABSStateContainer",
                "DRSStateContainer",
                "DRSStateEnabledNow",
                "DRSStateAvailableNow",
                "TyreLockStateContainerFL",
                "display_led_lock_fl",
                "TyreLockStateContainerFR",
                "display_led_lock_fr",
            ):
                self.assertIn(cname, w_by_name, f"Missing live container/child {cname}")
                self.assertEqual(w_by_name[cname]["layer_state_idx"], -1, f"{cname} must have state=-1")
                self.assertEqual(w_by_name[cname]["vis3"], 0, f"{cname} must have vis3=0")
            self.assertEqual(len(hud["rpm_range"]), 2)
            self.assertLess(hud["rpm_range"][0], hud["rpm_range"][1])
            self.assertGreater(hud["redline"], hud["rpm_range"][1])
            self.assertGreater(len(hud["motec_bytes"]), 100)
            self.assertEqual(
                cockpit.parse(hud["motec_bytes"]).uid,
                pak_tool.path_uid(r"vehicles\synth_car\motecdisplay.bin"),
            )
            from ams2kit import materials as ams_mats, omvt
            _mkind, mtxt = omvt.unpack_bytes(hud["motec_bytes"], "motecdisplay.bin")
            self.assertEqual(_mkind, "motecdisplay")
            self.assertIn("PITLIMITER = 0.5 0.5 0", mtxt)
            # Check _LCD_LIGHT shader params honor additiveSelfIllumination & emissionStrength=1.5
            lcd_l_xml = ams_mats.build_mtx_xml(
                "SYNTH_LCD_LIGHT", "display_lcd", {},
                params={
                    "globalSpecularFactor": 0.02,
                    "globalSelfIlluminationFactor": 0.0,
                    "emissionStrength": 1.5,
                    "additiveSelfIllumination": True,
                },
            )
            self.assertIn('<shaderparam name="additiveSelfIllumination" type="EPT_BOOL">\n    <value v="true" />', lcd_l_xml)
            self.assertIn('<shaderparam name="emissionStrength" type="EPT_F32">\n    <value v="1.5" />', lcd_l_xml)

        # 1b. Vanilla BGUI parser cross-check against official AMS 2 HUDDISPLAY.bff displays
        hud_pak = Path(r"D:\SteamLibrary\steamapps\common\Automobilista 2\Pakfiles\HUDDISPLAY.bff")
        if hud_pak.is_file():
            from ams2kit import paks
            with paks.PakReader(hud_pak) as hp:
                by_l = {p.lower(): p for p in hp.paths}
                for vname in (
                    r"gui\display_ligier_jsp320.bgui",
                    r"gui\display_oreca_07.bgui",
                    r"gui\display_alpine_a110_gt4.bgui",
                    r"gui\display_mclaren_720s_gt3.bgui",
                    r"gui\display_mclaren_mp48.bgui",
                ):
                    if vname in by_l:
                        vws = kn5_hud.parse_bgui_widgets(hp.read(by_l[vname]))
                        self.assertGreater(len(vws), 20, vname)
                        rc = next((w for w in vws if w["name"] == "RPMbarContainer"), None)
                        if rc is not None:
                            self.assertEqual(rc["layer_state_idx"], -1, vname)

        # 1c. Secondary Racelogic separation + live Pit/TC/ABS/DRS/Lock LEDs + tilted STEER_HR upright UVs
        dig_ini_adv = (
            "[ITEM_0]\nPARENT=SWDISPLAY\nTYPE=GEAR\nPOSITION=0.0, 0.0, 0.0\nSIZE=0.02\n"
            "[ITEM_1]\nPARENT=DASH_LCD\nTYPE=TURBO\nPOSITION=0.0, 0.0, 0.0\nSIZE=0.014\n"
            "[ITEM_2]\nPARENT=DASH_LCD\nTYPE=KERS\nPOSITION=0.02, 0.0, 0.0\nSIZE=0.014\n"
            "[LED_0]\nOBJECT_NAME=LED_LIMITER\nTYPE=LIMITER\n"
            "[LED_1]\nOBJECT_NAME=LED_TC\nTYPE=TC\n"
            "[LED_2]\nOBJECT_NAME=LED_ABS\nTYPE=ABS\n"
            "[LED_3]\nOBJECT_NAME=LED_DRS\nTYPE=DRS\n"
            "[LED_4]\nOBJECT_NAME=LED_SLIP\nTYPE=SLIP\n"
        )
        dig_adv = ac_data.parse_digital_instruments_ini(dig_ini_adv)
        self.assertEqual(dig_adv["warn_led_kinds"]["led_limiter"], "pit")
        self.assertEqual(dig_adv["warn_led_kinds"]["led_tc"], "tc")
        self.assertEqual(dig_adv["warn_led_kinds"]["led_abs"], "abs")
        self.assertEqual(dig_adv["warn_led_kinds"]["led_drs"], "drs")
        self.assertEqual(dig_adv["warn_led_kinds"]["led_slip"], "lock")

        blank_tex = textures.dds_dxt1(np.full((8, 8, 4), 120, dtype=np.uint8))
        mats3 = [kn5_read.Kn5Material(0, "INT_Display", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "d.dds")])]
        # Tilted/rotated STEER_HR (90 deg around X) to verify wheel LCD UVs still stay upright in AMS 2 world space!
        rot_sw = np.eye(4, dtype=np.float64)
        rot_sw[:3, :3] = [[1, 0, 0], [0, 0, -1], [0, 1, 0]]
        rot_sw[3, :3] = [0.35, 0.62, 0.25]
        sw_d = self._dummy_node(2, 1, "STEER_HR")
        sw_d.local_matrix = rot_sw.copy()
        sw_d.world_matrix = rot_sw.copy()
        sw_q = self._quad_node(3, 2, "SWDISPLAY", 0, [[-0.05, 0.0, -0.025], [0.05, 0.0, -0.025], [0.05, 0.0, 0.025], [-0.05, 0.0, 0.025]])
        sw_q.nrm = np.tile(np.array([0.0, 1.0, 0.0], dtype=np.float32), (4, 1))
        sw_q.world_matrix = rot_sw.copy()
        nodes3 = [
            kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True),
            self._dummy_node(1, 0, "COCKPIT_HR"),
            sw_d,
            sw_q,
            self._quad_node(4, 1, "DASH_LCD", 0, [[-0.08, 0.68, 0.35], [0.08, 0.68, 0.35], [0.08, 0.74, 0.35], [-0.08, 0.74, 0.35]]),
            self._quad_node(5, 1, "RACELOGIC", 0, [[0.18, 0.68, 0.35], [0.28, 0.68, 0.35], [0.28, 0.73, 0.35], [0.18, 0.73, 0.35]]),
            self._quad_node(6, 1, "LED_LIMITER", 0, [[-0.06, 0.75, 0.35], [-0.05, 0.75, 0.35], [-0.05, 0.76, 0.35], [-0.06, 0.76, 0.35]]),
            self._quad_node(7, 1, "LED_TC", 0, [[-0.04, 0.75, 0.35], [-0.03, 0.75, 0.35], [-0.03, 0.76, 0.35], [-0.04, 0.76, 0.35]]),
            self._quad_node(8, 1, "LED_ABS", 0, [[-0.02, 0.75, 0.35], [-0.01, 0.75, 0.35], [-0.01, 0.76, 0.35], [-0.02, 0.76, 0.35]]),
            self._quad_node(9, 1, "LED_DRS", 0, [[0.00, 0.75, 0.35], [0.01, 0.75, 0.35], [0.01, 0.76, 0.35], [0.00, 0.76, 0.35]]),
            self._quad_node(10, 1, "LED_SLIP", 0, [[0.02, 0.75, 0.35], [0.03, 0.75, 0.35], [0.03, 0.76, 0.35], [0.02, 0.76, 0.35]]),
        ]
        kn5_3 = kn5_read.Kn5File(
            Path("synth3.kn5"), 5, None,
            [kn5_read.Kn5Texture("d.dds", 1, blank_tex)],
            {"d.dds": kn5_read.Kn5Texture("d.dds", 1, blank_tex)},
            mats3, nodes3, 0, b"", {},
        )
        for n in kn5_3.nodes:
            if n.parent is not None:
                kn5_3.nodes[n.parent].children.append(n.index)
        acd_3 = {"digital": dig_adv}
        plan_3 = kn5_classify.classify_kn5(kn5_3, ac_data=acd_3)
        hud_3 = kn5_hud.build_custom_ac_hud(
            kn5_3, plan_3, "display_synth3", ac_data=acd_3, car_key="synth3", donor_has_rearcam=True,
        )
        # All 3 panels (WHEEL + MAIN + RACELOGIC) stay LIVE on separate bands (RACELOGIC is NOT hijacked by rearcam!)
        self.assertEqual(hud_3["panel_count"], 3)
        self.assertEqual(hud_3["rearcam_nodes"], [])
        self.assertEqual([p["kind"] for p in hud_3["diagnostics"]["panels"]], ["WHEEL", "MAIN", "RACELOGIC"])
        # Distinct live state LED slots for pit/tc/abs/drs/lock
        led_uvs_3 = {ni: hud_3["led_uv_map"][ni] for ni in (6, 7, 8, 9, 10)}
        self.assertEqual(len(set(led_uvs_3.values())), 5)
        ws_3 = {w["name"] for w in kn5_hud.parse_bgui_widgets(hud_3["bgui_bytes"])}
        self.assertTrue({"Gear", "TurboBoost", "KERS", "LapTime", "LapDeltaBest", "LapTimeBest"}.issubset(ws_3))
        # Verify steering-wheel LCD UVs computed under rotated STEER_HR stay upright (+Y world -> low v)
        sw_a = next(a for a in plan_3.by_role["STEERINGWHEEL_CPIT"] if a.node_idx == 3)
        soff, squat = kn5_geometry.resolve_steer_pivot_ams2(kn5_3, [sw_a], plan_3.steer_pivot_ac)
        arrs_sw = kn5_geometry._extract_group_arrays(
            kn5_3, [sw_a], {0: "lcd.mtx"},
            pivot_offset_ams2=soff, pivot_quat_xyzw=squat,
            display_uv_rects={3: hud_3["panel_uv_rects"][3]},
            planar_lcd_uvs=True, display_node_kinds={3: "LCD"},
        )
        wp_sw = kn5_geometry.ac_to_ams2_transform(kn5_3.world_positions(sw_q))
        uv_sw = arrs_sw["uv_meb"]
        top_idx = int(np.argmax(wp_sw[:, 1]))
        bot_idx = int(np.argmin(wp_sw[:, 1]))
        self.assertLess(float(uv_sw[top_idx, 1]), float(uv_sw[bot_idx, 1]))

        # 2. Real Ginetta data.acd verification when installed
        gin_acd = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\Ginetta_G61_Evo\data.acd")
        if gin_acd.is_file():
            self.assertEqual(ac_data._derive_acd_key("Ginetta_G61_Evo"), b"194-196-57-40-222-190-19-112")
            unpacked = ac_data.unpack_acd(gin_acd)
            self.assertIn("digital_instruments.ini", unpacked)

    def test_f1_steer_lcd_submesh_filtering_and_rpmbar_steps(self):
        dig_ini_f1 = (
            "[ITEM_0]\nPARENT=STEER_HR\nPOSITION=0.0006, 0.056, 0.007\nTYPE=GEAR\nSIZE=0.015\nCOLOR=255,80,30\nFONT=digital_big_f138\nALIGN=CENTER\n"
            "[ITEM_1]\nPARENT=STEER_HR\nPOSITION=0.0095, 0.0565, 0.007\nTYPE=SPEED\nSIZE=0.0118\nCOLOR=255,80,30\nFONT=digital_big_f138\nALIGN=RIGHT\n"
            "[ITEM_2]\nPARENT=STEER_HR\nPOSITION=-0.0451, 0.0565, 0.007\nTYPE=FUEL\nSIZE=0.0118\nCOLOR=255,80,30\nFONT=digital_big_f138\nALIGN=RIGHT\n"
            "[ITEM_3]\nPARENT=STEER_HR\nPOSITION=-0.0085, 0.0565, 0.007\nTYPE=PLACE_HOLDER\nTEXT=F\nSIZE=0.0118\nCOLOR=255,80,30\nFONT=digital_big_f138\nALIGN=LEFT\n"
            "[KERS_LOAD_SERIE_0]\nPREFIX=LED_\nSTART_INDEX=0\nEND_INDEX=4\n"
            "[DRS_AVAILABLE_0]\nOBJECT_NAME=LED_DRS_0\n"
            "[DRS_ENABLED_0]\nOBJECT_NAME=LED_DRS_1\n"
            + "".join(
                f"[LED_{i}]\nOBJECT_NAME=LED_{i + 5}\nRPM_SWITCH={16500 + i * 100}\nEMISSIVE={'120,0,0' if i < 5 else '10,15,250'}\n"
                for i in range(10)
            )
        )
        dig_f1 = ac_data.parse_digital_instruments_ini(dig_ini_f1)
        self.assertEqual([x.upper() for x in dig_f1["kers_leds"]], ["LED_0", "LED_1", "LED_2", "LED_3", "LED_4"])
        blank_d = textures.dds_dxt1(np.full((8, 8, 4), 40, dtype=np.uint8))
        # Circular alpha-cutout LED dot texture (transparent corners, opaque center circle -> fill ~0.20)
        yy, xx = np.mgrid[0:32, 0:32].astype(np.float32) - 15.5
        dot_mask = (xx * xx + yy * yy) <= (7.5 ** 2)
        led_dot_rgba = np.zeros((32, 32, 4), dtype=np.uint8)
        led_dot_rgba[dot_mask] = [220, 220, 220, 255]
        steer_leds_d = textures.dds_encode(led_dot_rgba, has_alpha=True, compressed=False)
        mats_f1 = [
            kn5_read.Kn5Material(0, "INT_SteerLCD", "ksPerPixelReflection", 0, 0, 0, {}, [("txDiffuse", 0, "volante.dds")]),
            kn5_read.Kn5Material(1, "INT_SteerLCD_AT", "ksPerPixelAT", 0, 1, 0, {}, [("txDiffuse", 0, "steer_leds.dds")]),
            kn5_read.Kn5Material(2, "INT_SteerLCD_Leds", "ksPerPixelReflection", 1, 0, 0, {}, [("txDiffuse", 0, "steer_leds.dds")]),
        ]
        sw_dummy = self._dummy_node(2, 1, "STEER_HR")
        nodes_f1 = [
            kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True),
            self._dummy_node(1, 0, "COCKPIT_HR"),
            sw_dummy,
            self._quad_node(3, 2, "GEO_steer_SUB8", 0, [[-0.046, 0.048, 0.0], [0.046, 0.048, 0.0], [0.046, 0.064, 0.0], [-0.046, 0.064, 0.0]]),
            self._quad_node(4, 2, "GEO_steer_SUB9", 1, [[-0.061, 0.044, -0.001], [0.061, 0.044, -0.001], [0.061, 0.078, -0.001], [-0.061, 0.078, -0.001]]),
            self._quad_node(5, 2, "GEO_steer_SUB10", 2, [[0.012, 0.070, 0.0], [0.044, 0.070, 0.0], [0.044, 0.078, 0.0], [0.012, 0.078, 0.0]]),
        ]
        for i in range(15):
            x0 = 0.045 - i * 0.006
            nodes_f1.append(
                self._quad_node(
                    6 + i, 2, f"LED_{i}", 2,
                    [[x0 - 0.004, 0.070, 0.0], [x0 + 0.004, 0.070, 0.0], [x0 + 0.004, 0.078, 0.0], [x0 - 0.004, 0.078, 0.0]],
                )
            )
        nodes_f1.extend([
            self._quad_node(21, 2, "LED_DRS_0", 2, [[-0.055, 0.068, 0.0], [-0.051, 0.068, 0.0], [-0.051, 0.072, 0.0], [-0.055, 0.072, 0.0]]),
            self._quad_node(22, 2, "LED_DRS_1", 2, [[-0.055, 0.062, 0.0], [-0.051, 0.062, 0.0], [-0.051, 0.066, 0.0], [-0.055, 0.066, 0.0]]),
        ])
        kn5_f1 = kn5_read.Kn5File(
            Path("synth_f1.kn5"), 5, None,
            [kn5_read.Kn5Texture("volante.dds", 1, blank_d), kn5_read.Kn5Texture("steer_leds.dds", 1, steer_leds_d)],
            {"volante.dds": kn5_read.Kn5Texture("volante.dds", 1, blank_d), "steer_leds.dds": kn5_read.Kn5Texture("steer_leds.dds", 1, steer_leds_d)},
            mats_f1, nodes_f1, 0, b"", {},
        )
        for n in kn5_f1.nodes:
            if n.parent is not None:
                kn5_f1.nodes[n.parent].children.append(n.index)
        acd_f1 = {"digital": dig_f1, "specs": {"rev_limit": 18000}}

        self.assertEqual(kn5_classify.classify_display_node(kn5_f1, 3, ac_data=acd_f1), "LCD")
        self.assertEqual(kn5_classify.classify_display_node(kn5_f1, 4, ac_data=acd_f1), "")
        self.assertEqual(kn5_classify.classify_display_node(kn5_f1, 5, ac_data=acd_f1), "")
        # KERS LEDs (LED_0..4 -> node_idx 6..10) must NOT classify as RPM_LED
        for k_idx in range(6, 11):
            self.assertEqual(kn5_classify.classify_display_node(kn5_f1, k_idx, ac_data=acd_f1), "")
        # Shift LEDs (LED_5..14 -> node_idx 11..20) classify as RPM_LED; DRS LEDs -> WARN_LED
        for s_idx in range(11, 21):
            self.assertEqual(kn5_classify.classify_display_node(kn5_f1, s_idx, ac_data=acd_f1), "RPM_LED")
        self.assertEqual(kn5_classify.classify_display_node(kn5_f1, 21, ac_data=acd_f1), "WARN_LED")
        self.assertEqual(kn5_classify.classify_display_node(kn5_f1, 22, ac_data=acd_f1), "WARN_LED")

        plan_f1 = kn5_classify.classify_kn5(kn5_f1, ac_data=acd_f1)
        hud_f1 = kn5_hud.build_custom_ac_hud(kn5_f1, plan_f1, "display_synth_f1", ac_data=acd_f1, car_key="synth_f1")
        self.assertIsNotNone(hud_f1)
        self.assertEqual(hud_f1["rpm_range"], (16500.0, 17400.0))
        self.assertEqual(hud_f1["diagnostics"]["panels"][0]["nodes"], ["GEO_steer_SUB8"])
        self.assertEqual(hud_f1["diagnostics"]["rpm_led_nodes"]["SW"], [f"LED_{i}" for i in range(5, 15)])
        self.assertEqual(hud_f1["diagnostics"]["warn_led_nodes"].get("drs"), ["LED_DRS_0", "LED_DRS_1"])
        # Wide F1 screen keeps aspect-preserving height (224px band -> v_max <= 0.25)
        self.assertLessEqual(hud_f1["panel_uv_rects"][3][3], 0.25)

        ws = kn5_hud.parse_bgui_widgets(hud_f1["bgui_bytes"])
        rpm_bars = [w for w in ws if w["name"].startswith("RPMbar") and w["name"] != "RPMbarContainer"]
        self.assertEqual(len(rpm_bars), 10)
        self.assertTrue(all(w["argb"] == (255, 255, 255, 255) for w in rpm_bars))
        self.assertTrue(all(w["tex"] == "display_generic_light7_red.dds" for w in rpm_bars[:5]))
        self.assertTrue(all(w["tex"] == "display_generic_light7_blue.dds" for w in rpm_bars[5:]))
        self.assertTrue(all(abs(w["rect"][2] - w["rect"][3]) < 1e-3 for w in rpm_bars))
        led_offs = [w for w in ws if w["name"].startswith("display_led_off")]
        self.assertEqual(len(led_offs), 10)
        self.assertTrue(all(w["tex"] == "display_generic_light7_off.dds" for w in led_offs))

        t4_by_name = {w["name"]: w for w in ws if w["type"] == 4}
        self.assertTrue({"Gear", "Speed", "Fuel", "Text"}.issubset(t4_by_name.keys()))
        self.assertIn("font_display_generic_7seg.bfont", t4_by_name["Gear"]["font"])
        self.assertIn("font_display_generic_7seg.bfont", t4_by_name["Speed"]["font"])
        self.assertIn("font_display_generic_7seg.bfont", t4_by_name["Fuel"]["font"])
        self.assertIn("font_arial_bold_", t4_by_name["Text"]["font"])
        for wname, tw in t4_by_name.items():
            x, y, ww, hh = tw["rect"]
            self.assertNotEqual(tw["align"], 6, f"{wname} must not use broken align=6")
            self.assertGreaterEqual(x, 6.0 - 1e-3, wname)
            self.assertLessEqual(x + ww, 1024.0 - 6.0 + 1e-3, wname)
            self.assertGreaterEqual(y, 6.0 - 1e-3, wname)
            self.assertLessEqual(y + hh, 224.0 - 6.0 + 1e-3, wname)
            self.assertLessEqual(tw["scale"], 4.5, wname)
        self.assertLessEqual(t4_by_name["Gear"]["scale"], 3.0)

        # Verify circular 3D LED disc synthesis shrinks overlapping 8x8mm quad to ~4mm 12-gon disc
        led5_a = next(a for a in plan_f1.by_role["STEERINGWHEEL_CPIT"] if a.node_idx == 11)
        arrs_led = kn5_geometry._extract_group_arrays(
            kn5_f1, [led5_a], {2: "lcd_light.mtx"},
            rpm_led_uvs={11: hud_f1["led_uv_map"][11]},
            display_node_kinds={11: "RPM_LED"},
        )
        self.assertIsNotNone(arrs_led)
        self.assertEqual(len(arrs_led["tris"]), 12)
        self.assertLess(float(np.ptp(arrs_led["pos"][:, 0])), 0.0055)
        self.assertLess(float(np.ptp(arrs_led["pos"][:, 1])), 0.0055)

    def test_light_glow_mask_and_compact_flares(self):
        # 1. Textured/alpha-masked red light preserves dark housing (glow=0) and bright center (R>200)
        dot = np.zeros((32, 32, 4), dtype=np.uint8)
        dot[8:24, 8:24] = [240, 240, 240, 255]
        diff_b = textures.dds_encode(dot, has_alpha=True, compressed=False)
        conv = textures.ac_maps_to_ams2(
            diff_bytes=diff_b,
            props={"ksDiffuse": 0.4, "ksEmissive": (10.0, 0.0, 0.0)},
            ams_shader="vehicles_basic_lights_alphatest",
            keep_alpha=True,
            is_light=True,
            force_glow_rgb=(255, 18, 12),
            compressed=False,
        )
        glow_rgba = textures.decode_image_bytes(conv["glow"])
        self.assertIsNotNone(glow_rgba)
        self.assertLess(int(glow_rgba[0, 0, :3].max()), 10)
        self.assertGreater(int(glow_rgba[16, 16, 0]), 200)
        self.assertLess(int(glow_rgba[16, 16, 1]), 40)

        # 2. Alpha-tested / blended exterior light selects vehicles_basic_lights_alphatest
        mat_at = kn5_read.Kn5Material(0, "EXT_LIGHT_AT", "ksPerPixelAT", 0, 1, 0, {}, [])
        self.assertEqual(kn5_classify._choose_ams2_shader(mat_at, "LIGHTS", "BRAKE_L"), "vehicles_basic_lights_alphatest")

        # 3. 3cm rain light produces compact billboard flare (size <= 0.05) instead of 0.14m square
        rain_node = self._quad_node(
            1, 0, "RAIN_LIGHT", 0,
            [[-0.015, 0.30, -2.0], [0.015, 0.30, -2.0], [0.015, 0.33, -2.0], [-0.015, 0.33, -2.0]],
        )
        k_rain = kn5_read.Kn5File(
            Path("rain.kn5"), 5, None, [], {}, [mat_at],
            [kn5_read.Kn5Node(0, None, 0, 1, "ROOT", True), rain_node], 0, b"", {},
        )
        a_rain = kn5_classify.MeshAssignment(1, "RAIN_LIGHT", 0, "EXT_LIGHT_AT", 2, 4, "LIGHTS", "RAIN")
        _, rear_flares = kn5_build._build_lamp_flare_specs(k_rain, [a_rain])
        self.assertEqual(len(rear_flares), 1)
        self.assertLessEqual(rear_flares[0]["size"], 0.05)

    def test_dual_display_clone_and_zip_ginetta_stockcar_sandbox(self):
        import shutil
        import zipfile
        ams2_real = Path(r"D:\SteamLibrary\steamapps\common\Automobilista 2")
        cup_dir = ams2_real / "Vehicles" / "porsche_992_cup"
        cup_mod = ams2_real / "UserData" / "Mods" / "Porsche_992_Cup"
        if not (ams2_real.is_dir() and cup_dir.is_dir() and cup_mod.is_dir()):
            self.skipTest("AMS 2 Porsche_992_Cup mod not present on host")

        def make_clone_sandbox(root: Path):
            root.mkdir(parents=True, exist_ok=True)
            (root / "AMS2AVX.exe").write_bytes(b"")
            dst_car = root / "Vehicles" / "porsche_992_cup"
            dst_car.mkdir(parents=True, exist_ok=True)
            keep_exts = {".crd", ".vhf", ".bml", ".bin", ".meb", ".mtx", ".sdf", ".cdf", ".vdfm", ".rcf", ".xml", ".cfg", ".cdp", ".cdv", ".cgp", ".vdp"}
            for p in cup_dir.rglob("*"):
                if p.is_file() and p.suffix.lower() in keep_exts:
                    rel = p.relative_to(cup_dir)
                    (dst_car / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst_car / rel)
            shutil.copytree(cup_mod, root / "UserData" / "Mods" / "Porsche_992_Cup", dirs_exist_ok=True)

        gin_kn5 = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\Ginetta_G61_Evo\gineta_g61.kn5")
        if gin_kn5.is_file():
            with tempfile.TemporaryDirectory() as td:
                sb = Path(td) / "ams2"
                make_clone_sandbox(sb)
                rep = mod_swap.swap_mod_3d(
                    sb, gin_kn5, target_mode="clone",
                    car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                    clone_name="gineta_sb_test", clone_display="Ginetta Sandbox",
                    max_tex_dim=256,
                    import_all_skins=False, generate_lods=False, log=lambda *_: None,
                )
                car_out = Path(rep["out_dir"])
                from ams2kit import omvt
                cb_bytes = (car_out / "gineta_sb_test_Cockpit.bin").read_bytes()
                cb = cockpit.CockpitBin(cb_bytes)
                self.assertEqual(cb.get_string(cockpit.F_DISPLAY), "display_gineta_sb_test")
                _, cb_omvt_txt = omvt.unpack_bytes(cb_bytes, "gineta_sb_test_Cockpit.bin")
                self.assertIn("[ranges]", cb_omvt_txt)
                self.assertIn("RPMBar =", cb_omvt_txt)
                motec_p = car_out / "motecdisplay.bin"
                self.assertTrue(motec_p.is_file())
                # CRITICAL: motecdisplay.bin HRDF UID must match the CLONED car key, never the donor!
                self.assertEqual(
                    cockpit.parse(motec_p.read_bytes()).uid,
                    pak_tool.path_uid(r"vehicles\gineta_sb_test\motecdisplay.bin"),
                )
                _, m_omvt_txt = omvt.unpack_bytes(motec_p.read_bytes(), "motecdisplay.bin")
                self.assertIn("PITLIMITER = 0.5 0.5 0", m_omvt_txt)
                lcd_light_files = list(car_out.glob("*_lcd_light.mtx"))
                self.assertTrue(lcd_light_files)
                lcd_l_txt = lcd_light_files[0].read_text(encoding="utf-8")
                self.assertIn('<shaderparam name="additiveSelfIllumination" type="EPT_BOOL">\n    <value v="true" />', lcd_l_txt)
                self.assertIn('<shaderparam name="emissionStrength" type="EPT_F32">\n    <value v="1.5" />', lcd_l_txt)
                bgui_p = sb / "GUI" / "display_gineta_sb_test.bgui"
                self.assertTrue(bgui_p.is_file())
                self.assertTrue((sb / "GUI" / "display_gineta_sb_test.dds").is_file())
                g_ws = {w["name"]: w for w in kn5_hud.parse_bgui_widgets(bgui_p.read_bytes())}
                self.assertEqual(g_ws["Layer_page1"]["layer_state_idx"], 0)
                self.assertEqual(g_ws["Layer_on"]["layer_state_idx"], 1)
                self.assertEqual(g_ws["RPMbarContainer"]["layer_state_idx"], -1)
                # Zero donor display/dash meshes in CPIT & LODA VHF; AC steeringwheel & display present in both!
                cpit_vhf_txt = (car_out / "gineta_sb_test_Cockpit.vhf").read_text(encoding="utf-8").lower()
                ext_vhf_txt = (car_out / "gineta_sb_test.vhf").read_text(encoding="utf-8").lower()
                self.assertNotIn("porsche_992_cup_display", cpit_vhf_txt)
                self.assertNotIn("porsche_992_cup_display", ext_vhf_txt)
                self.assertIn("steeringwheel", cpit_vhf_txt)
                self.assertIn("steeringwheel", ext_vhf_txt)
                self.assertIn("kn5_gineta_g61_display_cpit.meb", cpit_vhf_txt)
                self.assertIn("kn5_gineta_g61_display_loda.meb", ext_vhf_txt)
                # Dual displays: SWDISPLAY + RPMLED_0..4 on steeringwheel (CPIT & LODA) AND RACELOGIC on display
                sw_meb = meb_read.parse((car_out / "kn5_gineta_g61_steeringwheel_cpit.meb").read_bytes(), "sw.meb")
                self.assertTrue(any(ib.material.lower().endswith("_lcd.mtx") for ib in sw_meb.ibufs))
                self.assertTrue(any(ib.material.lower().endswith("_lcd_light.mtx") for ib in sw_meb.ibufs))
                sw_loda_meb = meb_read.parse((car_out / "kn5_gineta_g61_steeringwheel_loda.meb").read_bytes(), "sw_loda.meb")
                self.assertTrue(any(ib.material.lower().endswith("_lcd.mtx") for ib in sw_loda_meb.ibufs))
                disp_meb = meb_read.parse((car_out / "kn5_gineta_g61_display_cpit.meb").read_bytes(), "disp.meb")
                self.assertTrue(any(ib.material.lower().endswith("_lcd.mtx") for ib in disp_meb.ibufs))
                self.assertTrue(rep["digital_summary"]["donor_dash_hidden"])
                # export_clone_zip includes GUI custom HUD files & uninstall_clone cleans them up
                zip_out = Path(td) / "gineta_sb_test.zip"
                mod_swap.export_clone_zip("gineta_sb_test", zip_out, sb, log=lambda *_: None)
                with zipfile.ZipFile(zip_out) as zf:
                    names = {n.replace("\\", "/").lower() for n in zf.namelist()}
                self.assertIn("gui/display_gineta_sb_test.bgui", names)
                self.assertIn("gui/display_gineta_sb_test.dds", names)
                self.assertIn("vehicles/gineta_sb_test/motecdisplay.bin", names)
                mod_swap.uninstall_clone("gineta_sb_test", sb, log=lambda *_: None)
                self.assertFalse((sb / "GUI" / "display_gineta_sb_test.bgui").exists())

        sc_ac_dir = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\stockcar_corolla_2026")
        sc_kn5 = sc_ac_dir / "stockcar2025.kn5"
        if not sc_kn5.is_file():
            sc_kn5 = Path(r"C:\Users\Usuario\Desktop\analizar\kn5 desencriptados\stockcar2025_decrypted.kn5")
        if sc_kn5.is_file():
            with tempfile.TemporaryDirectory() as td:
                sb = Path(td) / "ams2"
                make_clone_sandbox(sb)
                rep = mod_swap.swap_mod_3d(
                    sb, sc_kn5, ac_dir=(sc_ac_dir if sc_ac_dir.is_dir() else None),
                    target_mode="clone",
                    car_crd_rel="Vehicles/porsche_992_cup/porsche_992_cup.crd",
                    clone_name="stock_sb_test", clone_display="Stock Car Sandbox",
                    max_tex_dim=256,
                    import_all_skins=False, generate_lods=False, log=lambda *_: None,
                )
                car_out = Path(rep["out_dir"])
                cb = cockpit.CockpitBin((car_out / "stock_sb_test_Cockpit.bin").read_bytes())
                self.assertEqual(cb.get_string(cockpit.F_DISPLAY), "display_stock_sb_test")
                self.assertEqual(
                    cockpit.parse((car_out / "motecdisplay.bin").read_bytes()).uid,
                    pak_tool.path_uid(r"vehicles\stock_sb_test\motecdisplay.bin"),
                )
                self.assertTrue((sb / "GUI" / "display_stock_sb_test.bgui").is_file())
                self.assertTrue((sb / "GUI" / "display_stock_sb_test.dds").is_file())
                s_ws = {w["name"]: w for w in kn5_hud.parse_bgui_widgets((sb / "GUI" / "display_stock_sb_test.bgui").read_bytes())}
                self.assertEqual(s_ws["RPMbarContainer"]["layer_state_idx"], -1)
                self.assertNotIn("porsche_992_cup_display", (car_out / "stock_sb_test_Cockpit.vhf").read_text(encoding="utf-8").lower())
                self.assertNotIn("porsche_992_cup_display", (car_out / "stock_sb_test.vhf").read_text(encoding="utf-8").lower())
                # Dual displays across distinct UV bands + MIRRORFT uses dedicated mirror.mtx
                sw_meb = meb_read.parse(next(car_out.glob("*steeringwheel_cpit*.meb")).read_bytes(), "sw.meb")
                disp_meb = meb_read.parse(next(car_out.glob("*_display_cpit*.meb")).read_bytes(), "disp.meb")
                int_mebs = [meb_read.parse(p.read_bytes(), p.name) for p in sorted(car_out.glob("*_interior_cpit*.meb"))]
                sw_lcd_idx = next(i for i, ib in enumerate(sw_meb.ibufs) if ib.material.lower().endswith("_lcd.mtx"))
                disp_lcd_idx = next(i for i, ib in enumerate(disp_meb.ibufs) if ib.material.lower().endswith("_lcd.mtx"))
                sw_uvs = np.asarray(sw_meb.decoded(3, 0), dtype=np.float64)
                disp_uvs = np.asarray(disp_meb.decoded(3, 0), dtype=np.float64)
                sw_v = sw_uvs[np.asarray(sw_meb.ibufs[sw_lcd_idx].indices), 1]
                disp_v = disp_uvs[np.asarray(disp_meb.ibufs[disp_lcd_idx].indices), 1]
                self.assertLess(float(sw_v.max()), 0.45)
                self.assertGreater(float(disp_v.min()), 0.44)
                int_mats = [ib.material.lower() for im in int_mebs for ib in im.ibufs]
                self.assertTrue(any(m.endswith("_mirror.mtx") for m in int_mats))
                self.assertTrue(any("telaft" in m for m in int_mats))


class TestP0P3RegressionSuite(unittest.TestCase):
    def test_ac_to_ams2_transform_and_negative_det_winding(self):
        from ams2kit.kn5 import kn5_geometry as G
        from ams2kit.mesh import meb_write

        pt = G.ac_to_ams2_transform((1.0, 2.0, 3.0), graphics_offset=(0.0, 0.1, -0.2))
        self.assertAlmostEqual(pt[0], 1.0, places=5)
        self.assertAlmostEqual(pt[1], 2.1, places=5)
        self.assertAlmostEqual(pt[2], -2.8, places=5)

        vec = G.ac_to_ams2_transform((0.0, 0.0, 1.0), graphics_offset=(5.0, 5.0, 5.0), is_vector=True)
        self.assertEqual(vec, (0.0, 0.0, -1.0))

        pos = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
        nrm = np.array([[0.0, 0.0, -1.0], [0.0, 0.0, -1.0], [0.0, 0.0, -1.0]], dtype=np.float32)
        tris = [0, 1, 2]
        p2, n2, t2 = meb_write.fix_winding_for_transform(pos, nrm, tris, det_m=-1.0)
        self.assertEqual(tuple(t2), (0, 2, 1))
        self.assertEqual(len(p2), len(pos))
        self.assertAlmostEqual(float(n2[0][2]), -1.0, places=5)

    def test_meb_uv_unclamped_and_uv1_roundtrip(self):
        from ams2kit.mesh import meb_read, meb_write

        pos = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
        nrm = np.array([[0.0, 0.0, 1.0]] * 3, dtype=np.float32)
        tan = np.array([[1.0, 0.0, 0.0]] * 3, dtype=np.float32)
        binrm = np.array([[0.0, 1.0, 0.0]] * 3, dtype=np.float32)
        uv0 = np.array([[0.0, 0.0], [6.5, 0.0], [0.0, -3.25]], dtype=np.float32)
        uv1 = np.array([[0.0, 0.0], [12.0, 4.0], [2.0, 8.0]], dtype=np.float32)
        m = meb_write.build_static_mesh(
            "uv_test.meb", "UV_TEST", pos, nrm, tan, binrm, uv0, [("mat.mtx", np.array([0, 1, 2], dtype=np.uint32))],
            uv1s=uv1,
        )
        raw = meb_write.serialize(m, "uv_test.meb")
        parsed = meb_read.parse(raw, "uv_test.meb")
        dec_uv0 = np.asarray(parsed.decoded(3, 0), dtype=np.float32)
        dec_uv1 = np.asarray(parsed.decoded(3, 1), dtype=np.float32)
        self.assertAlmostEqual(float(dec_uv0[1, 0]), 6.5, places=4)
        self.assertAlmostEqual(float(dec_uv0[2, 1]), -3.25, places=4)
        self.assertAlmostEqual(float(dec_uv1[1, 0]), 12.0, places=4)

    def test_txmaps_split_and_decimate_guard(self):
        from ams2kit import textures
        from ams2kit.kn5 import kn5_decimate

        maps = np.zeros((64, 64, 4), dtype=np.uint8)
        maps[..., 0] = 200
        maps[:32, :, 0] = 140
        maps[..., 1] = 120
        maps[:32, :, 1] = 80
        maps[..., 2] = 64
        maps[:32, :, 2] = 180
        spec_dds, fres_dds, refl_mean = textures.convert_txmaps_to_ams2(
            maps, props={"ksSpecular": 0.9, "ksSpecularEXP": 60.0, "fresnelMaxLevel": 0.8}, ams_shader="bodywork2", compressed=False,
        )
        self.assertGreater(len(spec_dds), 128)
        self.assertIsNotNone(fres_dds)
        self.assertGreater(len(fres_dds), 128)
        self.assertGreater(refl_mean, 0.2)

        pos = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0]], dtype=np.float32)
        nrm = np.tile(np.array([[0, 0, 1]], dtype=np.float32), (4, 1))
        uv = np.zeros((4, 2), dtype=np.float32)
        tris = np.array([[0, 1, 2], [1, 3, 2]], dtype=np.uint32)
        tm = np.zeros(2, dtype=np.int32)
        for tag in ("cpit", "loda", "lodb"):
            out = kn5_decimate.decimate_arrays(pos, nrm, uv, tris, tm, 0.25, lod_tag=tag)
            self.assertEqual(len(out[3]), 2, f"{tag} must never decimate")


class TestDriverBabAndCameraAlignment(unittest.TestCase):
    @staticmethod
    def _build_synthetic_bab() -> bytes:
        """Build a synthetic `.bab` binary containing all 8 root bones + spine/neck/head + arms + IK goals."""
        buf = bytearray(b"BAB0_HEADER_" + b"\x00" * 16)

        def _append_bone(name: str, tx: float, ty: float, tz: float, q=(1.0, 0.0, 0.0, 0.0)):
            tok = name.encode("ascii")
            buf.extend(struct.pack("<I", len(tok)))
            buf.extend(tok)
            while len(buf) % 4 != 0:
                buf.append(0)
            buf.extend(struct.pack("<4f3f3f2I", q[0], q[1], q[2], q[3], tx, ty, tz, 0.0, 1.0, 1.0, 0x3F800000, 0))

        # 3 clips (1PV, 1PV roll, 3PV) with different root counts matching real vanilla .bab layouts
        for clip_i, hips_y in enumerate((0.296, 0.310, 0.339)):
            _append_bone("translation_main", 0.0, 0.0, 0.0)
            _append_bone("body_L_hand_ikgoal", 0.14, 0.59, -0.43)
            _append_bone("body_R_hand_ikgoal", -0.14, 0.59, -0.43)
            _append_bone("seatbelts_root", 0.0, 0.0, 0.0)
            _append_bone("hans_root", 0.0, 0.0, 0.0)
            _append_bone("seatbelts_rshoulder_01", -0.1, 0.5, -0.2)
            _append_bone("seatbelts_lshoulder_01", 0.1, 0.5, -0.2)
            _append_bone("seatbelts_rwaist_01", -0.1, 0.3, -0.4)
            _append_bone("seatbelts_lwaist_01", 0.1, 0.3, -0.4)
            _append_bone("body_hips", 0.0, hips_y, -0.509)
            _append_bone("body_spine_1", 0.0, 0.08, 0.08)
            _append_bone("body_spine_2", 0.0, 0.07, 0.09)
            _append_bone("body_spine_3", 0.0, 0.06, 0.09)
            _append_bone("body_spine_4", 0.0, 0.05, 0.08)
            _append_bone("body_spine_5", 0.0, 0.05, 0.07)
            _append_bone("body_neck_1", 0.0, 0.04, 0.03)
            _append_bone("body_neck_2", 0.0, 0.03, 0.02)
            _append_bone("body_head", 0.0, -0.062, 0.002)
            _append_bone("body_L_shoulder", 0.12, 0.0, -0.03)
            _append_bone("body_L_arm", 0.02, -0.01, -0.12)
            _append_bone("body_L_forearm", 0.01, -0.01, -0.10)
            _append_bone("body_L_hand", -0.01, -0.01, -0.08)
            _append_bone("body_R_shoulder", -0.12, 0.0, -0.03)
            _append_bone("body_R_arm", -0.02, -0.01, -0.12)
            _append_bone("body_R_forearm", -0.01, -0.01, -0.10)
            _append_bone("body_R_hand", 0.01, -0.01, -0.08)
        return bytes(buf)

    @staticmethod
    def _build_synthetic_knh(bones: list[tuple[str, tuple[float, float, float]]]) -> bytes:
        """Build a minimal binary AC `driver_base_pos.knh` with flat child bones under root."""
        buf = bytearray()

        def _mat(tx, ty, tz):
            return struct.pack(
                "<16f",
                1.0, 0.0, 0.0, 0.0,
                0.0, 1.0, 0.0, 0.0,
                0.0, 0.0, 1.0, 0.0,
                tx, ty, tz, 1.0,
            )

        root_tok = b"DRIVER:DRIVER"
        buf.extend(struct.pack("<I", len(root_tok)) + root_tok + _mat(0.0, 0.0, 0.0) + struct.pack("<I", len(bones)))
        for bname, (x, y, z) in bones:
            tok = bname.encode("utf-8")
            buf.extend(struct.pack("<I", len(tok)) + tok + _mat(x, y, z) + struct.pack("<I", 0))
        return bytes(buf)

    def test_driver_bab_reposition_all_8_roots_and_fk(self):
        from ams2kit.kn5 import driver_bab

        bab = self._build_synthetic_bab()
        before = driver_bab.measure_driver_bab_fk(bab)
        self.assertIsNotNone(before)

        delta = (0.05, -0.04, -0.27)
        shifted, stats = driver_bab.reposition_driver_bab(bab, delta, return_stats=True)
        self.assertEqual(len(shifted), len(bab))
        for rb in driver_bab.DRIVER_ROOT_BONES:
            self.assertEqual(stats.get(rb), 3, f"expected 3 clips shifted for root {rb}")

        after = driver_bab.measure_driver_bab_fk(shifted)
        self.assertIsNotNone(after)
        for key in ("hips_1pv", "hips_3pv", "head_1pv", "head_3pv", "hands_mid_1pv", "ik_mid_1pv"):
            for ax in range(3):
                self.assertAlmostEqual(after[key][ax] - before[key][ax], delta[ax], places=5, msg=f"{key}[{ax}]")

    def test_driver_bab_real_formula_reiza_and_f138_knh(self):
        from ams2kit import paks
        from ams2kit.kn5 import ac_data, driver_bab, kn5_classify, kn5_read

        fr_bff = Path(r"D:\SteamLibrary\steamapps\common\Automobilista 2\Pakfiles\Vehicles\Formula_Reiza.bff")
        f138_dir = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\ks_ferrari_f138")
        f138_kn5 = f138_dir / "ks_ferrari_f138.kn5"
        if not (fr_bff.is_file() and f138_kn5.is_file()):
            self.skipTest("Formula_Reiza.bff or ks_ferrari_f138 absent on this host")

        with paks.PakReader(fr_bff) as r:
            bab_k = next(p for p in r.paths if p.lower().endswith("formula_reiza.bab"))
            fr_bab = r.read(bab_k)

        acd = ac_data.load_ac_data(f138_dir)
        self.assertIn("head_ac", acd.get("driver_knh", {}))
        kn5 = kn5_read.parse_kn5(f138_kn5)
        plan = kn5_classify.classify_kn5(kn5, ac_data=acd)
        self.assertIn("head", plan.driver_knh_ams2)

        delta, diag = driver_bab.compute_driver_delta_from_bab(plan, fr_bab)
        self.assertEqual(diag["method"], "knh_head_hands_blend")
        shifted, stats = driver_bab.reposition_driver_bab(fr_bab, delta, return_stats=True)
        for rb in driver_bab.DRIVER_ROOT_BONES:
            self.assertGreaterEqual(stats.get(rb, 0), 4, f"root {rb} not shifted")

        after = driver_bab.measure_driver_bab_fk(shifted)
        self.assertLess(after["head_3pv"][2], -0.25)
        self.assertAlmostEqual(after["head_3pv"][2], plan.driver_knh_ams2["head"][2], delta=0.06)
        self.assertAlmostEqual(after["head_3pv"][1], plan.driver_knh_ams2["head"][1], delta=0.05)
        self.assertAlmostEqual(after["hands_mid_1pv"][2], plan.driver_knh_ams2["hands_mid"][2], delta=0.06)

    def test_parse_driver_knh_and_ginetta_eye_x_guard(self):
        from ams2kit.kn5 import ac_data, kn5_classify, kn5_read

        knh_raw = self._build_synthetic_knh([
            ("DRIVER:RIG_Pelvis", (0.20, 0.30, 0.10)),
            ("DRIVER:RIG_Head", (0.20, 0.85, -0.12)),
            ("DRIVER:RIG_HAND_L", (0.36, 0.57, 0.42)),
            ("DRIVER:RIG_HAND_R", (0.04, 0.57, 0.42)),
        ])
        parsed_knh = ac_data.parse_driver_knh(knh_raw)
        self.assertAlmostEqual(parsed_knh["head_ac"][1], 0.85, places=4)
        self.assertAlmostEqual(parsed_knh["hands_mid_ac"][0], 0.20, places=4)
        self.assertEqual(ac_data.parse_driver_knh(b"bad"), {})

        gin_kn5 = Path(r"D:\SteamLibrary\steamapps\common\assettocorsa\content\cars\Ginetta_G61_Evo\gineta_g61.kn5")
        if gin_kn5.is_file():
            acd = ac_data.load_ac_data(gin_kn5.parent)
            kn5 = kn5_read.parse_kn5(gin_kn5)
            plan = kn5_classify.classify_kn5(kn5, ac_data=acd)
            self.assertEqual(plan.drive_side, "LHD")
            self.assertGreater(plan.eye_ams2[0], 0.15)
            self.assertTrue(any("DRIVEREYES.x" in w for w in plan.warnings))

    def test_retarget_cgp_bin_and_clear_crd_variants(self):
        from ams2kit import cockpit, omvt, pak_tool
        from ams2kit.kn5 import vanilla_clone

        # Build a valid full 304B Q02 v5 HRDF buffer usable as a .cgp container
        cgp_txt = "\n".join([
            "[cockpit]",
            "version = 5",
            "id = 0011223344556677",
            "gear_shifter = ",
            "model = donor.vhf",
            "display = ",
            "cockpit_camera = 0.0 0.76 -0.02",
            "rear_camera = 0.0 1.17 0.60",
            "shotgun_camera = 0.0 0.0 0.0",
        ]) + "\n"
        raw_cgp = omvt.cockpit_bin.pack_bytes(cgp_txt)
        cb0 = cockpit.parse(raw_cgp)
        struct.pack_into("<3f", cb0.data, cockpit.CGP_BUMPER_CAM, 0.0, 0.63, -2.04)
        struct.pack_into("<3f", cb0.data, cockpit.CGP_BONNET_CAM, 0.0, 0.76, -1.42)
        struct.pack_into("<3f", cb0.data, cockpit.CGP_ONBOARD_SIDE_CAM, -0.35, 0.85, 0.13)
        struct.pack_into("<3f", cb0.data, cockpit.CGP_TCAM_ROOF_CAM, 0.0, 1.13, 0.06)
        struct.pack_into("<3f", cb0.data, cockpit.CGP_HIGH_TCAM_CAM, 0.0, 1.31, -0.20)
        in_cgp = cb0.to_bytes()

        out_cgp = cockpit.retarget_cgp_bin(
            in_cgp,
            "my_f138",
            driver_delta=(0.0, -0.04, -0.27),
            bonnet_pos_ams2=(0.0, 0.80, -0.21),
            bumper_pos_ams2=(0.0, 0.80, -3.00),
            body_max_y=1.12,
        )
        cb1 = cockpit.parse(out_cgp)
        self.assertEqual(cb1.uid, pak_tool.path_uid(r"vehicles\my_f138\my_f138.cgp"))
        tcam = struct.unpack_from("<3f", cb1.data, cockpit.CGP_TCAM_ROOF_CAM)
        htcam = struct.unpack_from("<3f", cb1.data, cockpit.CGP_HIGH_TCAM_CAM)
        side = struct.unpack_from("<3f", cb1.data, cockpit.CGP_ONBOARD_SIDE_CAM)
        bon = struct.unpack_from("<3f", cb1.data, cockpit.CGP_BONNET_CAM)
        self.assertGreaterEqual(tcam[1], 1.17 - 1e-5)  # clamped above body_max_y (1.12 + 0.05)
        self.assertAlmostEqual(tcam[2], 0.06 - 0.27, places=4)
        self.assertAlmostEqual(htcam[2], -0.20 - 0.27, places=4)
        self.assertAlmostEqual(side[2], 0.13 - 0.27, places=4)
        self.assertAlmostEqual(bon[2], -0.21, places=4)

        donor_crd = """<?xml version="1.0"?>
<Reflection>
    <class name="VehicleDetails" base="BPersistent">
        <prop name="Name" type="String" />
        <prop name="XLASTID" type="U32" />
        <prop name="Vehicle Variant Oval" type="String" />
        <prop name="Vehicle Variant High Downforce Track" type="String" />
        <prop name="Cockpit properties" type="String" />
    </class>
    <data class="VehicleDetails" id="0x1">
        <prop name="Name" data="Formula_Reiza" />
        <prop name="XLASTID" data="100" />
        <prop name="Vehicle Variant Oval" data="Formula_Reiza_LD" />
        <prop name="Vehicle Variant High Downforce Track" data="Formula_Reiza_HD" />
        <prop name="Cockpit properties" data="Formula_Reiza_Cockpit.bin" />
    </data>
</Reflection>"""
        kn5_crd = vanilla_clone.build_clone_crd(
            donor_crd, "F138_Mod", "F138 Mod", "f138_mod", "F138_Mod_Cockpit.bin", 565, keep_exhaust=False,
        )
        self.assertIn('<prop name="Vehicle Variant Oval" data=""', kn5_crd)
        self.assertIn('<prop name="Vehicle Variant High Downforce Track" data=""', kn5_crd)
        self.assertNotIn("Formula_Reiza_HD", kn5_crd)
        self.assertNotIn("Formula_Reiza_LD", kn5_crd)

    def test_caliper_meb_has_full_texcoord_streams(self):
        from ams2kit.kn5 import kn5_geometry as G
        from ams2kit.mesh import meb_read, meb_write

        arrs = {
            "pos": np.array([[0.0, 0.0, 0.0], [0.2, 0.0, 0.0], [0.0, 0.2, 0.0]], dtype=np.float32),
            "nrm": np.array([[0.0, 0.0, 1.0]] * 3, dtype=np.float32),
            "uv_meb": np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
            "tris": np.array([[0, 1, 2]], dtype=np.int64),
            "tri_mat": np.array([0], dtype=np.int64),
            "mats": [r"vehicles\test\caliper.mtx"],
        }
        m = G.build_meb_from_arrays(arrs, "test_caliper_lf_loda.meb", "TEST_CALIPER_LF_LODA", role_kind="caliper", encrypt_pos=False)
        smap = {(s.semantic, s.index): s.fmt for s in m.streams}
        self.assertEqual(smap.get((3, 0)), 1)
        self.assertEqual(smap.get((3, 2)), 1)
        self.assertEqual(smap.get((3, 3)), 0)
        self.assertEqual(smap.get((3, 4)), 1)
        raw = meb_write.serialize(m, "test_caliper_lf_loda.meb")
        parsed = meb_read.parse(raw, "test_caliper_lf_loda.meb")
        probs, _ = meb_read.check(parsed)
        self.assertEqual(probs, [])

    def test_steering_wheel_flat_shared_matrix_no_hierarchy(self):
        from ams2kit.kn5 import kn5_vhf

        parts_cpit = [
            {"name": "F309_STEERINGWHEEL1_CPIT", "filename": r"vehicles\c\c_sw1_cpit.meb", "sphere": (0.0, 0.0, 0.0, 0.2)},
            {"name": "F309_STEERINGWHEEL2_CPIT", "filename": r"vehicles\c\c_sw2_cpit.meb", "sphere": (0.0, 0.0, 0.0, 0.2)},
        ]
        cp_xml = kn5_vhf.build_cockpit_vhf("F309_Test", [{
            "name": "F309_STEERINGWHEEL_CPIT",
            "filename": parts_cpit[0]["filename"],
            "sphere": (0.0, 0.0, 0.0, 0.2),
            "offset": (0.0, 0.5, -0.5),
            "quat": (0.0, 0.0, 0.0, 1.0),
            "userflags": 2147483696,
            "flat_shared_matrix": True,
            "parts": parts_cpit,
        }])
        root_cp = ET.fromstring(cp_xml).find("NODE")
        self.assertEqual(root_cp.attrib["matrices"], "2")
        self.assertEqual(root_cp.attrib["subobjects"], "2")
        objs = root_cp.findall("NODE")
        self.assertEqual([n.attrib["type"] for n in objs], ["OBJECT", "OBJECT"])
        self.assertEqual([n.attrib["Name"] for n in objs], ["F309_STEERINGWHEEL_CPIT", "F309_STEERINGWHEEL_P2_CPIT"])
        self.assertEqual([n.attrib["MatrixNumber"] for n in objs], ["1", "1"])

        parts_ext = [
            {"name": "F309_STEERINGWHEEL1_LODA", "filename": r"vehicles\c\c_sw1_loda.meb", "sphere": (0.0, 0.0, 0.0, 0.2)},
            {"name": "F309_STEERINGWHEEL2_LODA", "filename": r"vehicles\c\c_sw2_loda.meb", "sphere": (0.0, 0.0, 0.0, 0.2)},
        ]
        ext_xml = kn5_vhf.build_exterior_vhf("F309_Test", [{
            "name": "F309_STEERINGWHEEL_LOD0",
            "offset": (0.0, 0.5, -0.5),
            "quat": (0.0, 0.0, 0.0, 1.0),
            "userflags": 32,
            "flat_shared_matrix": True,
            "lods": [{
                "name": "F309_STEERINGWHEEL_LODA",
                "filename": parts_ext[0]["filename"],
                "sphere": (0.0, 0.0, 0.0, 0.2),
                "parts": parts_ext,
            }],
        }])
        root_ex = ET.fromstring(ext_xml).find("NODE")
        self.assertEqual(root_ex.attrib["matrices"], "2")
        self.assertEqual(root_ex.attrib["subobjects"], "2")
        lods = root_ex.findall("NODE")
        self.assertEqual([n.attrib["type"] for n in lods], ["LOD", "LOD"])
        self.assertEqual([n.attrib["Name"] for n in lods], ["F309_STEERINGWHEEL_LOD0", "F309_STEERINGWHEEL_P2_LOD0"])
        self.assertEqual([n.attrib["MatrixNumber"] for n in lods], ["1", "1"])
        for lod_el in lods:
            self.assertEqual([c.attrib["type"] for c in lod_el.findall("NODE")], ["OBJECT"])

    def test_knh_validation_rejects_corrupt_hands_uses_steer_grips(self):
        from types import SimpleNamespace
        from ams2kit.kn5 import driver_bab

        # Use realistic human arm proportions (L1=0.26, L2=0.24 -> 0.50m reach)
        buf = bytearray(b"BAB0_HEADER_" + b"\x00" * 16)
        for _clip_i, hips_y in enumerate((0.296, 0.310, 0.339)):
            for bname, tx, ty, tz in (
                ("translation_main", 0.0, 0.0, 0.0),
                ("body_L_hand_ikgoal", 0.14, 0.52, -0.45),
                ("body_R_hand_ikgoal", -0.14, 0.52, -0.45),
                ("seatbelts_root", 0.0, 0.0, 0.0),
                ("hans_root", 0.0, 0.0, 0.0),
                ("seatbelts_rshoulder_01", -0.1, 0.5, -0.2),
                ("seatbelts_lshoulder_01", 0.1, 0.5, -0.2),
                ("seatbelts_rwaist_01", -0.1, 0.3, -0.4),
                ("seatbelts_lwaist_01", 0.1, 0.3, -0.4),
                ("body_hips", 0.0, hips_y, 0.0),
                ("body_spine_1", 0.0, 0.08, 0.0),
                ("body_spine_2", 0.0, 0.07, 0.0),
                ("body_spine_3", 0.0, 0.06, 0.0),
                ("body_spine_4", 0.0, 0.05, 0.0),
                ("body_spine_5", 0.0, 0.05, 0.0),
                ("body_neck_1", 0.0, 0.04, 0.0),
                ("body_neck_2", 0.0, 0.03, 0.0),
                ("body_head", 0.0, -0.06, 0.0),
                ("body_L_shoulder", 0.12, -0.02, -0.02),
                ("body_L_arm", 0.04, -0.02, -0.04),
                ("body_L_forearm", -0.01, -0.05, -0.265),
                ("body_L_hand", -0.01, 0.02, -0.245),
                ("body_R_shoulder", -0.12, -0.02, -0.02),
                ("body_R_arm", -0.04, -0.02, -0.04),
                ("body_R_forearm", 0.01, -0.05, -0.265),
                ("body_R_hand", 0.01, 0.02, -0.245),
            ):
                tok = bname.encode("ascii")
                buf.extend(struct.pack("<I", len(tok)) + tok)
                while len(buf) % 4 != 0:
                    buf.append(0)
                buf.extend(struct.pack("<4f3f3f2I", 1.0, 0.0, 0.0, 0.0, tx, ty, tz, 0.0, 1.0, 1.0, 0x3F800000, 0))
        bab = bytes(buf)
        plan = SimpleNamespace(
            drive_side="CENTER",
            eye_ams2=(-0.008, 0.691, -0.045),
            steer_pivot_ac=None,
            graphics_offset=(0.0, 0.0, 0.0),
            driver_pos_ams2=None,
            steer_grips_ams2={
                "left": (0.114, 0.501, -0.580),
                "right": (-0.114, 0.501, -0.580),
                "mid": (0.0, 0.501, -0.580),
                "width": 0.228,
            },
            # Corrupt KNH: head 26 cm ahead of eye_ams2 and hands 20 cm ahead of steering wheel grips
            driver_knh_ams2={
                "head": (-0.002, 0.608, -0.309),
                "hand_l": (0.126, 0.450, -0.780),
                "hand_r": (-0.137, 0.424, -0.789),
                "hands_mid": (-0.005, 0.437, -0.785),
            },
        )
        delta, diag = driver_bab.compute_driver_delta_from_bab(plan, bab)
        self.assertFalse(diag["knh_head_valid"])
        self.assertFalse(diag["knh_hands_valid"])
        self.assertIsNotNone(diag["target_hand_l"])
        self.assertAlmostEqual(diag["target_hand_l"][2], -0.500, delta=0.002)

        patched = driver_bab.reposition_and_retarget_driver_bab(
            bab, delta, hand_err_l=diag["hand_err_l"], hand_err_r=diag["hand_err_r"],
        )
        fk_after = driver_bab.measure_driver_bab_fk(patched)
        for ax in range(3):
            self.assertAlmostEqual(fk_after["hand_l_1pv"][ax], diag["target_hand_l"][ax], delta=0.003)
            self.assertAlmostEqual(fk_after["hand_r_1pv"][ax], diag["target_hand_r"][ax], delta=0.003)

    def test_retarget_driver_arms_bab_analytical_ik(self):
        import math
        from ams2kit.kn5 import driver_bab

        buf = bytearray(b"BAB0_HEADER_" + b"\x00" * 16)

        def _append_static(name: str, tx: float, ty: float, tz: float, q=(1.0, 0.0, 0.0, 0.0)):
            tok = name.encode("ascii")
            buf.extend(struct.pack("<I", len(tok)) + tok)
            while len(buf) % 4 != 0:
                buf.append(0)
            buf.extend(struct.pack("<4f3f3f2I", q[0], q[1], q[2], q[3], tx, ty, tz, 0.0, 1.0, 1.0, 0x3F800000, 0))

        def _append_anim(name: str, chan: int, frames: list[tuple[float, ...]]):
            tok = name.encode("ascii")
            buf.extend(struct.pack("<5II", 1, chan, len(frames), 0, 0, len(tok)) + tok)
            while len(buf) % 4 != 0:
                buf.append(0)
            buf.extend(struct.pack("<f", 1.0 / 30.0))
            fmt = "<3f" if chan == 0 else "<4f"
            for row in frames:
                buf.extend(struct.pack(fmt, *row))

        # Build synthetic 1-clip .bab with realistic arm geometry & 11 steering frames
        _append_static("body_hips", 0.0, 0.30, 0.0)
        _append_static("body_spine_1", 0.0, 0.15, 0.0)
        _append_static("body_head", 0.0, 0.25, 0.0)
        _append_static("body_L_shoulder", 0.10, 0.0, -0.02)
        _append_static("body_L_arm", 0.08, 0.0, -0.02)
        _append_static("body_L_forearm", 0.0, -0.10, -0.24)
        _append_static("body_L_hand", 0.0, 0.08, -0.22)
        _append_static("body_R_shoulder", -0.10, 0.0, -0.02)
        _append_static("body_R_arm", -0.08, 0.0, -0.02)
        _append_static("body_R_forearm", 0.0, -0.10, -0.24)
        _append_static("body_R_hand", 0.0, 0.08, -0.22)
        _append_static("translation_main", 0.0, 0.0, 0.0)
        # Matching static IK goal = (+-0.18, 0.43, -0.50)
        _append_static("body_L_hand_ikgoal", 0.18, 0.43, -0.50)
        _append_static("body_R_hand_ikgoal", -0.18, 0.43, -0.50)

        n_fr = 11
        l_arm_q = [(math.cos(0.05 * math.sin(i * 0.5)), 0.0, math.sin(0.05 * math.sin(i * 0.5)), 0.0) for i in range(n_fr)]
        r_arm_q = [(math.cos(0.05 * math.cos(i * 0.5)), 0.0, math.sin(0.05 * math.cos(i * 0.5)), 0.0) for i in range(n_fr)]
        id_q = [(1.0, 0.0, 0.0, 0.0)] * n_fr

        # Compute exact original IK goal trajectory from FK
        def _fk_fr(side: str, f: int):
            q = (1.0, 0.0, 0.0, 0.0)
            px = py = pz = 0.0
            sx = 1.0 if side == "L" else -1.0
            arm_q = l_arm_q[f] if side == "L" else r_arm_q[f]
            for bn, pos_v, q_v in (
                ("body_hips", (0.0, 0.30, 0.0), (1, 0, 0, 0)),
                ("body_spine_1", (0.0, 0.15, 0.0), (1, 0, 0, 0)),
                (f"body_{side}_shoulder", (0.10 * sx, 0.0, -0.02), (1, 0, 0, 0)),
                (f"body_{side}_arm", (0.08 * sx, 0.0, -0.02), arm_q),
                (f"body_{side}_forearm", (0.0, -0.10, -0.24), (1, 0, 0, 0)),
                (f"body_{side}_hand", (0.0, 0.08, -0.22), (1, 0, 0, 0)),
            ):
                rx, ry, rz = driver_bab._qrot(q, pos_v)
                px += rx; py += ry; pz += rz
                q = driver_bab._qmul(q, q_v)
            return (px, py, pz)

        _append_anim("body_L_arm", 1, l_arm_q)
        _append_anim("body_L_forearm", 1, id_q)
        _append_anim("body_L_hand", 1, id_q)
        _append_anim("body_L_hand_ikgoal", 0, [_fk_fr("L", f) for f in range(n_fr)])
        _append_anim("body_R_arm", 1, r_arm_q)
        _append_anim("body_R_forearm", 1, id_q)
        _append_anim("body_R_hand", 1, id_q)
        _append_anim("body_R_hand_ikgoal", 0, [_fk_fr("R", f) for f in range(n_fr)])

        raw_bab = bytes(buf)
        before_fk = driver_bab.measure_driver_bab_fk(raw_bab)
        err_l = (0.03, 0.04, 0.05)
        err_r = (-0.03, 0.04, 0.05)
        out_bab, st = driver_bab.retarget_driver_arms_bab(raw_bab, err_l, err_r, return_stats=True)
        self.assertEqual(st["static_sides"], 2)
        self.assertEqual(st["anim_frames"], 22)
        self.assertLess(st["max_residual"], 0.002)

        after_fk = driver_bab.measure_driver_bab_fk(out_bab)
        for ax in range(3):
            self.assertAlmostEqual(after_fk["hand_l_1pv"][ax], before_fk["hand_l_1pv"][ax] + err_l[ax], delta=0.002)
            self.assertAlmostEqual(after_fk["hand_r_1pv"][ax], before_fk["hand_r_1pv"][ax] + err_r[ax], delta=0.002)
        self.assertAlmostEqual(after_fk["arm_l1"], before_fk["arm_l1"], places=4)
        self.assertAlmostEqual(after_fk["arm_l2"], before_fk["arm_l2"], places=4)

        # Verify every animated frame matches target & maintains unit quaternions and hemisphere continuity
        arm_l_tr = list(driver_bab._iter_bone_anim_tracks(out_bab, "body_L_arm"))[0]
        fore_l_tr = list(driver_bab._iter_bone_anim_tracks(out_bab, "body_L_forearm"))[0]
        hand_l_tr = list(driver_bab._iter_bone_anim_tracks(out_bab, "body_L_hand"))[0]
        ik_l_tr = list(driver_bab._iter_bone_anim_tracks(out_bab, "body_L_hand_ikgoal"))[0]
        prev_qa = None
        for f in range(n_fr):
            qa = struct.unpack_from("<4f", out_bab, arm_l_tr[3] + f * 16)
            qf = struct.unpack_from("<4f", out_bab, fore_l_tr[3] + f * 16)
            qh = struct.unpack_from("<4f", out_bab, hand_l_tr[3] + f * 16)
            ik_p = struct.unpack_from("<3f", out_bab, ik_l_tr[3] + f * 12)
            for qx in (qa, qf, qh):
                self.assertAlmostEqual(math.sqrt(sum(v * v for v in qx)), 1.0, delta=1e-4)
            if prev_qa is not None:
                self.assertGreaterEqual(sum(qa[k] * prev_qa[k] for k in range(4)), 0.0)
            prev_qa = qa
            # Evaluate animated FK
            q = (1.0, 0.0, 0.0, 0.0)
            px = py = pz = 0.0
            for pos_v, q_v in (
                ((0.0, 0.30, 0.0), (1, 0, 0, 0)),
                ((0.0, 0.15, 0.0), (1, 0, 0, 0)),
                ((0.10, 0.0, -0.02), (1, 0, 0, 0)),
                ((0.08, 0.0, -0.02), qa),
                ((0.0, -0.10, -0.24), qf),
                ((0.0, 0.08, -0.22), qh),
            ):
                rx, ry, rz = driver_bab._qrot(q, pos_v)
                px += rx; py += ry; pz += rz
                q = driver_bab._qmul(q, q_v)
            orig_p = _fk_fr("L", f)
            for ax in range(3):
                self.assertAlmostEqual([px, py, pz][ax], orig_p[ax] + err_l[ax], delta=0.002)
                self.assertAlmostEqual(ik_p[ax], [px, py, pz][ax], delta=0.002)

    def test_tyre_blur_preserves_ac_txblur_and_linear_wrap_tread(self):
        from ams2kit.kn5 import kn5_materials

        # 1. linear_wrap_blur_rgba on a 128x64 striped tread texture preserves wrap-around brightness (zero dark corners)
        strip = np.full((128, 64, 4), [90, 90, 90, 255], dtype=np.uint8)
        strip[::16, :, :3] = 200
        lin = textures.linear_wrap_blur_rgba(strip, axis=0, radius_frac=0.06, steps=15)
        self.assertEqual(lin.shape, (128, 64, 4))
        self.assertGreaterEqual(int(lin[..., :3].min()), 88)
        self.assertLessEqual(int(lin[..., :3].max()), 200)

        # 2. radial_blur_rgba on RGBA input with semi-transparent interior does not pull dark corner pixels
        rgba_in = np.full((64, 64, 4), [140, 140, 140, 180], dtype=np.uint8)
        rad = textures.radial_blur_rgba(rgba_in, steps=8, angle_deg=36.0)
        self.assertGreaterEqual(int(rad[0, 0, 0]), 135)
        self.assertGreaterEqual(int(rad[0, 63, 0]), 135)

        # 3. AC ksTyres supplying uncompressed mips=1 txBlur must be re-encoded without radial corner slicing
        t_diff = np.full((64, 128, 4), [120, 120, 120, 255], dtype=np.uint8)
        t_blur = np.full((64, 128, 4), [135, 135, 135, 255], dtype=np.uint8)
        buf_d = io.BytesIO(); Image.fromarray(t_diff, "RGBA").save(buf_d, format="PNG")
        buf_b = io.BytesIO(); Image.fromarray(t_blur, "RGBA").save(buf_b, format="PNG")

        k_mat = kn5_read.Kn5Material(
            index=0, name="MICHELIN_TREAD", shader="ksTyres",
            blend_mode=0, alpha_tested=0, depth_mode=0, props={},
            tex_maps=[("txDiffuse", 0, "tread.png"), ("txBlur", 1, "tread_blur.png")],
        )
        m_wh = np.eye(4, dtype=np.float64)
        m_wh[3, :3] = [0.7, 0.3, 1.4]
        nd_wh = kn5_read.Kn5Node(
            index=0, parent=None, depth=0, node_class=1, name="WHEEL_LF", active=True,
            children=[1], local_matrix=m_wh, world_matrix=m_wh.copy(),
        )
        pos = np.array([[0, -0.3, 0], [0.2, -0.3, 0], [0, 0.3, 0]], dtype=np.float32)
        nrm = np.array([[0, 1, 0]] * 3, dtype=np.float32)
        uv = np.array([[0.5, 0.0], [1.0, 0.0], [0.5, -3.0]], dtype=np.float32)
        nd = kn5_read.Kn5Node(
            index=1, parent=0, depth=1, node_class=2, name="TYRE_LF", active=True,
            mat_id=0, local_matrix=np.eye(4, dtype=np.float64), world_matrix=m_wh.copy(),
            pos=pos, nrm=nrm, uv=uv, tan=nrm.copy(),
            indices=np.array([0, 1, 2], dtype=np.uint16),
        )
        tex_map = {
            "tread.png": kn5_read.Kn5Texture("tread.png", 1, buf_d.getvalue()),
            "tread_blur.png": kn5_read.Kn5Texture("tread_blur.png", 1, buf_b.getvalue()),
        }
        kn5 = kn5_read.Kn5File(
            path=Path("dummy.kn5"), version=6, unknown=None,
            textures=list(tex_map.values()), textures_by_name=tex_map,
            materials=[k_mat], nodes=[nd_wh, nd], remaining_bytes=0, trailer_head=b"",
            encryption={"encrypted": False, "reasons": [], "winding_ratio": 0.0},
        )
        plan = kn5_classify.classify_kn5(kn5)
        res = kn5_materials.convert_materials(kn5, plan, "test_tyre", bake_detail=True)
        b_rel = next(p for p in res["dds_files"] if "blur_diff" in p)
        b_dds = res["dds_files"][b_rel]
        b_info = textures.dds_info(b_dds)
        self.assertEqual((b_info["width"], b_info["height"]), (128, 64))
        self.assertGreater(b_info["mips"], 1)
        b_dec = textures.decode_image_bytes(b_dds)
        self.assertGreaterEqual(int(b_dec[..., :3].min()), 125)

    def test_carbon_uvmult_and_multimap_ao_tiling(self):
        # 1. ksPerPixelNM_UVMult with 64x64 woven carbon + diffuseMult=200 + normalMult=200
        yy, xx = np.mgrid[0:64, 0:64]
        weave = np.where(((xx // 2 + yy // 2) % 2) == 0, 26, 56).astype(np.uint8)
        cf_rgba = np.stack([weave, weave, weave, np.full_like(weave, 255)], axis=-1)
        cf_norm = np.full((64, 64, 4), [140, 140, 245, 255], dtype=np.uint8)
        b_cf = io.BytesIO(); Image.fromarray(cf_rgba, "RGBA").save(b_cf, format="PNG")
        b_cn = io.BytesIO(); Image.fromarray(cf_norm, "RGBA").save(b_cn, format="PNG")
        prop = lambda v: (float(v), (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0))

        conv_uv = textures.ac_maps_to_ams2(
            diff_bytes=b_cf.getvalue(),
            norm_bytes=b_cn.getvalue(),
            props={"diffuseMult": prop(200.0), "normalMult": prop(200.0), "ksDiffuse": prop(0.2)},
            ams_shader="bodywork_carbon_cpit",
            mat_name="CARBON_COCKPIT",
            ac_shader="ksPerPixelNM_UVMult",
        )
        self.assertAlmostEqual(conv_uv["uv_scale"], 201.0, places=2)
        d_info = textures.dds_info(conv_uv["diff"])
        self.assertEqual((d_info["width"], d_info["height"]), (256, 256))
        d_dec = textures.decode_image_bytes(conv_uv["diff"])
        self.assertGreaterEqual(float(d_dec[..., :3].mean()), 46.0)
        self.assertGreaterEqual(float(d_dec[..., :3].std()), 12.0)

        # 2. diffuseMult=0 + normalMult=2 keeps 1x diffuse logos and tiles normal 3x
        conv_sw = textures.ac_maps_to_ams2(
            diff_bytes=b_cf.getvalue(),
            norm_bytes=b_cn.getvalue(),
            props={"diffuseMult": prop(0.0), "normalMult": prop(2.0)},
            ams_shader="leather_interior",
            mat_name="MCLWHEEL",
            ac_shader="ksPerPixelNM_UVMult",
        )
        self.assertAlmostEqual(conv_sw["uv_scale"], 1.0, places=2)
        self.assertAlmostEqual(conv_sw["norm_tile_mult"], 3.0, places=2)
        n_info = textures.dds_info(conv_sw["norm"])
        self.assertGreaterEqual(n_info["width"], 256)

        # 3. ksPerPixelMultiMap with grayscale AO diff having alpha_mean=192 activates hardware tiling
        ao_hi = np.full((64, 64, 4), [90, 90, 90, 192], dtype=np.uint8)
        b_ao = io.BytesIO(); Image.fromarray(ao_hi, "RGBA").save(b_ao, format="PNG")
        conv_mm = textures.ac_maps_to_ams2(
            diff_bytes=b_ao.getvalue(),
            detail_bytes=b_cf.getvalue(),
            detail_norm_bytes=b_cn.getvalue(),
            props={"useDetail": prop(1.0), "detailUVMultiplier": prop(40.0)},
            ams_shader="bodywork_carbon_cpit",
            mat_name="INT_Cockpit",
            detail_name="MAT_Carbon.dds",
            ac_shader="ksPerPixelMultiMap",
        )
        self.assertAlmostEqual(conv_mm["uv_scale"], 40.0, places=2)
        self.assertIsNotNone(conv_mm["ao_rgb"])

    def test_dummy_parent_lcd_promotion_and_led_z_nudge(self):
        # Synthetic KN5 mimicking MP4/10: generic named backing mesh (`body_dash.002`, `MP46DASH`),
        # empty dummy `DISPLAY_GEAR` 0.6 mm in front, and `TAG_0` RPM LED overlapping coplanarly.
        bg_arr = np.full((128, 256, 4), [82, 92, 78, 255], dtype=np.uint8)
        b_bg = io.BytesIO(); Image.fromarray(bg_arr, "RGBA").save(b_bg, format="PNG")
        b_led = io.BytesIO(); Image.fromarray(np.full((16, 16, 4), [0, 220, 40, 255], dtype=np.uint8), "RGBA").save(b_led, format="PNG")

        m_dash = kn5_read.Kn5Material(0, "MP46DASH", "ksPerPixel", 1, 0, 0, {}, [("txDiffuse", 0, "mp46dash.png")])
        m_led = kn5_read.Kn5Material(1, "LED165", "ksPerPixel", 1, 0, 0, {}, [("txDiffuse", 0, "led.png")])

        # Dummy node at (0.0, 0.55, 0.9259)
        m_dum = np.eye(4, dtype=np.float64)
        m_dum[3, :3] = [0.0, 0.55, 0.9259]
        nd_dum = kn5_read.Kn5Node(0, None, 0, 1, "DISPLAY_GEAR", True, local_matrix=m_dum, world_matrix=m_dum.copy())

        # Backing mesh at z=0.9265, width 0.24 m, height 0.12 m, nz=-1 (facing driver)
        p_dash = np.array([
            [-0.12, 0.50, 0.9265], [0.12, 0.50, 0.9265], [0.12, 0.62, 0.9265], [-0.12, 0.62, 0.9265],
        ], dtype=np.float32)
        n_dash = np.array([[0.0, 0.0, -1.0]] * 4, dtype=np.float32)
        uv_dash = np.array([[0.0, -1.0], [1.0, -1.0], [1.0, 0.0], [0.0, 0.0]], dtype=np.float32)
        nd_dash = kn5_read.Kn5Node(
            1, None, 0, 2, "body_dash.002", True, mat_id=0,
            pos=p_dash, nrm=n_dash, uv=uv_dash, tan=np.tile([1.0, 0.0, 0.0], (4, 1)).astype(np.float32),
            indices=np.array([0, 1, 2, 0, 2, 3], dtype=np.uint16),
        )

        # Coplanar LED `TAG_0` at z=0.9263 (only 0.2 mm in front of dash)
        p_led = np.array([
            [-0.08, 0.56, 0.9263], [-0.07, 0.56, 0.9263], [-0.07, 0.57, 0.9263], [-0.08, 0.57, 0.9263],
        ], dtype=np.float32)
        nd_led = kn5_read.Kn5Node(
            2, None, 0, 2, "TAG_0", True, mat_id=1,
            pos=p_led, nrm=n_dash.copy(), uv=uv_dash.copy(), tan=np.tile([1.0, 0.0, 0.0], (4, 1)).astype(np.float32),
            indices=np.array([0, 1, 2, 0, 2, 3], dtype=np.uint16),
        )

        tex_map = {
            "mp46dash.png": kn5_read.Kn5Texture("mp46dash.png", 1, b_bg.getvalue()),
            "led.png": kn5_read.Kn5Texture("led.png", 1, b_led.getvalue()),
        }
        kn5 = kn5_read.Kn5File(
            path=Path("dummy_dash.kn5"), version=6, unknown=None,
            textures=list(tex_map.values()), textures_by_name=tex_map,
            materials=[m_dash, m_led], nodes=[nd_dum, nd_dash, nd_led],
            remaining_bytes=0, trailer_head=b"",
            encryption={"encrypted": False, "reasons": [], "winding_ratio": 0.0},
        )
        ac_d = {
            "digital": {
                "items": [{
                    "section": "ITEM_0", "parent": "DISPLAY_GEAR", "type": "GEAR",
                    "position": (0.0, 0.0, 0.0), "size": 0.025, "width": 0.0, "height": 0.0,
                    "color": (0, 0, 0), "align": "CENTER", "tyre_number": None,
                    "text": "", "font": "digital_big", "rpm_min": 0.0, "rpm_max": 0.0,
                }],
                "rpm_series": [{"rpm_start": 8000.0, "rpm_end": 15000.0, "names": ["TAG_0"], "color": (0, 230, 40)}],
                "rpm_leds": [], "warn_leds": [], "rpm_graph_parents": [], "display_parents": ["DISPLAY_GEAR"],
                "primary_display_parent": None, "kers_leds": [], "warn_led_kinds": {}, "rpm_max": 15500.0,
            },
            "specs": {"rev_limit": 15500.0},
        }
        plan = kn5_classify.classify_kn5(kn5, ac_data=ac_d)
        self.assertIn(1, plan.primary_display_nodes)
        self.assertEqual(plan.assignments[0].role, "DISPLAY_CPIT")
        self.assertGreater(plan.display_z_nudges.get(2, 0.0), plan.display_z_nudges.get(1, 0.0))

        hud = kn5_hud.build_custom_ac_hud(kn5, plan, "display_test_mp410", ac_data=ac_d, car_key="test_mp410")
        self.assertIsNotNone(hud)
        self.assertGreaterEqual(hud["panel_count"], 1)
        ws = kn5_hud.parse_bgui_widgets(hud["bgui_bytes"])
        gear_w = [w for w in ws if w["name"] == "Gear"]
        self.assertEqual(len(gear_w), 1)
        self.assertEqual(gear_w[0]["argb"], (255, 10, 12, 10))

        dm = kn5_geometry.resolve_display_mappings(
            kn5, plan.by_role["DISPLAY_CPIT"], hud, {"lcd_mtx": "lcd.mtx", "lcd_light_mtx": "led.mtx"}, ac_data=ac_d,
        )
        self.assertEqual([a.node_name for a in dm["lcd_items"]], ["body_dash.002"])
        self.assertEqual([a.node_name for a in dm["led_items"]], ["TAG_0"])

    def test_custom_livery_slots_order_count_duplicates_and_internal_kn5(self):
        from ams2kit.kn5 import kn5_materials

        def _png_bytes(rgb):
            b = io.BytesIO()
            Image.fromarray(np.full((32, 32, 4), list(rgb) + [255], dtype=np.uint8), "RGBA").save(b, format="PNG")
            return b.getvalue()

        # Synthetic KN5: BODY_PAINT (body.png = blue) + RIM_MAT (rim.png = silver)
        m_body = kn5_read.Kn5Material(0, "BODY_PAINT", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "body.png")])
        m_rim = kn5_read.Kn5Material(1, "RIM_MAT", "ksPerPixel", 0, 0, 0, {}, [("txDiffuse", 0, "rim.png")])
        pos = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], dtype=np.float32)
        nrm = np.array([[0, 1, 0]] * 3, dtype=np.float32)
        uv = np.array([[0, 0], [1, 0], [0, -1]], dtype=np.float32)
        nd_b = kn5_read.Kn5Node(0, None, 0, 2, "BODY_00", True, mat_id=0, pos=pos, nrm=nrm, uv=uv, tan=nrm, indices=np.array([0, 1, 2], dtype=np.uint16))
        nd_r = kn5_read.Kn5Node(1, None, 0, 2, "RIM_00", True, mat_id=1, pos=pos, nrm=nrm, uv=uv, tan=nrm, indices=np.array([0, 1, 2], dtype=np.uint16))
        tex_map = {
            "body.png": kn5_read.Kn5Texture("body.png", 1, _png_bytes((20, 40, 220))),
            "rim.png": kn5_read.Kn5Texture("rim.png", 1, _png_bytes((200, 200, 205))),
        }
        kn5 = kn5_read.Kn5File(
            path=Path("dummy_liv.kn5"), version=6, unknown=None,
            textures=list(tex_map.values()), textures_by_name=tex_map,
            materials=[m_body, m_rim], nodes=[nd_b, nd_r],
            remaining_bytes=0, trailer_head=b"",
            encryption={"encrypted": False, "reasons": [], "winding_ratio": 0.0},
        )
        plan = kn5_classify.classify_kn5(kn5)

        with tempfile.TemporaryDirectory() as tmp:
            skins_root = Path(tmp) / "skins"
            s_red = skins_root / "01_red"
            s_green = skins_root / "02_green"
            s_yellow = skins_root / "03_yellow"
            for d in (s_red, s_green, s_yellow):
                d.mkdir(parents=True)
            (s_red / "body.png").write_bytes(_png_bytes((220, 25, 25)))
            (s_red / "rim.png").write_bytes(_png_bytes((210, 175, 45)))
            (s_red / "preview.png").write_bytes(_png_bytes((220, 25, 25)))
            (s_green / "body.png").write_bytes(_png_bytes((25, 200, 45)))
            (s_yellow / "body.png").write_bytes(_png_bytes((235, 220, 25)))

            all_skins_raw = ac_data.list_ac_skins(tmp, [t.name for t in kn5.textures])
            # Custom 4 slots: [green, red, "", green] -> preserves exact order & duplicates
            resolved = mod_swap._resolve_skin_slots([str(s_green), str(s_red), "", str(s_green)], all_skins_raw)
            self.assertEqual(len(resolved), 4)
            self.assertEqual([Path(r["path"]).name if r["path"] else "" for r in resolved], ["02_green", "01_red", "", "02_green"])

            res = kn5_materials.convert_materials(
                kn5, plan, "test_slots", skin_dir=resolved[0]["path"],
                all_skins=resolved, preserve_skin_order=True, compressed_dds=False,
            )
            livs = res["liveries"]
            self.assertEqual(len(livs), 4)
            self.assertEqual([l["id"] for l in livs], [51, 52, 53, 54])
            self.assertEqual([l["name"] for l in livs], ["02_green", "01_red", "Default #03", "02_green (2)"])

            # Check each slot resolves both body and rim independently without leaking Slot #1 textures
            def _slot_rgb(liv, tex_token):
                rep_rel = next(dst for src, dst in liv["replaces"] if tex_token in src.lower())
                arr = textures.decode_image_bytes(res["dds_files"][rep_rel])
                return tuple(int(round(v)) for v in arr[..., :3].mean(axis=(0, 1)))

            # Slot 51 (green): green body, embedded silver rim
            self.assertGreater(_slot_rgb(livs[0], "body")[1], 180)
            self.assertLess(_slot_rgb(livs[0], "body")[0], 40)
            self.assertGreater(_slot_rgb(livs[0], "rim")[2], 190)

            # Slot 52 (red): red body, gold rim
            self.assertGreater(_slot_rgb(livs[1], "body")[0], 200)
            self.assertLess(_slot_rgb(livs[1], "rim")[2], 60)

            # Slot 53 (internal KN5): embedded blue body, embedded silver rim
            self.assertGreater(_slot_rgb(livs[2], "body")[2], 200)
            self.assertLess(_slot_rgb(livs[2], "body")[0], 35)
            self.assertGreater(_slot_rgb(livs[2], "rim")[2], 190)

            # Slot 54 (duplicate green): reuses exact Slot 51 DDS paths (zero duplicate DDS bloat)
            self.assertEqual(livs[3]["replaces"], livs[0]["replaces"])

            # Verify .rcf & XML validity
            rcf = kn5_vhf.build_rcf("test_slots", "Test Slots", res["paint_mats"], liveries=livs)
            self.assertIn('<INPUT NAME="LIVERY" OPTIONS="4" />', rcf)
            root = ET.fromstring(rcf)
            conds = root.findall("CONDITION")
            self.assertEqual([int(c.attrib["LIVERY"]) for c in conds], [51, 52, 53, 54])

            # Backwards-compatibility: preserve_skin_order=False moves skin_dir first as #51 & imports all 3 skins
            res_all = kn5_materials.convert_materials(
                kn5, plan, "test_all", skin_dir=str(s_yellow),
                all_skins=all_skins_raw, preserve_skin_order=False, compressed_dds=False,
            )
            self.assertEqual(len(res_all["liveries"]), 3)
            self.assertEqual(res_all["liveries"][0]["folder_name"], "03_yellow")

    def test_skin_preview_endpoint_security(self):
        from ams2kit.ui import server as ui_server

        with tempfile.TemporaryDirectory() as tmp:
            ok_prev = Path(tmp) / "skins" / "01_red" / "preview.jpg"
            bad_name = Path(tmp) / "skins" / "01_red" / "secret.jpg"
            bad_parent = Path(tmp) / "data" / "01_red" / "preview.jpg"
            for p in (ok_prev, bad_name, bad_parent):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"img")
            self.assertTrue(ui_server._allowed_skin_preview(ok_prev))
            self.assertFalse(ui_server._allowed_skin_preview(bad_name))
            self.assertFalse(ui_server._allowed_skin_preview(bad_parent))
            self.assertFalse(ui_server._allowed_skin_preview(Path(tmp) / "skins" / "missing" / "preview.jpg"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
