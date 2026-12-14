"""High-level orchestrators for zero-Blender `.kn5` -> Automobilista 2 porting.

Two entry points:
  1. `convert_standalone(kn5_path, out_dir, ...)`:
       Converts an AC `.kn5` (plus optional AC `data/` folder) directly into a complete standalone
       AMS 2 loose mod folder (`.meb`, `_dmg.meb`, `.mtx`, `.dds`, `.vhf`, `_cockpit.vhf`, `.rcf`,
       `_ambsh.dds`, `kn5_report.json`) with ZERO Blender and ZERO donor car required.
  2. `build_for_project(project, kn5_path, ...)`:
       Direct zero-Blender `.kn5` -> `ams2kit` project integration. Maps classified KN5 parts onto the
       donor's slots (with automatic >60k vertex overflow into extra `.vhf` nodes), maps donor light IDs,
       collapses unused donor parts, generates `.mtx` + compressed `.dds`, and writes `pak_manifest.json`
       + `kn5_extras.json` consumed directly by `ams2kit.build.build()`.
"""
import json
import re
import shutil
from pathlib import Path

import numpy as np

from ..mesh import blend_bridge as BB, donor_layout as L, meb_read as R, meb_write as W
from . import ac_data as ac_mod, kn5_classify, kn5_decimate, kn5_geometry as G, kn5_hud, kn5_materials, kn5_read, kn5_vhf

CORNER_TO_AMS = {"FL": "lf", "FR": "rf", "RL": "lr", "RR": "rr"}
AMS_TO_CORNER = {"lf": "FL", "rf": "FR", "lr": "RL", "rr": "RR"}


