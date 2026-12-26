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

from .. import liveries as liveries_mod
from ..mesh import blend_bridge as BB, donor_layout as L, meb_read as R, meb_write as W
from . import ac_data as ac_mod, kn5_classify, kn5_decimate, kn5_geometry as G, kn5_hud, kn5_materials, kn5_read, kn5_vhf

CORNER_TO_AMS = {"FL": "lf", "FR": "rf", "RL": "lr", "RR": "rr"}
AMS_TO_CORNER = {"lf": "FL", "rf": "FR", "lr": "RL", "rr": "RR"}


def _clean_car_key(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", name).strip("_").lower()
    if not s or not s[0].isalpha():
        s = "car_" + s
    return s[:38]


def _build_lamp_flare_specs(
    kn5,
    light_items,
    template=None,
    *,
    graphics_offset=(0.0, 0.0, 0.0),
    donor_light_ids: dict | None = None,
    outward_offset_m: float = 0.015,
):
    """Group classified LIGHTS assignments into front & rear billboard flare descriptors.

    If a single KN5 lamp mesh spans both sides of the car (e.g. merged `BRAKE_LIGHTS` / `LIGHTS_DAY`),
    splits it into left (`x > +0.15`) and right (`x < -0.15`) clusters and shifts each cluster outward
    along its averaged face normal by `+outward_offset_m` (`0.015 m`) to avoid lens clipping.
    """
    front, rear = [], []
    by_kind = {}
    for a in light_items:
        if not a.light_kind:
            continue
        by_kind.setdefault(a.light_kind, []).append(a)
    for kind, items in by_kind.items():
        pts, nrms = [], []
        for a in items:
            nd = kn5.nodes[a.node_idx]
            wp = kn5.world_positions(nd)
            if len(wp):
                p = G.ac_to_ams2_transform(wp, graphics_offset=graphics_offset)
                pts.append(p)
                wn = kn5.world_normals(nd)
                if len(wn):
                    nrms.append(G.ac_to_ams2_transform(wn, is_vector=True))
                else:
                    nrms.append(np.zeros_like(p))
        if not pts:
            continue
        all_p = np.concatenate(pts, axis=0)
        all_n = np.concatenate(nrms, axis=0)
        is_front = kind.startswith(("HEADLIGHT", "DRL"))
        fallback_n = np.array([0.0, 0.0, -1.0 if is_front else 1.0], dtype=np.float64)

        def _append_cluster_flares(c_kind: str, mask=None):
            sub_p = all_p[mask] if mask is not None else all_p
            sub_n = all_n[mask] if mask is not None else all_n
            if not len(sub_p):
                return []
            ext = np.ptp(sub_p, axis=0)
            diam = max(float(np.linalg.norm(ext)), 0.02)
            # Split wide horizontal light bars along X into compact flares following actual lamp geometry
            if float(ext[0]) > 0.16 and float(ext[0]) > 2.2 * max(float(ext[1]), float(ext[2]), 0.01):
                sz_bar = float(np.clip(max(float(ext[1]), float(ext[2])) * 0.75, 0.035, 0.075))
                x_lo, x_hi = float(sub_p[:, 0].min()), float(sub_p[:, 0].max())
                out = []
                for qf in (0.18, 0.50, 0.82):
                    xt = x_lo + qf * (x_hi - x_lo)
                    band = np.abs(sub_p[:, 0] - xt) <= 0.08
                    if not band.any():
                        nearest = int(np.argmin(np.abs(sub_p[:, 0] - xt)))
                        band = np.zeros(len(sub_p), dtype=bool)
                        band[nearest] = True
                    bp = sub_p[band]
                    bn = sub_n[band]
                    cent = bp.mean(axis=0)
                    nv = bn.mean(axis=0)
                    nl = float(np.linalg.norm(nv))
                    dir_v = (nv / nl) if nl > 1e-4 else fallback_n
                    out.append((c_kind, cent + dir_v * float(outward_offset_m), sz_bar))
                return out
            sz_c = float(np.clip(diam * 0.45, 0.035, 0.11 if is_front else 0.085))
            cent = sub_p.mean(axis=0)
            nv = sub_n.mean(axis=0)
            nl = float(np.linalg.norm(nv))
            dir_v = (nv / nl) if nl > 1e-4 else fallback_n
            return [(c_kind, cent + dir_v * float(outward_offset_m), sz_c)]

        # Split bilaterally symmetric lamp meshes into left & right clusters
        clusters = []
        if all_p[:, 0].min() < -0.25 and all_p[:, 0].max() > 0.25:
            left_m = all_p[:, 0] > 0.15
            right_m = all_p[:, 0] < -0.15
            if int(left_m.sum()) > 0:
                k_l = re.sub(r"_[LR]$", "_L", kind) if kind.endswith(("_L", "_R")) else kind
                clusters.extend(_append_cluster_flares(k_l, left_m))
            if int(right_m.sum()) > 0:
                k_r = re.sub(r"_[LR]$", "_R", kind) if kind.endswith(("_L", "_R")) else kind
                clusters.extend(_append_cluster_flares(k_r, right_m))
        if not clusters:
            clusters.extend(_append_cluster_flares(kind, None))

        for c_kind, cent, sz_c in clusters:
            lid, inten = G.resolve_light_id(c_kind, cent, template, donor_light_ids=donor_light_ids)
            rec = {"pos_ams2": tuple(float(x) for x in cent), "light_id": lid, "intensity": inten, "size": sz_c, "kind": c_kind}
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


def _decimate_lod_arrays(arrs: dict, ratio: float, lod_tag: str) -> dict:
    """Decimate arrays cleanly for `lodc`/`lodd`, preserving `uv1_meb`, `col`, and `det_sign`."""
    if ratio >= 0.96 or lod_tag.lower() in ("cpit", "loda", "lodb"):
        return arrs
    col = arrs.get("col")
    uv1 = arrs.get("uv1_meb")
    res = kn5_decimate.decimate_arrays(
        arrs["pos"], arrs["nrm"], arrs["uv_meb"], arrs["tris"], arrs["tri_mat"],
        ratio, arrs.get("tri_light_kinds"), col=col, uv1=uv1, lod_tag=lod_tag,
    )
    if uv1 is not None and col is not None:
        p, n, u, t, tm, tlk, c_out, u1_out = res
    elif uv1 is not None:
        p, n, u, t, tm, tlk, u1_out = res
        c_out = None
    elif col is not None:
        p, n, u, t, tm, tlk, c_out = res
        u1_out = None
    else:
        p, n, u, t, tm, tlk = res
        c_out, u1_out = None, None
    out = {
        "pos": p, "nrm": n, "uv_meb": u, "tris": t, "tri_mat": tm,
        "mats": arrs["mats"], "tri_light_kinds": tlk,
        "det_sign": arrs.get("det_sign", 1.0),
    }
    if c_out is not None:
        out["col"] = c_out
    if u1_out is not None:
        out["uv1_meb"] = u1_out
    return out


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
    extract_quat=None,
    lod_ratios=(("loda", 1.0), ("lodb", 0.55)),
    with_dmg: bool = True,
    encrypt_pos: bool = False,
    force_material: str | None = None,
    mat_uv_scales: dict | None = None,
    mat_uv1_scales: dict | None = None,
    mat_ao_maps: dict | None = None,
    mat_paths_nonlight: dict | None = None,
    mat_paths_redlight: dict | None = None,
    mirror_mat_ids: set | None = None,
    mirror_nodes: set | None = None,
    mirror_slots: dict | None = None,
    node_z_nudges: dict | None = None,
    node_force_materials: dict | None = None,
    display_uv_rect=None,
    display_uv_rects: dict | None = None,
    planar_lcd_uvs: bool = False,
    rpm_led_uvs: dict | None = None,
    display_node_kinds: dict | None = None,
    graphics_offset=(0.0, 0.0, 0.0),
    donor_light_ids: dict | None = None,
    lod_distances: list[float] | None = None,
    min_sphere_radius: float = 0.0,
    max_verts: int = G.MAX_VERTS_PER_MEB,
    max_tris: int = G.MAX_TRIS_PER_MEB,
    meb_reports: dict = None,
):
    """Build partitioned LODA..LODD + optional `_dmg` `.meb` files for one logical exterior part.

    When animated/pivoted parts (`wheel`, `disc`, `caliper`, `steer`) split across multiple `.meb`
    chunks, groups all split parts under one parent VHF LOD node (`parts`) so exact node names
    (`WHEEL_LF_LOD0` etc.) and transform pivots are preserved without `_LF1` renames.
    """
    chunks = G.partition_assignments(items, max_verts=max_verts, max_tris=max_tris)
    keep_single_node = role_kind in ("wheel", "disc", "caliper", "steer")
    extracted_subs = []
    eff_extract_quat = extract_quat if extract_quat is not None else pivot_quat

    if keep_single_node and len(items) > 0:
        arrs_all = G._extract_group_arrays(
            kn5, items, mat_paths,
            pivot_offset_ams2=pivot_offset,
            pivot_quat_xyzw=eff_extract_quat,
            force_material=force_material,
            node_force_materials=node_force_materials,
            mat_uv_scales=mat_uv_scales,
            mat_uv1_scales=mat_uv1_scales,
            mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight,
            mat_paths_redlight=mat_paths_redlight,
            mirror_mat_ids=mirror_mat_ids,
            mirror_nodes=mirror_nodes,
            mirror_slots=mirror_slots,
            node_z_nudges=node_z_nudges,
            display_uv_rect=display_uv_rect,
            display_uv_rects=display_uv_rects,
            planar_lcd_uvs=planar_lcd_uvs,
            rpm_led_uvs=rpm_led_uvs,
            display_node_kinds=display_node_kinds,
            graphics_offset=graphics_offset,
        )
        if G.can_fit_single_meb(arrs_all, max_verts=65000, max_tris_per_mat=65000):
            extracted_subs = [(1, 1, 1, arrs_all)]

    if not extracted_subs:
        for ci, ch in enumerate(chunks, start=1):
            arrs0 = G._extract_group_arrays(
                kn5, ch, mat_paths,
                pivot_offset_ams2=pivot_offset,
                pivot_quat_xyzw=eff_extract_quat,
                force_material=force_material,
                node_force_materials=node_force_materials,
                mat_uv_scales=mat_uv_scales,
                mat_uv1_scales=mat_uv1_scales,
                mat_ao_maps=mat_ao_maps,
                mat_paths_nonlight=mat_paths_nonlight,
                mat_paths_redlight=mat_paths_redlight,
                mirror_mat_ids=mirror_mat_ids,
                mirror_nodes=mirror_nodes,
                mirror_slots=mirror_slots,
                node_z_nudges=node_z_nudges,
                display_uv_rect=display_uv_rect,
                display_uv_rects=display_uv_rects,
                planar_lcd_uvs=planar_lcd_uvs,
                rpm_led_uvs=rpm_led_uvs,
                display_node_kinds=display_node_kinds,
                graphics_offset=graphics_offset,
            )
            if arrs0 is None:
                continue
            sub_list = G._split_arrays_by_verts(arrs0, max_verts=max_verts, max_tris=max_tris)
            for si, arrs in enumerate(sub_list, start=1):
                extracted_subs.append((ci, si, len(sub_list), arrs))

    total_parts = len(extracted_subs)
    vhf_groups = []
    grouped_lods_by_tag = {}
    uflags = 48 if role_kind in ("lights", "interior") else (32 if role_kind in ("disc", "caliper", "steer") else 112)

    for ci, si, n_sub, arrs in extracted_subs:
        suffix = "" if total_parts == 1 else (f"{ci}" if n_sub == 1 else f"{ci}_{si}")
        part_stem = f"{base_stem}{suffix}"
        if role_kind in ("wheel", "disc", "caliper", "windows", "lights", "steer") or len(arrs["tris"]) <= 25000:
            active_lods = (lod_ratios[0],)
        else:
            active_lods = lod_ratios
        lods_meta = []
        for lod_tag, ratio in active_lods:
            lod_arrs = _decimate_lod_arrays(arrs, ratio, lod_tag)
            if len(lod_arrs["tris"]) == 0:
                continue
            fname = f"{part_stem}_{lod_tag}.meb"
            meb = G.build_meb_from_arrays(
                lod_arrs, fname, f"{part_stem}_{lod_tag}".upper(),
                role_kind=role_kind, corner=corner, donor_light_ids=donor_light_ids, encrypt_pos=encrypt_pos,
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

            entry = {
                "name": f"{part_stem}_{lod_tag}".upper(),
                "filename": rel,
                "sphere": tuple(meb.sphere),
                "dmg_filename": dmg_rel,
            }
            lods_meta.append(entry)
            if keep_single_node:
                grouped_lods_by_tag.setdefault(lod_tag, []).append(entry)

        if lods_meta and not keep_single_node:
            grp = {
                "name": f"{part_stem}_LOD0".upper(),
                "offset": pivot_offset,
                "quat": pivot_quat,
                "userflags": uflags,
                "lods": lods_meta,
            }
            if lod_distances:
                grp["distances"] = lod_distances
            vhf_groups.append(grp)

    if keep_single_node and grouped_lods_by_tag:
        merged_lods = []
        for lod_tag, parts in grouped_lods_by_tag.items():
            if len(parts) == 1:
                merged_lods.append(parts[0])
            else:
                uni = None
                for pt in parts:
                    uni = kn5_vhf._union_sphere(uni, pt["sphere"])
                merged_lods.append({
                    "name": f"{base_stem}_{lod_tag}".upper(),
                    "filename": parts[0]["filename"],
                    "sphere": uni or parts[0]["sphere"],
                    "dmg_filename": parts[0].get("dmg_filename"),
                    "parts": parts,
                })
        grp = {
            "name": f"{base_stem}_LOD0".upper(),
            "offset": pivot_offset,
            "quat": pivot_quat,
            "userflags": uflags,
            "lods": merged_lods,
        }
        if lod_distances:
            grp["distances"] = lod_distances
        vhf_groups.append(grp)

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
    extract_quat=None,
    with_dmg: bool = False,
    encrypt_pos: bool = False,
    graphics_offset=(0.0, 0.0, 0.0),
    donor_light_ids: dict | None = None,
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
        lod_mirror_slots = dict(getattr(lod_plan, "mirror_slots", None) or {})
        lod_z_nudges = dict(getattr(lod_plan, "display_z_nudges", None) or {})
        lod_mirror_mats = {ni: lm["mirror_mtx"] for ni in lod_mirror_nodes if lm.get("mirror_mtx")} or None
        chunks = G.partition_assignments(items, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
        lod_arrs_list = []
        for ch in chunks:
            arrs0 = G._extract_group_arrays(
                lod_kn5, ch, l_mat_paths,
                pivot_offset_ams2=pivot_offset,
                pivot_quat_xyzw=(extract_quat if extract_quat is not None else pivot_quat),
                node_force_materials=lod_mirror_mats,
                mat_uv_scales=lm.get("mat_uv_scales"),
                mat_uv1_scales=lm.get("mat_uv1_scales"),
                mat_ao_maps=lm.get("mat_ao_maps"),
                mat_paths_nonlight=lm.get("mat_paths_nonlight"),
                mat_paths_redlight=lm.get("mat_paths_redlight"),
                mirror_mat_ids=lm.get("mirror_mat_ids"),
                mirror_nodes=lod_mirror_nodes,
                mirror_slots=lod_mirror_slots,
                node_z_nudges=lod_z_nudges,
                graphics_offset=graphics_offset,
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
                role_kind=role_kind, corner=corner, donor_light_ids=donor_light_ids, encrypt_pos=encrypt_pos,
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
    ac_root = Path(ac_dir) if ac_dir else kp.parent
    acd = ac_mod.load_ac_data(ac_root)
    if acd["found_files"]:
        log(f"loaded AC data files: {', '.join(acd['found_files'])}")
    kp, lod_redirected = ac_mod.resolve_primary_kn5(kp, ac_root, ac_data=acd)
    if lod_redirected:
        log(f"redirected primary KN5 via lods.ini [LOD_0] -> {kp.name}")

    log(f"reading KN5: {kp}")
    kn5 = kn5_read.parse_kn5(kp)
    kn5_read.apply_model_replacements(kn5, acd, log=log)

    hud_ov = (overrides or {}).get("hud_overrides")
    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides, hud_overrides=hud_ov)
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
        skin_dir=skin_dir, extra_lods=loaded_lods, ac_data=acd, log=log,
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
    mirror_slots = dict(getattr(plan, "mirror_slots", None) or {})
    mirror_mtx_path = mat_res.get("mirror_mtx")
    mirror_node_mats = {ni: mirror_mtx_path for ni in mirror_nodes if mirror_mtx_path}
    node_z_nudges = dict(getattr(plan, "display_z_nudges", None) or {})
    mat_uv_scales = mat_res.get("mat_uv_scales") or {}
    mat_uv1_scales = mat_res.get("mat_uv1_scales") or {}
    mat_ao_maps = mat_res.get("mat_ao_maps") or {}
    graphics_offset = tuple(getattr(plan, "graphics_offset", (0.0, 0.0, 0.0)))
    lods_distances = acd.get("lods_distances") or None
    meb_reports = {}
    ext_groups = []
    cpit_objs = []
    extra_lod_mats = mat_res.get("extra_lod_mats") or {}
    has_ac_lods = bool(loaded_lods)
    lod_spec_body = (("loda", 1.0),) if (has_ac_lods or not generate_lods) else (("loda", 1.0), ("lodc", 0.45), ("lodd", 0.22))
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
        (int_ext_all, f"{car_key}_interior", "interior", lod_spec_1, False, lambda p: p.by_role.get("INTERIOR_CPIT", []) + p.by_role.get("INTERIOR_LODA", []) + p.by_role.get("INTERIOR_LR", [])),
    ):
        if not items:
            continue
        grps = _emit_part_lods(
            kn5, items, mat_paths, stem_tag, car_key, veh_dir,
            role_kind=rkind, lod_ratios=lods_cfg, with_dmg=dmg,
            encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales,
            mat_ao_maps=mat_ao_maps, mat_paths_nonlight=mat_paths_nonlight,
            mirror_mat_ids=mirror_mat_ids, mirror_nodes=mirror_nodes, mirror_slots=mirror_slots,
            node_z_nudges=node_z_nudges, node_force_materials=mirror_node_mats or None,
            graphics_offset=graphics_offset, lod_distances=lods_distances if rkind == "body" else None,
            meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                grps, loaded_lods, extra_lod_mats, getter, stem_tag, car_key, veh_dir,
                role_kind=rkind, with_dmg=dmg, encrypt_pos=encrypt_pos,
                graphics_offset=graphics_offset, meb_reports=meb_reports,
            )
        ext_groups += grps

    # --- Lights + Lightglows F/R billboards ---
    light_items = plan.by_role.get("LIGHTS", [])
    if light_items:
        l_grps = _emit_part_lods(
            kn5, light_items, mat_paths, f"{car_key}_lights", car_key, veh_dir,
            role_kind="lights", lod_ratios=lod_spec_1, with_dmg=True,
            encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales,
            mat_ao_maps=mat_ao_maps, mat_paths_redlight=mat_paths_redlight,
            graphics_offset=graphics_offset, meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                l_grps, loaded_lods, extra_lod_mats, lambda p: p.by_role.get("LIGHTS", []),
                f"{car_key}_lights", car_key, veh_dir, role_kind="lights", with_dmg=True,
                encrypt_pos=encrypt_pos, graphics_offset=graphics_offset, meb_reports=meb_reports,
            )
        ext_groups += l_grps
        f_lamps, r_lamps = _build_lamp_flare_specs(kn5, light_items, graphics_offset=graphics_offset)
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

    # --- Wheels, Wheel Blur, Discs, Calipers (centered on each hub, un-tilting AC static camber/toe) ---
    for corner, ams_c in CORNER_TO_AMS.items():
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        wquat = (getattr(plan, "wheel_quats_ams2", None) or {}).get(corner)
        rim_items = list(plan.by_role.get(f"WHEEL_{corner}", [])) + list(plan.by_role.get(f"TYRE_{corner}", []))
        wheel_getter = lambda p, c=corner: list(p.by_role.get(f"WHEEL_{c}", [])) + list(p.by_role.get(f"TYRE_{c}", []))
        if rim_items:
            w_grps = _emit_part_lods(
                kn5, rim_items, mat_paths, f"{car_key}_wheel_{ams_c}", car_key, veh_dir,
                role_kind="wheel", corner=corner, pivot_offset=hub, extract_quat=wquat, lod_ratios=lod_spec_1, with_dmg=False,
                encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales,
                mat_ao_maps=mat_ao_maps, mat_paths_nonlight=mat_paths_nonlight,
                graphics_offset=graphics_offset, min_sphere_radius=0.42, meb_reports=meb_reports,
            )
            if has_ac_lods:
                append_ac_lod_mebs(
                    w_grps, loaded_lods, extra_lod_mats, wheel_getter, f"{car_key}_wheel_{ams_c}", car_key, veh_dir,
                    role_kind="wheel", corner=corner, pivot_offset=hub, extract_quat=wquat, with_dmg=False,
                    encrypt_pos=encrypt_pos, graphics_offset=graphics_offset, min_sphere_radius=0.42, meb_reports=meb_reports,
                )
            ext_groups += w_grps
            # Fix 2: Reuse the exact same solid static 3D wheel .meb in the WHEEL_*_BLUR slot (LODA/LODB)
            for src_grp in w_grps:
                blur_lods = []
                for ld in src_grp.get("lods") or []:
                    ld_c = dict(ld)
                    ld_c["name"] = re.sub(rf"(WHEEL_{ams_c})(_LOD[A-D])", r"\1_BLUR\2", ld["name"], flags=re.I)
                    if ld.get("parts"):
                        ld_c["parts"] = [
                            {**pt, "name": re.sub(rf"(WHEEL_{ams_c})", r"\1_BLUR", pt["name"], flags=re.I)}
                            for pt in ld["parts"]
                        ]
                    blur_lods.append(ld_c)
                blur_grp = dict(src_grp)
                blur_grp["name"] = f"{car_key}_wheel_{ams_c}_blur_lod0".upper()
                blur_grp["lods"] = blur_lods
                ext_groups.append(blur_grp)
        for items, tag, rkind, getter in (
            (plan.by_role.get(f"DISC_{corner}", []), f"{car_key}_disc_{ams_c}", "disc", lambda p, c=corner: p.by_role.get(f"DISC_{c}", [])),
            (plan.by_role.get(f"CALIPER_{corner}", []), f"{car_key}_caliper_{ams_c}", "caliper", lambda p, c=corner: p.by_role.get(f"CALIPER_{c}", [])),
        ):
            if not items:
                continue
            w_grps = _emit_part_lods(
                kn5, items, mat_paths, tag, car_key, veh_dir,
                role_kind=rkind, corner=corner, pivot_offset=hub, extract_quat=wquat, lod_ratios=lod_spec_1, with_dmg=False,
                encrypt_pos=encrypt_pos, mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales,
                mat_ao_maps=mat_ao_maps, mat_paths_nonlight=mat_paths_nonlight,
                graphics_offset=graphics_offset, min_sphere_radius=0.42, meb_reports=meb_reports,
            )
            if has_ac_lods:
                append_ac_lod_mebs(
                    w_grps, loaded_lods, extra_lod_mats, getter, tag, car_key, veh_dir,
                    role_kind=rkind, corner=corner, pivot_offset=hub, extract_quat=wquat, with_dmg=False,
                    encrypt_pos=encrypt_pos, graphics_offset=graphics_offset, min_sphere_radius=0.42, meb_reports=meb_reports,
                )
            ext_groups += w_grps

    # --- Steering wheel (exterior LODA + cockpit CPIT) ---
    steer_off, steer_quat = ((0.34, 0.72, -0.30), (0.0, 0.0, 0.0, 1.0))
    if plan.steer_pivot_ac is not None:
        steer_off, steer_quat = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac, graphics_offset=graphics_offset)
    steer_ext = plan.by_role.get("STEERINGWHEEL_LODA") or plan.by_role.get("STEERINGWHEEL_CPIT", [])
    if steer_ext:
        s_grps = _emit_part_lods(
            kn5, steer_ext, mat_paths, f"{car_key}_steeringwheel", car_key, veh_dir,
            role_kind="steer", pivot_offset=steer_off, pivot_quat=steer_quat,
            lod_ratios=lod_spec_1, with_dmg=False, encrypt_pos=encrypt_pos,
            mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight, graphics_offset=graphics_offset, meb_reports=meb_reports,
        )
        if has_ac_lods:
            append_ac_lod_mebs(
                s_grps, loaded_lods, extra_lod_mats,
                lambda p: p.by_role.get("STEERINGWHEEL_LODA") or p.by_role.get("STEERINGWHEEL_CPIT", []) or p.by_role.get("STEERINGWHEEL_LR", []),
                f"{car_key}_steeringwheel", car_key, veh_dir,
                role_kind="steer", pivot_offset=steer_off, pivot_quat=steer_quat,
                with_dmg=False, encrypt_pos=encrypt_pos, graphics_offset=graphics_offset, meb_reports=meb_reports,
            )
        ext_groups += s_grps

    # --- Build display UV & LED layout (custom AC HUD `.bgui`/`.dds` when display exists, else universal MFD) ---
    disp_all_items = list(plan.by_role.get("DISPLAY_CPIT", [])) + list(plan.by_role.get("STEERINGWHEEL_CPIT", []))
    custom_hud = None
    if disp_all_items:
        try:
            custom_hud = kn5_hud.build_custom_ac_hud(
                kn5, plan, f"display_{car_key}", ac_data=acd, car_key=car_key, skin_dir=skin_dir,
                donor_has_rearcam=False,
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
    for ra in dm_map.get("rearcam_items") or []:
        mirror_nodes.add(ra.node_idx)
        mirror_slots.setdefault(ra.node_idx, "center")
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
        planar_lcd=False, led_uvs=None, disp_kinds=None, min_sphere_radius=0.0, group_split=False,
        extract_quat=None,
    ):
        chunks = G.partition_assignments(items, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
        subs = []
        eff_q = extract_quat if extract_quat is not None else quat
        for ci, ch in enumerate(chunks, start=1):
            arrs0 = G._extract_group_arrays(
                kn5, ch, mat_paths, pivot_offset_ams2=offset, pivot_quat_xyzw=eff_q,
                force_material=force_mat, node_force_materials=extra_node_mats,
                mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales, mat_ao_maps=mat_ao_maps,
                mat_paths_nonlight=mat_paths_nonlight, mirror_mat_ids=mirror_mat_ids,
                mirror_nodes=mirror_nodes, mirror_slots=mirror_slots, node_z_nudges=node_z_nudges,
                display_uv_rect=disp_rect, display_uv_rects=disp_rects, planar_lcd_uvs=planar_lcd,
                rpm_led_uvs=led_uvs, display_node_kinds=disp_kinds, graphics_offset=graphics_offset,
            )
            if arrs0 is None:
                continue
            sub_list = G._split_arrays_by_verts(arrs0, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
            for si, arrs in enumerate(sub_list, start=1):
                subs.append((ci, si, len(sub_list), arrs))

        uflags = 2147483680 if rkind == "needle" else 2147483696
        part_entries = []
        for ci, si, n_sub, arrs in subs:
            suf = "" if len(subs) == 1 else (f"{ci}" if n_sub == 1 else f"{ci}_{si}")
            fname = f"{stem_base}{suf}_cpit.meb"
            meb = G.build_meb_from_arrays(arrs, fname, f"{stem_base}{suf}_cpit".upper(), role_kind=rkind, encrypt_pos=encrypt_pos)
            if min_sphere_radius > 0.0 and meb.sphere[3] < min_sphere_radius:
                meb.sphere = (meb.sphere[0], meb.sphere[1], meb.sphere[2], float(min_sphere_radius))
            rel = f"vehicles\\{car_key}\\{fname}"
            meb_reports[rel] = _write_meb_file(meb, veh_dir / fname)
            dmg_rel = None
            if with_dmg:
                dfname = f"{stem_base}{suf}_cpit_dmg.meb"
                dmeb = BB.as_dmg(meb, dfname)
                dmeb.name = f"{stem_base}{suf}_cpit_dmg".upper()
                dmg_rel = f"vehicles\\{car_key}\\{dfname}"
                meb_reports[dmg_rel] = _write_meb_file(dmeb, veh_dir / dfname)
            entry = {
                "name": f"{stem_base}{suf}_cpit".upper(),
                "filename": rel, "dmg_filename": dmg_rel,
                "sphere": tuple(meb.sphere), "offset": offset, "quat": quat,
                "userflags": uflags,
            }
            if group_split:
                part_entries.append(entry)
            else:
                cpit_objs.append(entry)
        if group_split and part_entries:
            if len(part_entries) == 1:
                cpit_objs.append(part_entries[0])
            else:
                uni = None
                for pt in part_entries:
                    uni = kn5_vhf._union_sphere(uni, pt["sphere"])
                cpit_objs.append({
                    "name": f"{stem_base}_cpit".upper(),
                    "filename": part_entries[0]["filename"],
                    "dmg_filename": part_entries[0].get("dmg_filename"),
                    "sphere": uni or part_entries[0]["sphere"],
                    "offset": offset, "quat": quat, "userflags": uflags,
                    "parts": part_entries,
                })

    if plan.by_role.get("INTERIOR_CPIT"):
        add_cpit_role(plan.by_role["INTERIOR_CPIT"], f"{car_key}_interior", "interior", extra_node_mats=mirror_node_mats or None)
    if plan.by_role.get("STEERINGWHEEL_CPIT"):
        add_cpit_role(
            plan.by_role["STEERINGWHEEL_CPIT"], f"{car_key}_steeringwheel", "steer",
            offset=steer_off, quat=steer_quat,
            extra_node_mats={**mirror_node_mats, **node_force_mats},
            disp_rect=_def_lcd_uv, disp_rects=_disp_uv_rects, planar_lcd=_planar_lcd,
            led_uvs=led_uv_map, disp_kinds=disp_node_kinds, group_split=True,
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

    # Cockpit wheels, wheel blur, discs, calipers (for open-wheel spin & steer in cockpit view)
    for corner, ams_c in CORNER_TO_AMS.items():
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        wquat = (getattr(plan, "wheel_quats_ams2", None) or {}).get(corner)
        rim_cpit = list(plan.by_role.get(f"WHEEL_{corner}", [])) + list(plan.by_role.get(f"TYRE_{corner}", []))
        if rim_cpit:
            n_cp_before = len(cpit_objs)
            add_cpit_role(rim_cpit, f"{car_key}_wheel_{ams_c}", "wheel", offset=hub, extract_quat=wquat, min_sphere_radius=0.42, group_split=True)
            # Fix 2: Reuse the exact same solid static 3D wheel .meb in the cockpit WHEEL_*_BLUR_CPIT slot
            for src_obj in list(cpit_objs[n_cp_before:]):
                b_obj = dict(src_obj)
                b_obj["name"] = f"{car_key}_wheel_{ams_c}_blur_cpit".upper()
                if src_obj.get("parts"):
                    b_obj["parts"] = [
                        {**pt, "name": re.sub(rf"(WHEEL_{ams_c})", r"\1_BLUR", pt["name"], flags=re.I)}
                        for pt in src_obj["parts"]
                    ]
                cpit_objs.append(b_obj)
        for c_items, c_stem, c_rk in (
            (list(plan.by_role.get(f"DISC_{corner}", [])), f"{car_key}_disc_{ams_c}", "disc"),
            (list(plan.by_role.get(f"CALIPER_{corner}", [])), f"{car_key}_caliper_{ams_c}", "caliper"),
        ):
            if c_items:
                add_cpit_role(c_items, c_stem, c_rk, offset=hub, extract_quat=wquat, min_sphere_radius=0.42, group_split=True)

    # Analog gauge needles (`ARROW_*` -> `NEEDLE_*_CPIT`)
    for role, items in sorted(plan.by_role.items()):
        if not role.startswith("NEEDLE_"):
            continue
        pm = plan.needle_pivots_ac.get(role)
        noff, nquat = G.resolve_needle_pivot_ams2(kn5, items, pm, sibling_pivots=plan.needle_pivots_ac, graphics_offset=graphics_offset)
        stem = f"{car_key}_{role[:-5].lower()}"  # strip _CPIT
        add_cpit_role(items, stem, "needle", offset=noff, quat=nquat)

    # --- Ambient shadow DDS ---
    ambsh = G.build_ambient_shadow_dds(kn5)
    (veh_dir / f"{car_key}_ambsh.dds").write_bytes(ambsh)

    # --- Write .vhf, _cockpit.vhf, .rcf + recomputed bounding spheres + CustomLiveries Overrides XML ---
    meb_sph = {k.lower(): tuple(v["sphere"]) for k, v in meb_reports.items()}
    min_pats = {"wheel": 0.42, "disc": 0.42, "caliper": 0.42}
    ext_vhf, _ = kn5_vhf.recompute_vhf_spheres(kn5_vhf.build_exterior_vhf(car_key, ext_groups), meb_sph, min_radius_by_pattern=min_pats)
    cpit_vhf, _ = kn5_vhf.recompute_vhf_spheres(kn5_vhf.build_cockpit_vhf(car_key, cpit_objs), meb_sph, min_radius_by_pattern=min_pats)
    rcf_xml = kn5_vhf.build_rcf(car_key, display_name, mat_res["paint_mats"], liveries=mat_res.get("liveries") or None)
    (veh_dir / f"{car_key}.vhf").write_text(ext_vhf, encoding="utf-8")
    (veh_dir / f"{car_key}_cockpit.vhf").write_text(cpit_vhf, encoding="utf-8")
    (veh_dir / f"{car_key}.rcf").write_text(rcf_xml, encoding="utf-8")
    (veh_dir / f"{car_key}_hr.rcf").write_text(rcf_xml, encoding="utf-8")

    overrides_xml = liveries_mod.build_overrides_xml(
        car_key,
        mat_res.get("liveries") or [],
        has_carbon_layer=bool(mat_res.get("has_carbon_layer")),
    )
    ov_dir = out / "Vehicles" / "Textures" / "CustomLiveries" / "Overrides" / car_key
    ov_dir.mkdir(parents=True, exist_ok=True)
    stale_ov = ov_dir / f"{car_key}.xml"
    if stale_ov.is_file():
        stale_ov.unlink()
    (ov_dir / f"{car_key}_dist.xml").write_text(overrides_xml, encoding="utf-8")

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
    ac_root = Path(ac_dir) if ac_dir else kp.parent
    acd = ac_mod.load_ac_data(ac_root)
    kp, lod_redirected = ac_mod.resolve_primary_kn5(kp, ac_root, ac_data=acd)
    if lod_redirected:
        log(f"redirected primary KN5 via lods.ini [LOD_0] -> {kp.name}")
    log(f"reading KN5 for project {project.name}: {kp}")
    kn5 = kn5_read.parse_kn5(kp)
    kn5_read.apply_model_replacements(kn5, acd, log=log)
    hud_ov = (overrides or {}).get("hud_overrides")
    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides, hud_overrides=hud_ov)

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
        skin_dir=skin_dir, ac_data=acd, log=log,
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
    mirror_slots = dict(getattr(plan, "mirror_slots", None) or {})
    mirror_mtx_path = mat_res.get("mirror_mtx")
    mirror_node_mats = {ni: mirror_mtx_path for ni in mirror_nodes if mirror_mtx_path}
    node_z_nudges = dict(getattr(plan, "display_z_nudges", None) or {})
    mat_uv_scales = mat_res.get("mat_uv_scales") or {}
    mat_uv1_scales = mat_res.get("mat_uv1_scales") or {}
    mat_ao_maps = mat_res.get("mat_ao_maps") or {}
    graphics_offset = tuple(getattr(plan, "graphics_offset", (0.0, 0.0, 0.0)))

    def extract_arrs(
        items, *, pivot_offset_ams2=(0.0, 0.0, 0.0), pivot_quat_xyzw=(0.0, 0.0, 0.0, 1.0),
        force_material=None, node_force_materials=None, display_uv_rect=None, display_uv_rects=None,
        planar_lcd_uvs=False, rpm_led_uvs=None, display_node_kinds=None,
    ):
        return G._extract_group_arrays(
            kn5, items, mat_paths,
            pivot_offset_ams2=pivot_offset_ams2, pivot_quat_xyzw=pivot_quat_xyzw,
            force_material=force_material, node_force_materials=node_force_materials,
            mat_uv_scales=mat_uv_scales, mat_uv1_scales=mat_uv1_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight, mat_paths_redlight=mat_paths_redlight,
            mirror_mat_ids=mirror_mat_ids, mirror_nodes=mirror_nodes, mirror_slots=mirror_slots,
            node_z_nudges=node_z_nudges,
            display_uv_rect=display_uv_rect, display_uv_rects=display_uv_rects,
            planar_lcd_uvs=planar_lcd_uvs, rpm_led_uvs=rpm_led_uvs,
            display_node_kinds=display_node_kinds,
            graphics_offset=graphics_offset,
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
                m_lod = re.search(r"_(lod[a-d])\b", c_fname, re.I)
                child_lod_tag = "cpit" if cpit else (m_lod.group(1).lower() if m_lod else "lodb")
                if role_kind in ("rim", "wheel", "disc", "caliper", "windows", "lights", "steer") or len(sub_list[0]["tris"]) <= 25000:
                    l_arrs = sub_list[0]
                else:
                    l_arrs = _decimate_lod_arrays(sub_list[0], ratio, child_lod_tag)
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
        f_lamps, r_lamps = _build_lamp_flare_specs(kn5, light_items, template=ltmpl, graphics_offset=graphics_offset)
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

    # 4. Wheels (Rims, Blur, Discs, Calipers; populate BOTH exterior and cockpit slots)
    # Fix 2: Always use solid static WHEEL_{corner} in both static and blur slots (never AC RIM_BLUR planes).
    for corner in ("FL", "FR", "RL", "RR"):
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        wquat = (getattr(plan, "wheel_quats_ams2", None) or {}).get(corner) or (0.0, 0.0, 0.0, 1.0)
        for role_key, d_role, is_blur in (
            (f"WHEEL_{corner}", "rim", False),
            (f"WHEEL_{corner}", "rim", True),
            (f"DISC_{corner}", "disc", False),
            (f"CALIPER_{corner}", "caliper", False),
        ):
            items = plan.by_role.get(role_key, [])
            if not items:
                continue
            w_arrs = extract_arrs(items, pivot_offset_ams2=hub, pivot_quat_xyzw=wquat)
            host_ext = pick_host(d_role, cpit=False, corner=corner, blur=is_blur)
            if host_ext:
                write_slot(host_ext, w_arrs, d_role, pivot_off=hub, corner=corner)
            host_cp = pick_host(d_role, cpit=True, corner=corner, blur=is_blur)
            if host_cp:
                write_slot(host_cp, w_arrs, d_role, cpit=True, pivot_off=hub, corner=corner)

    # 5. Interior & Steering wheel & Display (prefer INTERIOR_CPIT over INTERIOR_LR)
    steer_off, steer_quat = ((0.34, 0.72, -0.30), (0.0, 0.0, 0.0, 1.0))
    if plan.steer_pivot_ac is not None:
        steer_off, steer_quat = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac, graphics_offset=graphics_offset)
    int_ext_items = plan.by_role.get("INTERIOR_CPIT") or plan.by_role.get("INTERIOR_LODA", [])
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

    # Write CustomLiveries Overrides template (`_dist.xml`, matching vanilla AMS 2 so .rcf liveries are not clobbered)
    ov_rel = f"vehicles\\textures\\customliveries\\overrides\\{car_key}\\{car_key}_dist.xml"
    ov_xml = liveries_mod.build_overrides_xml(
        car_key,
        mat_res.get("liveries") or [],
        has_carbon_layer=bool(mat_res.get("has_carbon_layer")),
    )
    ov_dst = assets_dir.joinpath(*ov_rel.split("\\"))
    ov_dst.parent.mkdir(parents=True, exist_ok=True)
    ov_dst.write_text(ov_xml, encoding="utf-8")
    extra_pak_files[ov_rel] = str(ov_dst.relative_to(out_dir)).replace("\\", "/")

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
