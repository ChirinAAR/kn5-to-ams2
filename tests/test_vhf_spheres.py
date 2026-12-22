"""build.vhf_fit_spheres: culling spheres grow to cover rebuilt meshes (Jetta GLI build, 2026-11-03)."""
import re
import unittest

from ams2kit import build
from ams2kit.kn5 import kn5_vhf
from ams2kit.mesh import vhf_nodes

VHF = """<?xml version="1.0" encoding="utf-8"?>
<CAR Name="X">
    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="2" subobjects="2">
        <SPHERE Centre="0.000000 0.500000 0.000000 1.000000" Radius="3.000000" />
        <MATRIX id="0" Offset="0.000000 0.000000 0.000000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" />
        <MATRIX id="1" Offset="0.000000 0.000000 0.000000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />
        <NODE type="LOD" Name="BODY_LOD0" MatrixNumber="1" subobjects="1">
            <SPHERE Centre="0.000000 0.500000 0.000000 1.000000" Radius="2.000000" />
            <NODE type="OBJECT" Name="BODY_LODA" MatrixNumber="1" instances="1" userflags="0">
                <RESOURCE Filename="vehicles\\x\\body_loda.meb" />
                <SPHERE Centre="0.000000 0.500000 0.000000 1.000000" Radius="2.000000" />
            </NODE>
        </NODE>
        <MATRIX id="2" Offset="0.700000 0.300000 1.400000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />
        <NODE type="LOD" Name="WHEEL_LR_LOD0" MatrixNumber="2" subobjects="1">
            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.330000" />
            <NODE type="OBJECT" Name="WHEEL_LR_LODA" MatrixNumber="2" instances="1" userflags="0">
                <RESOURCE Filename="vehicles\\x\\wheel_lr_loda.meb" />
                <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.330000" />
            </NODE>
        </NODE>
    </NODE>
</CAR>
"""


def spheres(text):
    return [(float(r), [float(v) for v in c.split()[:3]])
            for c, r in re.findall(r'<SPHERE Centre="([^"]+)" Radius="([^"]+)"', text)]