def _clean_car_key(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", name).strip("_").lower()
    if not s or not s[0].isalpha():
        s = "car_" + s
    return s[:38]


def _build_lamp_flare_specs(kn5, light_items, template=None):
    """Group classified LIGHTS assignments into front & rear billboard flare descriptors.

    If a single KN5 lamp mesh spans both sides of the car (e.g. merged `BRAKE_LIGHTS` / `LIGHTS_DAY`),
    splits it into left (`x > +0.15`) and right (`x < -0.15`) clusters so flares sit on the actual lamps
    instead of merging into a single centered flare right in front of the chase camera!
    """
    front, rear = [], []
    by_kind = {}
    for a in light_items:
        if not a.light_kind:
            continue
        by_kind.setdefault(a.light_kind, []).append(a)
    for kind, items in by_kind.items():
        pts = []
        for a in items:
            wp = kn5.world_positions(kn5.nodes[a.node_idx])
            if len(wp):
                p = wp.astype(np.float64).copy()
                p[:, 2] *= -1.0  # AMS 2 space
                pts.append(p)
        if not pts:
            continue
        all_p = np.concatenate(pts, axis=0)
        is_front = kind.startswith(("HEADLIGHT", "DRL"))
        sz = 0.22 if kind.startswith("HEADLIGHT") else (0.16 if kind.startswith("DRL") else 0.14)

        # Split bilaterally symmetric lamp meshes into left & right clusters
        clusters = []
        if all_p[:, 0].min() < -0.25 and all_p[:, 0].max() > 0.25:
            left_p = all_p[all_p[:, 0] > 0.15]
            right_p = all_p[all_p[:, 0] < -0.15]
            if len(left_p):
                k_l = re.sub(r"_[LR]$", "_L", kind) if kind.endswith(("_L", "_R")) else kind
                clusters.append((k_l, left_p.mean(axis=0)))
            if len(right_p):
                k_r = re.sub(r"_[LR]$", "_R", kind) if kind.endswith(("_L", "_R")) else kind
                clusters.append((k_r, right_p.mean(axis=0)))
        if not clusters:
            clusters.append((kind, all_p.mean(axis=0)))

        for c_kind, cent in clusters:
            lid, inten = G.resolve_light_id(c_kind, cent, template)
            rec = {"pos_ams2": tuple(float(x) for x in cent), "light_id": lid, "intensity": inten, "size": sz, "kind": c_kind}
            (front if is_front else rear).append(rec)
    return front, rear


def _write_meb_file(meb: R.Meb, dst: Path) -> dict:
    dst.parent.mkdir(parents=True, exist_ok=True)
    raw = W.serialize(meb)
    dst.write_bytes(raw)
    chk = R.parse(raw, dst.name)
    probs, _ = R.check(chk)
    return {
        "file": str(dst),
        "verts": chk.num_verts,
        "tris": sum(len(ib.indices) for ib in chk.ibufs) // 3,
        "materials": [ib.material for ib in chk.ibufs],
        "sphere": [round(float(x), 6) for x in chk.sphere],
        "aabb": [round(float(x), 6) for x in chk.aabb],
        "check": probs or "OK",
    }


def _emit_part_lods(
    kn5,
    items,
    mat_paths,
    base_stem: str,
    car_key: str,
    veh_dir: Path,
    *,
    role_kind: str = "body",
    corner: str = "",
    pivot_offset=(0.0, 0.0, 0.0),
    pivot_quat=(0.0, 0.0, 0.0, 1.0),
    lod_ratios=(("loda", 1.0), ("lodb", 0.55)),
    with_dmg: bool = True,
    encrypt_pos: bool = False,
    force_material: str | None = None,
    mat_uv_scales: dict | None = None,
    mat_ao_maps: dict | None = None,
    mat_paths_nonlight: dict | None = None,
    mat_paths_redlight: dict | None = None,
    mirror_mat_ids: set | None = None,
    mirror_nodes: set | None = None,
    node_z_nudges: dict | None = None,
    node_force_materials: dict | None = None,
    min_sphere_radius: float = 0.0,
    max_verts: int = G.MAX_VERTS_PER_MEB,
    max_tris: int = G.MAX_TRIS_PER_MEB,
    meb_reports: dict = None,
):
    """Build partitioned LODA..LODB + optional `_dmg` `.meb` files for one logical exterior part.

    Returns list of VHF group dicts ready for `kn5_vhf.build_exterior_vhf`.
    """
    chunks = G.partition_assignments(items, max_verts=max_verts, max_tris=max_tris)
    vhf_groups = []
    for ci, ch in enumerate(chunks, start=1):
        arrs0 = G._extract_group_arrays(
            kn5, ch, mat_paths,
            pivot_offset_ams2=pivot_offset,
            pivot_quat_xyzw=pivot_quat,
            force_material=force_material,
            node_force_materials=node_force_materials,
            mat_uv_scales=mat_uv_scales,
            mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight,
            mat_paths_redlight=mat_paths_redlight,
            mirror_mat_ids=mirror_mat_ids,
            mirror_nodes=mirror_nodes,
            node_z_nudges=node_z_nudges,
        )
        if arrs0 is None:
            continue
        sub_list = G._split_arrays_by_verts(arrs0, max_verts=max_verts, max_tris=max_tris)
        for si, arrs in enumerate(sub_list, start=1):
            suffix = "" if (len(chunks) == 1 and len(sub_list) == 1) else f"{ci}" if len(sub_list) == 1 else f"{ci}_{si}"
            part_stem = f"{base_stem}{suffix}"
            # Never decimate rims/discs/calipers/windows/lights/steer or modest chunks (<= 25k tris):
            # prevents melted low-poly rims, popping brake discs, and degenerate LOD clusters.
            if role_kind in ("wheel", "disc", "caliper", "windows", "lights", "steer") or len(arrs["tris"]) <= 25000:
                active_lods = (lod_ratios[0],)
            else:
                active_lods = lod_ratios
            lods_meta = []
            for lod_tag, ratio in active_lods:
                if ratio < 0.96:
                    if arrs.get("col") is not None:
                        p, n, u, t, tm, tlk, c = kn5_decimate.decimate_arrays(
                            arrs["pos"], arrs["nrm"], arrs["uv_meb"], arrs["tris"], arrs["tri_mat"],
                            ratio, arrs.get("tri_light_kinds"), col=arrs["col"],
                        )
                        lod_arrs = {"pos": p, "nrm": n, "uv_meb": u, "col": c, "tris": t, "tri_mat": tm, "mats": arrs["mats"], "tri_light_kinds": tlk}
                    else:
                        p, n, u, t, tm, tlk = kn5_decimate.decimate_arrays(
                            arrs["pos"], arrs["nrm"], arrs["uv_meb"], arrs["tris"], arrs["tri_mat"],
                            ratio, arrs.get("tri_light_kinds"),
                        )
                        lod_arrs = {"pos": p, "nrm": n, "uv_meb": u, "tris": t, "tri_mat": tm, "mats": arrs["mats"], "tri_light_kinds": tlk}
                    if len(lod_arrs["tris"]) == 0:
                        continue
                else:
                    lod_arrs = arrs
                fname = f"{part_stem}_{lod_tag}.meb"
                meb = G.build_meb_from_arrays(
                    lod_arrs, fname, f"{part_stem}_{lod_tag}".upper(),
                    role_kind=role_kind, corner=corner, encrypt_pos=encrypt_pos,
                )
                if min_sphere_radius > 0.0 and meb.sphere[3] < min_sphere_radius:
                    meb.sphere = (meb.sphere[0], meb.sphere[1], meb.sphere[2], float(min_sphere_radius))
                rel = f"vehicles\\{car_key}\\{fname}"
                rep = _write_meb_file(meb, veh_dir / fname)
                if meb_reports is not None:
                    meb_reports[rel] = rep

                dmg_rel = None
                if with_dmg:
                    dfname = f"{part_stem}_{lod_tag}_dmg.meb"
                    dmeb = BB.as_dmg(meb, dfname)
                    dmeb.name = f"{part_stem}_{lod_tag}_dmg".upper()
                    dmg_rel = f"vehicles\\{car_key}\\{dfname}"
                    drep = _write_meb_file(dmeb, veh_dir / dfname)
                    if meb_reports is not None:
                        meb_reports[dmg_rel] = drep

                lods_meta.append({
                    "name": f"{part_stem}_{lod_tag}".upper(),
                    "filename": rel,
                    "sphere": tuple(meb.sphere),
                    "dmg_filename": dmg_rel,
                })
            if lods_meta:
                uflags = 48 if role_kind in ("lights", "interior") else (32 if role_kind in ("disc", "caliper", "steer") else 112)
                vhf_groups.append({
                    "name": f"{part_stem}_LOD0".upper(),
                    "offset": pivot_offset,
                    "quat": pivot_quat,
                    "userflags": uflags,
                    "lods": lods_meta,
                })
    return vhf_groups


def load_ac_lods(
    kn5_path, ac_dir=None, *, overrides=None, ac_data=None, ground_y_offset: float | None = None, log=print,
) -> list:
    """Discover, parse, and classify lower-detail AC LOD `.kn5` files (`lodb`, `lodc`, `lodd`) if present."""
    specs = ac_mod.discover_ac_lod_kn5s(kn5_path, ac_dir, ac_data=ac_data)
    loaded = []
    for sp in specs:
        try:
            lk = kn5_read.parse_kn5(sp["file"], allow_encrypted=False)
            lp = kn5_classify.classify_kn5(lk, ac_data=ac_data, overrides=overrides, ground_y_offset=ground_y_offset)
            loaded.append((sp["tag"], lk, lp))
            log(f"AC LOD detectado ({sp['tag'].upper()}): {sp['name']} ({sum(n.num_tris for n in lk.mesh_nodes()):,} tris)")
        except kn5_read.Kn5EncryptedError:
            log(f"aviso: {sp['name']} está encriptado, se omite como {sp['tag'].upper()}")
        except Exception as e:
            log(f"aviso: no se pudo leer {sp['name']} ({e})")
    return loaded


def _empty_dummy_arrays(mat_path: str) -> dict:
    """Minimal 1-degenerate-triangle array dict so secondary LODA overflow chunks vanish cleanly on LODB..D."""
    return {
        "pos": np.zeros((3, 3), dtype=np.float32),
        "nrm": np.tile(np.array([[0.0, 1.0, 0.0]], dtype=np.float32), (3, 1)),
        "uv_meb": np.zeros((3, 2), dtype=np.float32),
        "tris": np.array([[0, 1, 2]], dtype=np.uint32),
        "tri_mat": np.zeros(1, dtype=np.int32),
        "mats": [mat_path],
        "tri_light_kinds": None,
    }


def append_ac_lod_mebs(
    vhf_groups: list,
    loaded_lods: list,
    extra_lod_mats: dict,
    items_getter,
    base_stem: str,
    car_key: str,
    veh_dir: Path,
    *,
    role_kind: str,
    corner: str = "",
    pivot_offset=(0.0, 0.0, 0.0),
    pivot_quat=(0.0, 0.0, 0.0, 1.0),
    with_dmg: bool = False,
    encrypt_pos: bool = False,
    min_sphere_radius: float = 0.0,
    meb_reports: dict = None,
    track=None,
):
    """Build real LODB/LODC/LODD `.meb` files from parsed AC LOD `.kn5`s and append them to `vhf_groups`."""
    if not vhf_groups or not loaded_lods:
        return
    for lod_tag, lod_kn5, lod_plan in loaded_lods:
        items = items_getter(lod_plan)
        if not items:
            continue
        lm = extra_lod_mats.get(lod_tag, {})
        l_mat_paths = lm.get("mat_paths") or {}
        if not l_mat_paths:
            continue
        lod_mirror_nodes = set(getattr(lod_plan, "mirror_nodes", None) or set())
        lod_z_nudges = dict(getattr(lod_plan, "display_z_nudges", None) or {})
        lod_mirror_mats = {ni: lm["mirror_mtx"] for ni in lod_mirror_nodes if lm.get("mirror_mtx")} or None
        chunks = G.partition_assignments(items, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
        lod_arrs_list = []
        for ch in chunks:
            arrs0 = G._extract_group_arrays(
                lod_kn5, ch, l_mat_paths,
                pivot_offset_ams2=pivot_offset,
                pivot_quat_xyzw=pivot_quat,
                node_force_materials=lod_mirror_mats,
                mat_uv_scales=lm.get("mat_uv_scales"),
                mat_ao_maps=lm.get("mat_ao_maps"),
                mat_paths_nonlight=lm.get("mat_paths_nonlight"),
                mat_paths_redlight=lm.get("mat_paths_redlight"),
                mirror_mat_ids=lm.get("mirror_mat_ids"),
                mirror_nodes=lod_mirror_nodes,
                node_z_nudges=lod_z_nudges,
            )
            if arrs0 is not None and len(arrs0["tris"]) > 0:
                lod_arrs_list.extend(G._split_arrays_by_verts(arrs0, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB))
        if not lod_arrs_list:
            continue

        fallback_mat = lod_arrs_list[0]["mats"][0]
        for gi, grp in enumerate(vhf_groups):
            loda_meta = grp["lods"][0]
            loda_stem = loda_meta["name"].lower()
            part_prefix = loda_stem[:-5] if loda_stem.endswith("_loda") else loda_stem
            arrs = lod_arrs_list[gi] if gi < len(lod_arrs_list) else _empty_dummy_arrays(fallback_mat)
            fname = f"{part_prefix}_{lod_tag}.meb"
            meb = G.build_meb_from_arrays(
                arrs, fname, f"{part_prefix}_{lod_tag}".upper(),
                role_kind=role_kind, corner=corner, encrypt_pos=encrypt_pos,
            )
            if gi >= len(lod_arrs_list):
                meb.sphere = loda_meta["sphere"]
            elif min_sphere_radius > 0.0 and meb.sphere[3] < min_sphere_radius:
                meb.sphere = (meb.sphere[0], meb.sphere[1], meb.sphere[2], float(min_sphere_radius))
            rel = f"vehicles\\{car_key}\\{fname}"
            out_p = veh_dir / fname
            rep = _write_meb_file(meb, out_p)
            if meb_reports is not None:
                meb_reports[rel] = rep
            if track is not None:
                track(out_p)

            dmg_rel = None
            if with_dmg and gi < len(lod_arrs_list):
                dfname = f"{part_prefix}_{lod_tag}_dmg.meb"
                dmeb = BB.as_dmg(meb, dfname)
                dmeb.name = f"{part_prefix}_{lod_tag}_dmg".upper()
                dmg_rel = f"vehicles\\{car_key}\\{dfname}"
                dout_p = veh_dir / dfname
                drep = _write_meb_file(dmeb, dout_p)
                if meb_reports is not None:
                    meb_reports[dmg_rel] = drep
                if track is not None:
                    track(dout_p)

            grp["lods"].append({
                "name": f"{part_prefix}_{lod_tag}".upper(),
                "filename": rel,
                "sphere": tuple(meb.sphere),
                "dmg_filename": dmg_rel,
            })


# ------------------------------------------------------------------ 1. Standalone Direct Converter
def convert_standalone(
    kn5_path,
    out_dir,
    *,
    car_name: str = None,
    ac_dir=None,
    skin_dir=None,
    overrides: dict = None,
    compressed_dds: bool = True,
    max_tex_dim: int = 2048,
    bake_detail: bool = True,
    encrypt_pos: bool = False,
    generate_lods: bool = True,
    log=print,
) -> dict:
    """Directly convert an AC `.kn5` -> standalone AMS 2 loose mod directory (zero Blender, zero donor)."""
    kp = Path(kn5_path)
    out = Path(out_dir)
    log(f"reading KN5: {kp}")
    kn5 = kn5_read.parse_kn5(kp)
    ac_root = Path(ac_dir) if ac_dir else kp.parent
    acd = ac_mod.load_ac_data(ac_root)
    if acd["found_files"]:
        log(f"loaded AC data files: {', '.join(acd['found_files'])}")

    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides)
    if abs(plan.ground_y_offset) > 1e-4:
        log(f"grounded KN5 vertical offset ({plan.ground_y_offset:+.3f} m)")
    loaded_lods = load_ac_lods(kp, ac_root, overrides=overrides, ac_data=acd, ground_y_offset=plan.ground_y_offset, log=log)
    car_key = _clean_car_key(car_name or kp.stem)
    display_name = acd.get("specs", {}).get("display_name") or (car_name or kp.stem.replace("_", " ").title())
    veh_dir = out / "Vehicles" / car_key
    tex_dir = out / "Vehicles" / "Textures" / car_key
    veh_dir.mkdir(parents=True, exist_ok=True)
    tex_dir.mkdir(parents=True, exist_ok=True)

    log(f"classified {len(plan.assignments)} meshes ({plan.drive_side}, dims={plan.dimensions})")
    mat_res = kn5_materials.convert_materials(
        kn5, plan, car_key,
        compressed_dds=compressed_dds, max_tex_dim=max_tex_dim, bake_detail=bake_detail,
        skin_dir=skin_dir, extra_lods=loaded_lods, log=log,
    )
    for rel, data in mat_res["mtx_files"].items():
        p = out.joinpath(*rel.split("\\"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    for rel, data in mat_res["dds_files"].items():
        p = out.joinpath(*rel.split("\\"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    mat_paths = mat_res["mat_paths"]
    mat_paths_nonlight = mat_res.get("mat_paths_nonlight") or {}
    mat_paths_redlight = mat_res.get("mat_paths_redlight") or {}
    mirror_mat_ids = mat_res.get("mirror_mat_ids") or set()
    mirror_nodes = set(getattr(plan, "mirror_nodes", None) or set())
    mirror_mtx_path = mat_res.get("mirror_mtx")
    mirror_node_mats = {ni: mirror_mtx_path for ni in mirror_nodes if mirror_mtx_path}
    node_z_nudges = dict(getattr(plan, "display_z_nudges", None) or {})
    mat_uv_scales = mat_res.get("mat_uv_scales") or {}
    mat_ao_maps = mat_res.get("mat_ao_maps") or {}
    meb_reports = {}
    ext_groups = []
    cpit_objs = []
    extra_lod_mats = mat_res.get("extra_lod_mats") or {}
    has_ac_lods = bool(loaded_lods)
    lod_spec_body = (("loda", 1.0),) if (has_ac_lods or not generate_lods) else (("loda", 1.0), ("lodb", 0.55))
    lod_spec_1 = (("loda", 1.0),)

    # --- Exterior bodywork, bonnet, rearwing, wipers, windows, interior ---
    body_all = plan.by_role.get("BODY", []) + plan.by_role.get("WIPER", [])
    int_ext_all = plan.by_role.get("INTERIOR_CPIT", []) + [
        a for a in plan.by_role.get("INTERIOR_LODA", [])
        if a.node_idx not in {x.node_idx for x in plan.by_role.get("INTERIOR_CPIT", [])}
    ]
    for items, stem_tag, rkind, lods_cfg, dmg, getter in (
        (body_all, f"{car_key}_body", "body", lod_spec_body, True, lambda p: p.by_role.get("BODY", []) + p.by_role.get("WIPER", [])),
        (plan.by_role.get("BONNET", []), f"{car_key}_bonnet", "body", lod_spec_1, True, lambda p: p.by_role.get("BONNET", [])),
        (plan.by_role.get("REARWING", []), f"{car_key}_rearwing", "body", lod_spec_1, True, lambda p: p.by_role.get("REARWING", [])),
        (plan.by_role.get("WINDOWS_LODA", []), f"{car_key}_windows", "windows", lod_spec_1, False, lambda p: p.by_role.get("WINDOWS_LODA", [])),
        (int_ext_all, f"{car_key}_interior", "interior", lod_spec_1, False, lambda p: p.by_role.get("INTERIOR_CPIT", []) + p.by_role.get("INTERIOR_LODA", [])),
    ):
        if not items:
            continue
        grps = _emit_part_lods(
            kn5, items, mat_paths, stem_tag, car_key, veh_dir,
            role_kind=rkind, lod_ratios=lods_cfg, with_dmg=dmg,
            encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight, mirror_mat_ids=mirror_mat_ids,
            mirror_nodes=mirror_nodes, node_z_nudges=node_z_nudges,
            node_force_materials=mirror_node_mats or None,
            meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                grps, loaded_lods, extra_lod_mats, getter, stem_tag, car_key, veh_dir,
                role_kind=rkind, with_dmg=dmg, encrypt_pos=encrypt_pos, meb_reports=meb_reports,
            )
        ext_groups += grps

    # --- Lights + Lightglows F/R billboards ---
    light_items = plan.by_role.get("LIGHTS", [])
    if light_items:
        l_grps = _emit_part_lods(
            kn5, light_items, mat_paths, f"{car_key}_lights", car_key, veh_dir,
            role_kind="lights", lod_ratios=lod_spec_1, with_dmg=True,
            encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_redlight=mat_paths_redlight, meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                l_grps, loaded_lods, extra_lod_mats, lambda p: p.by_role.get("LIGHTS", []),
                f"{car_key}_lights", car_key, veh_dir, role_kind="lights", with_dmg=True,
                encrypt_pos=encrypt_pos, meb_reports=meb_reports,
            )
        ext_groups += l_grps
        f_lamps, r_lamps = _build_lamp_flare_specs(kn5, light_items)
        for is_f, lamps, tag, quat in (
            (True, f_lamps, "lightglows_f", (-0.707107, 0.0, 0.0, 0.707107)),
            (False, r_lamps, "lightglows_r", (0.707107, 0.0, 0.0, 0.707107)),
        ):
            if not lamps:
                continue
            fname = f"{car_key}_{tag}_loda.meb"
            gmeb = G.build_lightglows_meb(lamps, fname, f"{car_key}_{tag}_loda".upper(), mat_res["flares_mtx"], is_front=is_f, encrypt_pos=encrypt_pos)
            if gmeb is not None:
                rel = f"vehicles\\{car_key}\\{fname}"
                meb_reports[rel] = _write_meb_file(gmeb, veh_dir / fname)
                ext_groups.append({
                    "name": f"{car_key}_{tag}_LOD0".upper(),
                    "offset": (0.0, 0.0, 0.0), "quat": quat, "userflags": 4096,
                    "lods": [{"name": f"{car_key}_{tag}_LODA".upper(), "filename": rel, "sphere": tuple(gmeb.sphere)}],
                })

    # --- Wheels, Wheel Blur, Discs, Calipers (centered on each hub in AMS 2 space) ---
    for corner, ams_c in CORNER_TO_AMS.items():
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        rim_items = list(plan.by_role.get(f"WHEEL_{corner}", [])) + list(plan.by_role.get(f"TYRE_{corner}", []))
        blur_items = list(plan.by_role.get(f"WHEEL_BLUR_{corner}", [])) or rim_items
        for items, tag, rkind, getter in (
            (rim_items, f"{car_key}_wheel_{ams_c}", "wheel", lambda p, c=corner: list(p.by_role.get(f"WHEEL_{c}", [])) + list(p.by_role.get(f"TYRE_{c}", []))),
            (blur_items, f"{car_key}_wheel_{ams_c}_blur", "wheel", lambda p, c=corner: (list(p.by_role.get(f"WHEEL_BLUR_{c}", [])) or list(p.by_role.get(f"WHEEL_{c}", []))) + list(p.by_role.get(f"TYRE_{c}", []))),
            (plan.by_role.get(f"DISC_{corner}", []), f"{car_key}_disc_{ams_c}", "disc", lambda p, c=corner: p.by_role.get(f"DISC_{c}", [])),
            (plan.by_role.get(f"CALIPER_{corner}", []), f"{car_key}_caliper_{ams_c}", "caliper", lambda p, c=corner: p.by_role.get(f"CALIPER_{c}", [])),
        ):
            if not items:
                continue
            w_grps = _emit_part_lods(
                kn5, items, mat_paths, tag, car_key, veh_dir,
                role_kind=rkind, corner=corner, pivot_offset=hub, lod_ratios=lod_spec_1, with_dmg=False,
                encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
                mat_paths_nonlight=mat_paths_nonlight, min_sphere_radius=0.42, meb_reports=meb_reports,
            )
            if has_ac_lods:
                append_ac_lod_mebs(
                    w_grps, loaded_lods, extra_lod_mats, getter, tag, car_key, veh_dir,
                    role_kind=rkind, corner=corner, pivot_offset=hub, with_dmg=False,
                    encrypt_pos=encrypt_pos, min_sphere_radius=0.42, meb_reports=meb_reports,
                )
            ext_groups += w_grps

    # --- Steering wheel (exterior LODA + cockpit CPIT) ---
    steer_off, steer_quat = ((0.34, 0.72, -0.30), (0.0, 0.0, 0.0, 1.0))
    if plan.steer_pivot_ac is not None:
        steer_off, steer_quat = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac)
    steer_ext = plan.by_role.get("STEERINGWHEEL_LODA") or plan.by_role.get("STEERINGWHEEL_CPIT", [])
    if steer_ext:
        s_grps = _emit_part_lods(
            kn5, steer_ext, mat_paths, f"{car_key}_steeringwheel", car_key, veh_dir,
            role_kind="steer", pivot_offset=steer_off, pivot_quat=steer_quat,
            lod_ratios=lod_spec_1, with_dmg=False, encrypt_pos=encrypt_pos,
            mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps, mat_paths_nonlight=mat_paths_nonlight,
            meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                s_grps, loaded_lods, extra_lod_mats, lambda p: p.by_role.get("STEERINGWHEEL_LODA") or p.by_role.get("STEERINGWHEEL_CPIT", []),
                f"{car_key}_steeringwheel", car_key, veh_dir,
                role_kind="steer", pivot_offset=steer_off, pivot_quat=steer_quat,
                with_dmg=False, encrypt_pos=encrypt_pos, meb_reports=meb_reports,
            )
        ext_groups += s_grps

    # --- Build display UV & LED layout (custom AC HUD `.bgui`/`.dds` when display exists, else universal MFD) ---
    disp_all_items = list(plan.by_role.get("DISPLAY_CPIT", [])) + list(plan.by_role.get("STEERINGWHEEL_CPIT", []))
    custom_hud = None
    if disp_all_items:
        try:
            custom_hud = kn5_hud.build_custom_ac_hud(
                kn5, plan, f"display_{car_key}", ac_data=acd, car_key=car_key, skin_dir=skin_dir,
            )
            if custom_hud:
                for key in ("bgui", "dds"):
                    rel = custom_hud.get(f"{key}_rel")
                    raw = custom_hud.get(f"{key}_bytes")
                    if rel and raw:
                        dst = out / rel.replace("\\", "/")
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(raw)
                if custom_hud.get("motec_bytes"):
                    (veh_dir / "motecdisplay.bin").write_bytes(custom_hud["motec_bytes"])
        except Exception as e:
            log(f"warning: custom HUD generation skipped ({e})")
            custom_hud = None
    dm_map = G.resolve_display_mappings(kn5, disp_all_items, custom_hud or G.DEFAULT_MFD_LAYOUT, mat_res, ac_data=acd)
    _def_lcd_uv = dm_map["display_uv_rect"]
    _disp_uv_rects = dm_map.get("display_uv_rects")
    _planar_lcd = bool(dm_map.get("custom_hud"))
    led_uv_map = dm_map["led_uv_map"]
    node_force_mats = dm_map["node_force_materials"]
    disp_node_kinds = dm_map["display_node_kinds"]

    # --- Cockpit view objects (`*_cockpit.vhf`) ---
    def add_cpit_role(
        items, stem_base, rkind, offset=(0.0, 0.0, 0.0), quat=(0.0, 0.0, 0.0, 1.0),
        with_dmg=False, force_mat=None, extra_node_mats=None, disp_rect=None, disp_rects=None,
        planar_lcd=False, led_uvs=None, disp_kinds=None,
    ):
        chunks = G.partition_assignments(items, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
        for ci, ch in enumerate(chunks, start=1):
            arrs0 = G._extract_group_arrays(
                kn5, ch, mat_paths, pivot_offset_ams2=offset, pivot_quat_xyzw=quat,
                force_material=force_mat, node_force_materials=extra_node_mats,
                mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
                mat_paths_nonlight=mat_paths_nonlight, mirror_mat_ids=mirror_mat_ids,
                mirror_nodes=mirror_nodes, node_z_nudges=node_z_nudges,
                display_uv_rect=disp_rect, display_uv_rects=disp_rects, planar_lcd_uvs=planar_lcd,
                rpm_led_uvs=led_uvs, display_node_kinds=disp_kinds,
            )
            if arrs0 is None:
                continue
            sub_list = G._split_arrays_by_verts(arrs0, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
            for si, arrs in enumerate(sub_list, start=1):
                suf = "" if (len(chunks) == 1 and len(sub_list) == 1) else f"{ci}" if len(sub_list) == 1 else f"{ci}_{si}"
                fname = f"{stem_base}{suf}_cpit.meb"
                meb = G.build_meb_from_arrays(arrs, fname, f"{stem_base}{suf}_cpit".upper(), role_kind=rkind, encrypt_pos=encrypt_pos)
                rel = f"vehicles\\{car_key}\\{fname}"
                meb_reports[rel] = _write_meb_file(meb, veh_dir / fname)
                dmg_rel = None
                if with_dmg:
                    dfname = f"{stem_base}{suf}_cpit_dmg.meb"
                    dmeb = BB.as_dmg(meb, dfname)
                    dmeb.name = f"{stem_base}{suf}_cpit_dmg".upper()
                    dmg_rel = f"vehicles\\{car_key}\\{dfname}"
                    meb_reports[dmg_rel] = _write_meb_file(dmeb, veh_dir / dfname)
                uflags = 2147483680 if rkind == "needle" else 2147483696
                cpit_objs.append({
                    "name": f"{stem_base}{suf}_cpit".upper(),
                    "filename": rel, "dmg_filename": dmg_rel,
                    "sphere": tuple(meb.sphere), "offset": offset, "quat": quat,
                    "userflags": uflags,
                })

    if plan.by_role.get("INTERIOR_CPIT"):
        add_cpit_role(plan.by_role["INTERIOR_CPIT"], f"{car_key}_interior", "interior", extra_node_mats=mirror_node_mats or None)
    if plan.by_role.get("STEERINGWHEEL_CPIT"):
        add_cpit_role(
            plan.by_role["STEERINGWHEEL_CPIT"], f"{car_key}_steeringwheel", "steer",
            offset=steer_off, quat=steer_quat,
            extra_node_mats={**mirror_node_mats, **node_force_mats},
            disp_rect=_def_lcd_uv, disp_rects=_disp_uv_rects, planar_lcd=_planar_lcd,
            led_uvs=led_uv_map, disp_kinds=disp_node_kinds,
        )
    if plan.by_role.get("DISPLAY_CPIT"):
        add_cpit_role(
            plan.by_role["DISPLAY_CPIT"], f"{car_key}_display", "display",
            extra_node_mats={**mirror_node_mats, **node_force_mats},
            disp_rect=_def_lcd_uv, disp_rects=_disp_uv_rects, planar_lcd=_planar_lcd,
            led_uvs=led_uv_map, disp_kinds=disp_node_kinds,
        )
    if plan.by_role.get("WINDOWS_CPIT") or plan.by_role.get("WINDOWS_LODA"):
        add_cpit_role(plan.by_role.get("WINDOWS_CPIT") or plan.by_role["WINDOWS_LODA"], f"{car_key}_windows", "windows")
    if plan.by_role.get("BODY"):
        add_cpit_role(plan.by_role["BODY"], f"{car_key}_body", "body", with_dmg=True)
    if plan.by_role.get("BONNET"):
        add_cpit_role(plan.by_role["BONNET"], f"{car_key}_bonnet", "body", with_dmg=True)

    # Analog gauge needles (`ARROW_*` -> `NEEDLE_*_CPIT`)
    for role, items in sorted(plan.by_role.items()):
        if not role.startswith("NEEDLE_"):
            continue
        pm = plan.needle_pivots_ac.get(role)
        noff, nquat = G.resolve_needle_pivot_ams2(kn5, items, pm, sibling_pivots=plan.needle_pivots_ac)
        stem = f"{car_key}_{role[:-5].lower()}"  # strip _CPIT
        add_cpit_role(items, stem, "needle", offset=noff, quat=nquat)

    # --- Ambient shadow DDS ---
    ambsh = G.build_ambient_shadow_dds(kn5)
    (veh_dir / f"{car_key}_ambsh.dds").write_bytes(ambsh)

    # --- Write .vhf, _cockpit.vhf, .rcf ---
    ext_vhf = kn5_vhf.build_exterior_vhf(car_key, ext_groups)
    cpit_vhf = kn5_vhf.build_cockpit_vhf(car_key, cpit_objs)
    rcf_xml = kn5_vhf.build_rcf(car_key, display_name, mat_res["paint_mats"])
    (veh_dir / f"{car_key}.vhf").write_text(ext_vhf, encoding="utf-8")
    (veh_dir / f"{car_key}_cockpit.vhf").write_text(cpit_vhf, encoding="utf-8")
    (veh_dir / f"{car_key}.rcf").write_text(rcf_xml, encoding="utf-8")
    (veh_dir / f"{car_key}_hr.rcf").write_text(rcf_xml, encoding="utf-8")

    warns = list(plan.warnings)
    bad_checks = [k for k, v in meb_reports.items() if v["check"] != "OK"]
    if bad_checks:
        warns.append(f"{len(bad_checks)} .meb check notices: {bad_checks[:5]}")

    report = {
        "mode": "standalone",
        "source_kn5": str(kp),
        "car_key": car_key,
        "display_name": display_name,
        "out_dir": str(out),
        "meb_count": len(meb_reports),
        "mtx_count": len(mat_res["mtx_files"]),
        "dds_count": len(mat_res["dds_files"]) + 1,
        "exterior_groups": len(ext_groups),
        "cockpit_objects": len(cpit_objs),
        "steer_pose_ams2": {"offset": [round(x, 5) for x in steer_off], "quat": [round(x, 5) for x in steer_quat]},
        "eye_ams2": [round(x, 4) for x in plan.eye_ams2],
        "classification": plan.summary(),
        "mebs": meb_reports,
        "warnings": warns,
    }
    (out / "kn5_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    log(f"standalone export complete: {len(meb_reports)} .meb, {len(mat_res['mtx_files'])} .mtx, {len(mat_res['dds_files'])+1} .dds -> {out}")
    return report


# ------------------------------------------------------------------ 2. Direct ams2kit Donor Project Integration
def _find_donor_slots(donor_mesh_files: dict):
    """Map donor `.meb` files by semantic slot using `ams2kit.mesh.donor_layout`."""
    parsed = BB._parse_all(donor_mesh_files)
    infos = L.classify_all([v[0] for v in parsed.values()])
    tri_counts = {st: sum(len(ib.indices) // 3 for ib in v[1].ibufs) for st, v in parsed.items()}
    skinned = {st: bool(v[1].has_bones) for st, v in parsed.items()}
    plan = L.make_plan(infos, tri_counts, skinned)
    return parsed, infos, plan


def build_for_project(
    project,
    kn5_path,
    *,
    ac_dir=None,
    skin_dir=None,
    overrides: dict = None,
    compressed_dds: bool = True,
    max_tex_dim: int = 2048,
    bake_detail: bool = True,
    apply_specs: bool = False,
    log=print,
) -> dict:
    """Direct zero-Blender KN5 -> `ams2kit` project mesh & material build.

    Populates:
      - `<project>/build/meshes/<donor_pak_path>` + `pak_manifest.json` (consumed directly by `build.py`)
      - `<project>/build/meshes/kn5_extras.json` (extra >60k split `.meb`s, `.mtx` XMLs, `.dds` textures,
        steering matrix pose, cockpit eye position, and ambient shadow texture)
    """
    from .. import actions, donor as donor_mod

    kp = Path(kn5_path)
    log(f"reading KN5 for project {project.name}: {kp}")
    kn5 = kn5_read.parse_kn5(kp)
    ac_root = Path(ac_dir) if ac_dir else kp.parent
    acd = ac_mod.load_ac_data(ac_root)
    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides)

    # Optionally sync extracted AC dimensions/specs into car.toml
    if apply_specs:
        apply_kn5_specs_to_project(project, plan, log=log)

    donor_meshes = actions._mesh_files(project)
    parsed, infos, dplan = _find_donor_slots(donor_meshes)
    car_key = project.key

    out_dir = project.build_dir / "meshes"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = out_dir / "_kn5_assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Convert KN5 materials & DDS textures
    mat_res = kn5_materials.convert_materials(
        kn5, plan, car_key,
        compressed_dds=compressed_dds, max_tex_dim=max_tex_dim, bake_detail=bake_detail,
        skin_dir=skin_dir, log=log,
    )
    extra_pak_files = {}  # pak_rel_path -> local file path under assets_dir
    for rel, data in {**mat_res["mtx_files"], **mat_res["dds_files"]}.items():
        dst = assets_dir.joinpath(*rel.split("\\"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        extra_pak_files[rel.lower()] = str(dst.relative_to(out_dir)).replace("\\", "/")

    # Ambient shadow
    ambsh_rel = f"vehicles\\{car_key}\\{car_key}_ambsh.dds"
    ambsh_dst = assets_dir.joinpath(*ambsh_rel.split("\\"))
    ambsh_dst.parent.mkdir(parents=True, exist_ok=True)
    ambsh_dst.write_bytes(G.build_ambient_shadow_dds(kn5))
    extra_pak_files[ambsh_rel] = str(ambsh_dst.relative_to(out_dir)).replace("\\", "/")

    # Identify primary donor host stems per role
    def pick_host(role, cpit=False, corner=None, blur=False, lod="a"):
        cands = [
            st for st, i in infos.items()
            if not i.dmg and i.role == role and i.cpit == cpit and i.corner == corner and i.blur == blur
            and (cpit or i.lod == lod)
            and not parsed[st][1].has_bones
        ]
        if not cands:
            return None
        # Prefer stem containing `_body_` for body role, else largest triangle count
        if role == "body":
            named = [s for s in cands if "_body_" in s.lower() or s.lower().endswith("_body")]
            if named:
                return named[0]
        return max(cands, key=lambda s: sum(len(ib.indices) for ib in parsed[s][1].ibufs))

    host_body = pick_host("body")
    host_lights = pick_host("lights")
    host_glass = pick_host("glass")
    host_int_ext = pick_host("interior", cpit=False)
    host_steer_ext = next((s for s, i in infos.items() if not i.dmg and not i.cpit and "steeringwheel" in s.lower()), None)
    host_int_cpit = next((s for s, i in infos.items() if not i.dmg and i.cpit and "interior" in s.lower() and not parsed[s][1].has_bones), None)
    host_steer_cpit = next((s for s, i in infos.items() if not i.dmg and i.cpit and "steeringwheel" in s.lower()), None)
    host_body_cpit = pick_host("body", cpit=True)
    host_glass_cpit = pick_host("glass", cpit=True)
    host_display_cpit = next((s for s, i in infos.items() if not i.dmg and i.cpit and "display" in s.lower()), None)
    host_flare_f = next((s for s, i in infos.items() if i.role == "flare" and ("_f_" in s.lower() or "front" in s.lower())), None)
    host_flare_r = next((s for s, i in infos.items() if i.role == "flare" and ("_r_" in s.lower() or "rear" in s.lower())), None)

    # Helper to write a rebuilt donor slot + its derived LODs and _dmg copies
    manifest_files = {}   # donor_pak_path -> relative file under out_dir
    meb_reports = {}
    built_stems = set()
    extra_ext_vhf_nodes = []
    extra_cpit_vhf_nodes = []
    mat_paths = mat_res["mat_paths"]
    mat_paths_nonlight = mat_res.get("mat_paths_nonlight") or {}
    mat_paths_redlight = mat_res.get("mat_paths_redlight") or {}
    mirror_mat_ids = mat_res.get("mirror_mat_ids") or set()
    mirror_nodes = set(getattr(plan, "mirror_nodes", None) or set())
    mirror_mtx_path = mat_res.get("mirror_mtx")
    mirror_node_mats = {ni: mirror_mtx_path for ni in mirror_nodes if mirror_mtx_path}
    node_z_nudges = dict(getattr(plan, "display_z_nudges", None) or {})
    mat_uv_scales = mat_res.get("mat_uv_scales") or {}
    mat_ao_maps = mat_res.get("mat_ao_maps") or {}

    def extract_arrs(
        items, *, pivot_offset_ams2=(0.0, 0.0, 0.0), pivot_quat_xyzw=(0.0, 0.0, 0.0, 1.0),
        force_material=None, node_force_materials=None, display_uv_rect=None, display_uv_rects=None,
        planar_lcd_uvs=False, rpm_led_uvs=None, display_node_kinds=None,
    ):
        return G._extract_group_arrays(
            kn5, items, mat_paths,
            pivot_offset_ams2=pivot_offset_ams2, pivot_quat_xyzw=pivot_quat_xyzw,
            force_material=force_material, node_force_materials=node_force_materials,
            mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight, mirror_mat_ids=mirror_mat_ids,
            mirror_nodes=mirror_nodes, node_z_nudges=node_z_nudges,
            display_uv_rect=display_uv_rect, display_uv_rects=display_uv_rects,
            planar_lcd_uvs=planar_lcd_uvs, rpm_led_uvs=rpm_led_uvs,
            display_node_kinds=display_node_kinds,
        )

    def write_slot(st, arrs, role_kind, cpit=False, extra_nodes_target=None, extra_prefix="part",
                   pivot_off=(0.0, 0.0, 0.0), pivot_quat=(0.0, 0.0, 0.0, 1.0), corner=""):
        if st is None or arrs is None:
            return
        donor_path, donor_m, _ = parsed[st]
        tmpl = BB._Template(donor_m)
        sub_list = G._split_arrays_by_verts(arrs, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)

        # First chunk goes into the donor slot itself
        fname = donor_path.replace("/", "\\").split("\\")[-1]
        meb0 = G.build_meb_from_arrays(sub_list[0], fname, donor_m.name or st.upper(), role_kind=role_kind, corner=corner, template=tmpl, encrypt_pos=True)
        dst = out_dir.joinpath(*donor_path.replace("/", "\\").split("\\"))
        meb_reports[donor_path] = _write_meb_file(meb0, dst)
        manifest_files[donor_path] = str(dst.relative_to(out_dir)).replace("\\", "/")
        built_stems.add(st)

        # Derived LODs / blur / _dmg belonging to this donor slot
        for child_st, pinfo in dplan.items():
            if child_st in built_stems or st not in pinfo["sources"]:
                continue
            c_path, c_donor_m, _ = parsed[child_st]
            if c_donor_m.has_bones:
                continue
            c_fname = c_path.replace("/", "\\").split("\\")[-1]
            c_dst = out_dir.joinpath(*c_path.replace("/", "\\").split("\\"))
            if pinfo["kind"] == "dmg" and pinfo["sources"][0] == st:
                dm = BB.as_dmg(meb0, c_fname)
                dm.name = (c_donor_m.name or child_st.upper())
                meb_reports[c_path] = _write_meb_file(dm, c_dst)
                manifest_files[c_path] = str(c_dst.relative_to(out_dir)).replace("\\", "/")
                built_stems.add(child_st)
            elif pinfo["kind"] == "lod" and pinfo["sources"][0] == st:
                ratio = max(0.35, float(pinfo["ratio"]))
                if role_kind in ("rim", "wheel", "disc", "caliper", "windows", "lights", "steer") or len(sub_list[0]["tris"]) <= 25000:
                    l_arrs = sub_list[0]
                elif sub_list[0].get("col") is not None:
                    p, n, u, t, tm, tlk, c = kn5_decimate.decimate_arrays(
                        sub_list[0]["pos"], sub_list[0]["nrm"], sub_list[0]["uv_meb"],
                        sub_list[0]["tris"], sub_list[0]["tri_mat"], ratio, sub_list[0].get("tri_light_kinds"), col=sub_list[0]["col"],
                    )
                    l_arrs = {"pos": p, "nrm": n, "uv_meb": u, "col": c, "tris": t, "tri_mat": tm, "mats": sub_list[0]["mats"], "tri_light_kinds": tlk}
                else:
                    p, n, u, t, tm, tlk = kn5_decimate.decimate_arrays(
                        sub_list[0]["pos"], sub_list[0]["nrm"], sub_list[0]["uv_meb"],
                        sub_list[0]["tris"], sub_list[0]["tri_mat"], ratio, sub_list[0].get("tri_light_kinds"),
                    )
                    l_arrs = {"pos": p, "nrm": n, "uv_meb": u, "tris": t, "tri_mat": tm, "mats": sub_list[0]["mats"], "tri_light_kinds": tlk}
                lm = G.build_meb_from_arrays(l_arrs, c_fname, c_donor_m.name or child_st.upper(), role_kind=role_kind, corner=corner, template=BB._Template(c_donor_m), encrypt_pos=True)
                meb_reports[c_path] = _write_meb_file(lm, c_dst)
                manifest_files[c_path] = str(c_dst.relative_to(out_dir)).replace("\\", "/")
                built_stems.add(child_st)
                # Also emit _dmg of this derived LOD if donor has one
                dmg_st = child_st + "_dmg"
                if dmg_st in parsed and dmg_st not in built_stems:
                    dp, d_dm, _ = parsed[dmg_st]
                    ddst = out_dir.joinpath(*dp.replace("/", "\\").split("\\"))
                    ddm = BB.as_dmg(lm, dp.rsplit("\\", 1)[-1])
                    ddm.name = (d_dm.name or dmg_st.upper())
                    meb_reports[dp] = _write_meb_file(ddm, ddst)
                    manifest_files[dp] = str(ddst.relative_to(out_dir)).replace("\\", "/")
                    built_stems.add(dmg_st)

        # Overflow chunks -> extra car-owned .meb + injected VHF nodes!
        for ei, extra_a in enumerate(sub_list[1:], start=2):
            efname = f"{car_key}_{extra_prefix}{ei}_{'cpit' if cpit else 'loda'}.meb"
            erel = f"vehicles\\{car_key}\\{efname}"
            emeb = G.build_meb_from_arrays(extra_a, efname, f"{car_key}_{extra_prefix}{ei}".upper(), role_kind=role_kind, corner=corner, template=tmpl, encrypt_pos=True)
            edst = assets_dir.joinpath(*erel.split("\\"))
            meb_reports[erel] = _write_meb_file(emeb, edst)
            extra_pak_files[erel] = str(edst.relative_to(out_dir)).replace("\\", "/")
            if extra_nodes_target is not None:
                extra_nodes_target.append({
                    "name": f"{car_key}_{extra_prefix}{ei}_{'cpit' if cpit else 'loda'}".upper(),
                    "filename": erel,
                    "sphere": [round(float(x), 6) for x in emeb.sphere],
                    "offset": [round(float(x), 6) for x in pivot_off],
                    "quat": [round(float(x), 6) for x in pivot_quat],
                    "userflags": 2147483696 if cpit else 112,
                })

    # 1. Body (BODY + BONNET + REARWING + WIPER combined, split automatically across overflow nodes)
    body_items = [a for r in ("BODY", "BONNET", "REARWING", "WIPER") for a in plan.by_role.get(r, [])]
    if body_items and host_body:
        arrs_b = extract_arrs(body_items)
        write_slot(host_body, arrs_b, "body", cpit=False, extra_nodes_target=extra_ext_vhf_nodes, extra_prefix="body_ext")
        if host_body_cpit:
            write_slot(host_body_cpit, arrs_b, "body", cpit=True, extra_nodes_target=extra_cpit_vhf_nodes, extra_prefix="body_cpit")

    # 2. Windows / Glass
    if plan.by_role.get("WINDOWS_LODA") and host_glass:
        write_slot(host_glass, extract_arrs(plan.by_role["WINDOWS_LODA"]), "windows")
    cpit_win = plan.by_role.get("WINDOWS_CPIT") or plan.by_role.get("WINDOWS_LODA", [])
    if cpit_win and host_glass_cpit:
        write_slot(host_glass_cpit, extract_arrs(cpit_win), "windows", cpit=True)

    # 3. Lights + Lightglows F/R
    light_items = plan.by_role.get("LIGHTS", [])
    if light_items and host_lights:
        write_slot(host_lights, extract_arrs(light_items), "lights",
                   extra_nodes_target=extra_ext_vhf_nodes, extra_prefix="lights")
        ltmpl = BB._Template(parsed[host_lights][1])
        f_lamps, r_lamps = _build_lamp_flare_specs(kn5, light_items, template=ltmpl)
        for host_fl, lamps, is_f in ((host_flare_f, f_lamps, True), (host_flare_r, r_lamps, False)):
            if host_fl and lamps:
                dp, dm, _ = parsed[host_fl]
                gmeb = G.build_lightglows_meb(lamps, dp.rsplit("\\", 1)[-1], dm.name or host_fl.upper(),
                                              mat_res["flares_mtx"], is_front=is_f, encrypt_pos=True)
                if gmeb is not None:
                    dst = out_dir.joinpath(*dp.replace("/", "\\").split("\\"))
                    meb_reports[dp] = _write_meb_file(gmeb, dst)
                    manifest_files[dp] = str(dst.relative_to(out_dir)).replace("\\", "/")
                    built_stems.add(host_fl)

    # 4. Wheels (Rims, Blur, Discs, Calipers; keep donor skinned Tyres for tyres.py!)
    for corner in ("FL", "FR", "RL", "RR"):
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        for role_key, d_role, is_blur in (
            (f"WHEEL_{corner}", "rim", False),
            (f"WHEEL_BLUR_{corner}", "rim", True),
            (f"DISC_{corner}", "disc", False),
            (f"CALIPER_{corner}", "caliper", False),
        ):
            items = plan.by_role.get(role_key, [])
            host = pick_host(d_role, cpit=False, corner=corner, blur=is_blur)
            if items and host:
                write_slot(host, extract_arrs(items, pivot_offset_ams2=hub), d_role, pivot_off=hub, corner=corner)

    # 5. Interior & Steering wheel & Display (fallback to INTERIOR_CPIT for exterior showroom view!)
    steer_off, steer_quat = ((0.34, 0.72, -0.30), (0.0, 0.0, 0.0, 1.0))
    if plan.steer_pivot_ac is not None:
        steer_off, steer_quat = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac)
    int_ext_items = plan.by_role.get("INTERIOR_LODA") or plan.by_role.get("INTERIOR_CPIT", [])
    if int_ext_items and host_int_ext:
        write_slot(host_int_ext, extract_arrs(int_ext_items, node_force_materials=mirror_node_mats or None), "interior",
                   extra_nodes_target=extra_ext_vhf_nodes, extra_prefix="int_ext")
    if plan.by_role.get("INTERIOR_CPIT") and host_int_cpit:
        write_slot(host_int_cpit, extract_arrs(plan.by_role["INTERIOR_CPIT"], node_force_materials=mirror_node_mats or None), "interior",
                   cpit=True, extra_nodes_target=extra_cpit_vhf_nodes, extra_prefix="interior")
    if (plan.by_role.get("STEERINGWHEEL_LODA") or plan.by_role.get("STEERINGWHEEL_CPIT")) and host_steer_ext:
        st_items = plan.by_role.get("STEERINGWHEEL_LODA") or plan.by_role["STEERINGWHEEL_CPIT"]
        write_slot(host_steer_ext, extract_arrs(st_items, pivot_offset_ams2=steer_off, pivot_quat_xyzw=steer_quat),
                   "steer", pivot_off=steer_off, pivot_quat=steer_quat)
    donor_disp_layout = (
        G.extract_display_layout_from_meb(parsed[host_display_cpit][1])
        if host_display_cpit and host_display_cpit in parsed
        else None
    )
    proj_disp_all = list(plan.by_role.get("DISPLAY_CPIT", [])) + list(plan.by_role.get("STEERINGWHEEL_CPIT", []))
    proj_custom_hud = None
    if proj_disp_all:
        try:
            proj_custom_hud = kn5_hud.build_custom_ac_hud(
                kn5, plan, f"display_{car_key}", ac_data=acd, car_key=car_key, skin_dir=skin_dir,
            )
            if proj_custom_hud:
                for key in ("bgui", "dds"):
                    rel = proj_custom_hud.get(f"{key}_rel")
                    raw = proj_custom_hud.get(f"{key}_bytes")
                    if rel and raw:
                        dst = assets_dir.joinpath(*rel.replace("/", "\\").split("\\"))
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(raw)
                        extra_pak_files[rel.replace("/", "\\").lower()] = str(dst.relative_to(out_dir)).replace("\\", "/")
                if proj_custom_hud.get("motec_bytes"):
                    m_rel = f"vehicles\\{car_key}\\motecdisplay.bin"
                    m_dst = assets_dir.joinpath(*m_rel.split("\\"))
                    m_dst.parent.mkdir(parents=True, exist_ok=True)
                    m_dst.write_bytes(proj_custom_hud["motec_bytes"])
                    extra_pak_files[m_rel] = str(m_dst.relative_to(out_dir)).replace("\\", "/")
        except Exception as e:
            log(f"warning: custom HUD generation skipped in project build ({e})")
            proj_custom_hud = None
    proj_dm = G.resolve_display_mappings(kn5, proj_disp_all, proj_custom_hud or donor_disp_layout, mat_res, ac_data=acd)
    if plan.by_role.get("STEERINGWHEEL_CPIT") and host_steer_cpit:
        write_slot(
            host_steer_cpit,
            extract_arrs(
                plan.by_role["STEERINGWHEEL_CPIT"], pivot_offset_ams2=steer_off, pivot_quat_xyzw=steer_quat,
                node_force_materials={**mirror_node_mats, **proj_dm["node_force_materials"]},
                display_uv_rect=proj_dm["display_uv_rect"],
                display_uv_rects=proj_dm.get("display_uv_rects"),
                planar_lcd_uvs=bool(proj_dm.get("custom_hud")),
                rpm_led_uvs=proj_dm["led_uv_map"],
                display_node_kinds=proj_dm["display_node_kinds"],
            ),
            "steer", cpit=True, pivot_off=steer_off, pivot_quat=steer_quat,
        )
    if plan.by_role.get("DISPLAY_CPIT") and host_display_cpit:
        write_slot(
            host_display_cpit,
            extract_arrs(
                plan.by_role["DISPLAY_CPIT"],
                node_force_materials={**mirror_node_mats, **proj_dm["node_force_materials"]},
                display_uv_rect=proj_dm["display_uv_rect"],
                display_uv_rects=proj_dm.get("display_uv_rects"),
                planar_lcd_uvs=bool(proj_dm.get("custom_hud")),
                rpm_led_uvs=proj_dm["led_uv_map"],
                display_node_kinds=proj_dm["display_node_kinds"],
            ),
            "display", cpit=True,
        )

    # 6. Collapse all untouched non-tyre donor meshes so no donor geometry ghosts through
    collapsed_n = 0
    for st, (dp, dm, raw_bytes) in parsed.items():
        if st in built_stems:
            continue
        i = infos[st]
        # Keep donor skinned tyres (resized by tyres.py) and donor shadow plane
        if i.role in ("tire", "shadow"):
            continue
        cm = BB.collapsed(R.parse(raw_bytes, dp.rsplit("\\", 1)[-1]))
        dst = out_dir.joinpath(*dp.replace("/", "\\").split("\\"))
        meb_reports[dp] = _write_meb_file(cm, dst)
        manifest_files[dp] = str(dst.relative_to(out_dir)).replace("\\", "/")
        collapsed_n += 1

    # Save manifests consumed by build.py
    (out_dir / "pak_manifest.json").write_text(json.dumps(manifest_files, indent=1), encoding="utf-8")
    extras = {
        "source_kn5": str(kp),
        "extra_pak_files": extra_pak_files,
        "extra_ext_vhf_nodes": extra_ext_vhf_nodes,
        "extra_cpit_vhf_nodes": extra_cpit_vhf_nodes,
        "steer_pose_ams2": {"offset": [round(float(x), 6) for x in steer_off], "quat": [round(float(x), 6) for x in steer_quat]},
        "eye_ams2": [round(float(x), 4) for x in plan.eye_ams2],
        "drive_side": plan.drive_side,
        "dimensions": plan.dimensions,
        "paint_mats": mat_res["paint_mats"],
    }
    (out_dir / "kn5_extras.json").write_text(json.dumps(extras, indent=1), encoding="utf-8")
    (out_dir / "manifest.json").write_text(json.dumps({
        "source_kn5": str(kp),
        "mode": "kn5_direct",
        "built_slots": len(built_stems),
        "collapsed_slots": collapsed_n,
        "extra_ext_nodes": len(extra_ext_vhf_nodes),
        "extra_cpit_nodes": len(extra_cpit_vhf_nodes),
        "files": meb_reports,
        "warnings": plan.warnings,
    }, indent=1), encoding="utf-8")

    # Persist source path in car.toml [kn5]
    project.update({"kn5": {"source": str(kp), "ac_dir": str(ac_dir or ""), "mode": "direct"}})
    project.cfg["model"]["use_model"] = True
    project.save()

    log(f"KN5 direct project build done: {len(built_stems)} donor slots rebuilt, {len(extra_ext_vhf_nodes)+len(extra_cpit_vhf_nodes)} overflow nodes, {collapsed_n} donor slots hidden, {len(extra_pak_files)} materials/textures.")
    return {
        "meshes": len(manifest_files),
        "built_slots": len(built_stems),
        "overflow_nodes": len(extra_ext_vhf_nodes) + len(extra_cpit_vhf_nodes),
        "collapsed_slots": collapsed_n,
        "assets": len(extra_pak_files),
        "drive_side": plan.drive_side,
        "dimensions": plan.dimensions,
        "warnings": plan.warnings,
    }


def apply_kn5_specs_to_project(project, plan: kn5_classify.ClassificationPlan, log=print) -> dict:
    """Copy auto-measured KN5 dimensions & optional AC data/*.ini specs into `project.cfg`."""
    dims = plan.dimensions
    ac = plan.ac_specs
    ch = project.cfg["chassis"]
    pt = project.cfg["powertrain"]
    updated = {}

    if dims.get("wheelbase_m"):
        ch["wheelbase_m"] = dims["wheelbase_m"]
        updated["wheelbase_m"] = dims["wheelbase_m"]
    if dims.get("track_front_m"):
        ch["track_front_m"] = dims["track_front_m"]
        updated["track_front_m"] = dims["track_front_m"]
    if dims.get("track_rear_m"):
        ch["track_rear_m"] = dims["track_rear_m"]
        updated["track_rear_m"] = dims["track_rear_m"]
    if dims.get("tyre_size_front"):
        ch["tyre_size"] = dims["tyre_size_front"]
        updated["tyre_size"] = dims["tyre_size_front"]
    if dims.get("tyre_size_rear") and dims["tyre_size_rear"] != dims.get("tyre_size_front"):
        ch["tyre_size_rear"] = dims["tyre_size_rear"]
        updated["tyre_size_rear"] = dims["tyre_size_rear"]
    ch["geometry_reference"] = "visual"

    # Optional AC data/*.ini physics overrides
    if ac.get("mass_kg"):
        ch["mass_kg"] = ac["mass_kg"]
        updated["mass_kg"] = ac["mass_kg"]
    if ac.get("rear_weight"):
        ch["rear_weight"] = ac["rear_weight"]
    if ac.get("torque_curve") and ac.get("gears"):
        pt["type"] = "ice"
        pt["torque_curve"] = ac["torque_curve"]
        pt["gears"] = ac["gears"]
        if ac.get("final_drive"):
            pt["final_drive"] = ac["final_drive"]
        if ac.get("rev_limit"):
            pt["rev_limit"] = ac["rev_limit"]
        if ac.get("power_kw"):
            pt["power_kw"] = ac["power_kw"]
        if ac.get("torque_nm"):
            pt["torque_nm"] = ac["torque_nm"]
        if ac.get("drivetrain"):
            pt["drivetrain"] = ac["drivetrain"]
        updated["powertrain"] = "ice (from AC data/)"

    project.cfg["kn5"]["eye_ams2"] = list(plan.eye_ams2)
    project.save()
    log(f"applied KN5 dimensions/specs to car.toml: {updated}")
    return updated