class VhfSpheres(unittest.TestCase):
    def test_noop(self):
        out, n = build.vhf_fit_spheres(VHF, {})
        self.assertEqual((out, n), (VHF, 0))

    def test_small_mesh_keeps_sphere(self):
        out, n = build.vhf_fit_spheres(VHF, {"vehicles\\x\\body_loda.meb": (0, 0.5, 0, 1.0)})
        self.assertEqual(n, 0)

    def test_grows_object_parents_and_root(self):
        out, n = build.vhf_fit_spheres(VHF, {"vehicles\\x\\body_loda.meb": (0, 0.5, 0.5, 2.6)})
        s = spheres(out)
        self.assertEqual(n, 3)                       # object, LOD group, root
        root, lod, obj = s[0], s[1], s[2]
        self.assertGreaterEqual(obj[0], 2.6 - 1e-6)
        self.assertGreaterEqual(lod[0], 2.6 - 1e-6)
        self.assertGreaterEqual(root[0], 3.0)
        self.assertEqual(s[3:], spheres(VHF)[3:])    # the wheel is untouched

    def test_child_in_offset_frame(self):
        out, n = build.vhf_fit_spheres(VHF, {"vehicles\\x\\wheel_lr_loda.meb": (0, 0, 0, 0.5)})
        root = spheres(out)[0]
        # wheel at (0.7, 0.3, 1.4) r 0.5 must be inside the root sphere
        d = sum((a - b) ** 2 for a, b in zip(root[1], (0.7, 0.3, 1.4))) ** 0.5
        self.assertLessEqual(d + 0.5, root[0] + 1e-5)

    def test_recompute_vhf_spheres_and_lod_distances(self):
        self.assertEqual(kn5_vhf._lod_distances_str(1), "0 ")
        self.assertEqual(kn5_vhf._lod_distances_str(2), "350 0 ")
        self.assertEqual(kn5_vhf._lod_distances_str(3), "350 120 0 ")
        self.assertEqual(kn5_vhf._lod_distances_str(4), "350 120 45 0 ")

        out, changed = kn5_vhf.recompute_vhf_spheres(
            VHF,
            {"vehicles\\x\\wheel_lr_loda.meb": (0.0, 0.0, 0.0, 0.30)},
            min_radius_by_pattern={"wheel": 0.42},
        )
        self.assertGreater(changed, 0)
        s = spheres(out)
        # wheel node & object enlarged to min radius 0.42
        self.assertGreaterEqual(s[-1][0], 0.42 - 1e-5)
        self.assertGreaterEqual(s[-2][0], 0.42 - 1e-5)

    def test_locators_and_rig_preservation(self):
        donor = VHF.replace(
            "    </NODE>\n</CAR>",
            '        <MATRIX id="3" Offset="0.100000 0.500000 0.200000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="NULL" Name="DRIVER_HEAD" MatrixNumber="3" instances="1" userflags="2147483696">\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.200000" />\n'
            '        </NODE>\n'
            "    </NODE>\n</CAR>",
        )
        merged, added = kn5_vhf.vhf_preserve_rig_locators(donor, VHF, driver_offset=(0.05, 0.10, -0.02))
        self.assertGreaterEqual(added, 1)
        self.assertIn('Name="DRIVER_HEAD"', merged)
        self.assertIn('Offset="0.150000 0.600000 0.180000"', merged)

        anim = vhf_nodes.find_animated_nodes(VHF)
        self.assertIn("WHEEL_LR_LOD0", anim)

        shifted, n_sh = kn5_vhf.vhf_reposition_light_locators(
            VHF.replace("BODY_LOD0", "HEADLIGHT_L"),
            [{"pos_ams2": (0.7, 0.6, -1.9), "kind": "HEADLIGHT_L"}],
            [],
        )
        self.assertEqual(n_sh, 1)
        self.assertIn("0.700000 0.600000 -1.900000", shifted)

    def test_wheel_blur_reuses_static_meb_and_nonzero_spheres(self):
        static_meb = "vehicles\\demo\\demo_wheel_lf_loda.meb"
        ext = kn5_vhf.build_exterior_vhf("demo", [
            {
                "name": "DEMO_WHEEL_LF_LOD0",
                "offset": (0.8, 0.33, -1.3), "quat": (0.0, 0.0, 0.0, 1.0), "userflags": 112,
                "lods": [{"name": "DEMO_WHEEL_LF_LODA", "filename": static_meb, "sphere": (0.0, 0.0, 0.0, 0.0)}],
            },
            {
                "name": "DEMO_WHEEL_LF_BLUR_LOD0",
                "offset": (0.8, 0.33, -1.3), "quat": (0.0, 0.0, 0.0, 1.0), "userflags": 112,
                "lods": [{"name": "DEMO_WHEEL_LF_BLUR_LODA", "filename": static_meb, "sphere": (0.0, 0.0, 0.0, 0.0)}],
            },
        ])
        out, _ = kn5_vhf.recompute_vhf_spheres(ext, {static_meb: (0.0, 0.0, 0.0, 0.34)}, min_radius_by_pattern={"wheel": 0.42})
        self.assertEqual(out.count(static_meb), 2)
        for r, _ in spheres(out):
            self.assertGreater(r, 0.0)

    def test_preserve_donor_instruments_transplant_and_hide_analog(self):
        donor_cpit = (
            '<?xml version="1.0"?>\n<CAR>\n'
            '    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="6" subobjects="5">\n'
            '        <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="2.000000" />\n'
            '        <MATRIX id="0" Offset="0.000000 0.000000 0.000000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" />\n'
            '        <MATRIX id="1" Offset="0.300000 0.800000 -0.500000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="OBJECT" Name="DONOR_MOTEC_DISPLAY_CPIT" MatrixNumber="1" instances="1" userflags="2147483696">\n'
            '            <RESOURCE Filename="vehicles\\donor_car\\donor_display_cpit.meb" />\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.150000" />\n'
            '        </NODE>\n'
            '        <MATRIX id="2" Offset="0.450000 0.820000 -0.480000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="OBJECT" Name="DONOR_RACELOGIC_CPIT" MatrixNumber="2" instances="1" userflags="2147483696">\n'
            '            <RESOURCE Filename="vehicles\\donor_car\\donor_racelogic_cpit.meb" />\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.100000" />\n'
            '        </NODE>\n'
            '        <MATRIX id="3" Offset="0.300000 0.850000 -0.500000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="OBJECT" Name="DONOR_RPM_LEDS_CPIT" MatrixNumber="3" instances="1" userflags="2147483696">\n'
            '            <RESOURCE Filename="vehicles\\donor_car\\donor_rpm_leds_cpit.meb" />\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.100000" />\n'
            '        </NODE>\n'
            '        <MATRIX id="4" Offset="0.250000 0.780000 -0.520000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="OBJECT" Name="DONOR_DIAL_RPM_CPIT" MatrixNumber="4" instances="1" userflags="2147483680">\n'
            '            <RESOURCE Filename="vehicles\\donor_car\\donor_dial_rpm_cpit.meb" />\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.060000" />\n'
            '        </NODE>\n'
            '        <MATRIX id="5" Offset="0.000000 1.000000 -0.300000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="OBJECT" Name="DONOR_MIRROR_C_CPIT" MatrixNumber="5" instances="1" userflags="2147483696">\n'
            '            <RESOURCE Filename="vehicles\\donor_car\\donor_mirror_cpit.meb" />\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.100000" />\n'
            '        </NODE>\n'
            '    </NODE>\n</CAR>\n'
        )
        target_cpit = kn5_vhf.build_cockpit_vhf("new_car", [
            {"name": "NEW_CAR_INTERIOR_CPIT", "filename": "vehicles\\new_car\\new_interior_cpit.meb", "sphere": (0.0, 0.7, 0.0, 1.2)},
        ])
        out, recs = kn5_vhf.vhf_preserve_donor_instruments(
            donor_cpit, target_cpit,
            car_folder="new_car", donor_folder="donor_car",
            display_anchor_ams2=(0.35, 0.85, -0.60),
            is_fully_digital=True,
        )
        names = {r["name"] for r in recs}
        self.assertEqual(names, {"DONOR_MOTEC_DISPLAY_CPIT", "DONOR_RACELOGIC_CPIT", "DONOR_RPM_LEDS_CPIT", "DONOR_DIAL_RPM_CPIT"})
        self.assertNotIn("DONOR_MIRROR_C_CPIT", out)
        # Remapped to new_car folder
        self.assertIn("vehicles\\new_car\\donor_display_cpit.meb", out)
        # Display transplanted onto anchor + 1.5mm toward camera (+Z)
        disp_rec = next(r for r in recs if r["name"] == "DONOR_MOTEC_DISPLAY_CPIT")
        self.assertAlmostEqual(disp_rec["pos_ams2"][0], 0.35, places=3)
        self.assertAlmostEqual(disp_rec["pos_ams2"][1], 0.85, places=3)
        self.assertAlmostEqual(disp_rec["pos_ams2"][2], -0.5985, places=3)
        # Analog needle hidden when AC car is 100% digital
        needle_rec = next(r for r in recs if r["name"] == "DONOR_DIAL_RPM_CPIT")
        self.assertTrue(needle_rec["hidden"])
        self.assertAlmostEqual(needle_rec["pos_ams2"][1], -100.0, places=3)

        # Fix 2 (V2): On-wheel display scales strictly to AC screen radius and parents to STEERINGWHEEL in CPIT & LODA
        sw_cpit = kn5_vhf.build_cockpit_vhf("new_car", [
            {"name": "NEW_CAR_STEERINGWHEEL_CPIT", "filename": "vehicles\\new_car\\sw_cpit.meb", "sphere": (0.0, 0.0, 0.0, 0.16), "offset": (0.35, 0.80, -0.50)},
        ])
        sw_ext = kn5_vhf.build_exterior_vhf("new_car", [
            {"name": "NEW_CAR_STEERINGWHEEL_LOD0", "offset": (0.35, 0.80, -0.50), "quat": (0.0, 0.0, 0.0, 1.0), "userflags": 32,
             "lods": [{"name": "NEW_CAR_STEERINGWHEEL_LODA", "filename": "vehicles\\new_car\\sw_loda.meb", "sphere": (0.0, 0.0, 0.0, 0.16)}]},
        ])
        out_cp, recs_cp = kn5_vhf.vhf_preserve_donor_instruments(
            donor_cpit, sw_cpit, car_folder="new_car", donor_folder="donor_car",
            display_anchor_ams2=(0.35, 0.82, -0.50), display_radius_m=0.075,
            attach_to_steer=True, steer_pivot_ams2=(0.35, 0.80, -0.50), include_needles=True,
        )
        out_ex, recs_ex = kn5_vhf.vhf_preserve_donor_instruments(
            donor_cpit, sw_ext, car_folder="new_car", donor_folder="donor_car",
            display_anchor_ams2=(0.35, 0.82, -0.50), display_radius_m=0.075,
            attach_to_steer=True, steer_pivot_ams2=(0.35, 0.80, -0.50), include_needles=False,
        )
        self.assertIn('parent="1"', out_cp)
        self.assertIn('parent="1"', out_ex)
        self.assertIn("DONOR_MOTEC_DISPLAY_CPIT", out_ex)
        self.assertNotIn("DONOR_DIAL_RPM_CPIT", out_ex)
        d_cp = next(r for r in recs_cp if r["name"] == "DONOR_MOTEC_DISPLAY_CPIT")
        self.assertAlmostEqual(d_cp["scale"], 0.5, places=3)  # 0.075 / 0.15 = 0.5

    def test_donor_steering_node_prefix_and_matrix_update(self):
        donor_vhf = (
            '<?xml version="1.0"?>\n<CAR>\n'
            '    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="2" subobjects="1">\n'
            '        <MATRIX id="0" Offset="0 0 0" Orientation="0 0 0 1" Scale="1" />\n'
            '        <MATRIX id="1" Offset="0.30 0.70 -0.40" Orientation="0 0 0 1" Scale="1" parent="0" />\n'
            '        <NODE type="LOD" Name="FV10_G3_STEERINGWHEEL_2_LOD0" MatrixNumber="1" subobjects="1">\n'
            '            <NODE type="OBJECT" Name="FV10_G3_STEERINGWHEEL_2_LODA" MatrixNumber="1" instances="1" userflags="32">\n'
            '                <RESOURCE Filename="vehicles\\fv10\\sw_loda.meb" />\n'
            '                <SPHERE Centre="0 0 0 1" Radius="0.16" />\n'
            '            </NODE>\n'
            '        </NODE>\n'
            '    </NODE>\n</CAR>\n'
        )
        pref = kn5_vhf.find_donor_steering_node_prefix(donor_vhf)
        self.assertEqual(pref, "FV10_G3_STEERINGWHEEL_2")
        upd, cnt = kn5_vhf.vhf_update_steering_matrix(donor_vhf, (0.36, 0.74, -0.45), (0.1, 0.0, 0.0, 0.995))
        self.assertEqual(cnt, 1)
        self.assertIn('Offset="0.360000 0.740000 -0.450000"', upd)
        self.assertIn('userflags="32"', upd)

        # Fix 4 (V2): find_donor_driver_pos_ams2 + delta shift onto AC driver3d.ini position
        donor_drv = VHF.replace(
            "    </NODE>\n</CAR>",
            '        <MATRIX id="3" Offset="0.300000 0.500000 0.100000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" parent="0" />\n'
            '        <NODE type="NULL" Name="DRIVER_ROOT" MatrixNumber="3" instances="1" userflags="2147483696">\n'
            '            <SPHERE Centre="0.000000 0.000000 0.000000 1.000000" Radius="0.200000" />\n'
            '        </NODE>\n'
            "    </NODE>\n</CAR>",
        )
        dpos = kn5_vhf.find_donor_driver_pos_ams2(donor_drv)
        self.assertEqual(dpos, (0.3, 0.5, 0.1))
        ac_pos = (0.38, 0.62, -0.05)
        delta = (ac_pos[0] - dpos[0], ac_pos[1] - dpos[1], ac_pos[2] - dpos[2])
        merged, _ = kn5_vhf.vhf_preserve_rig_locators(donor_drv, VHF, driver_offset=delta)
        self.assertEqual(kn5_vhf.find_donor_driver_pos_ams2(merged), ac_pos)


if __name__ == "__main__":
    unittest.main()
