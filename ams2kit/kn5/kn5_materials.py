"""Convert Assetto Corsa KN5 materials & embedded textures -> AMS 2 `.mtx` XML + compressed DDS textures.

Produces:
  - `mtx_files`: {pak_rel_path: bytes}  e.g. `vehicles\\<car>\\<car>_<mat>.mtx`
  - `dds_files`: {pak_rel_path: bytes}  e.g. `vehicles\\textures\\<car>\\<mat>_diff.dds`
  - `mat_paths`: {kn5_mat_id: mtx_path} referenced by `.meb` IndexBuffers
  - `paint_mat_ids`: list of KN5 material indices classified as bodywork paint (for `.rcf` liveries)
"""
from pathlib import Path
import re

import numpy as np

from .. import materials as ams_mats, textures as ams_tex
from .kn5_classify import ClassificationPlan, classify_display_node
from .kn5_read import Kn5File, resolve_material_csp_overrides


def _slug(s: str, max_len: int = 32) -> str:
    clean = re.sub(r"[^a-z0-9_]+", "_", s.lower()).strip("_")
    return (clean or "mat")[:max_len]


def convert_materials(
    kn5: Kn5File,
    plan: ClassificationPlan,
    car_key: str,
    *,
    compressed_dds: bool = True,
    max_tex_dim: int = 2048,
    bake_detail: bool = True,
    skin_dir=None,
    all_skins: list | None = None,
    preserve_skin_order: bool = False,
    extra_lods: list | None = None,
    ac_data: dict | None = None,
    stem_prefix: str = "",
    log=print,
) -> dict:
    """Convert all materials referenced by non-SKIP assignments in `plan`.

    When `all_skins` (list of AC skin dicts from `ac_data.list_ac_skins`) is supplied, converts overriding
    textures for every AC skin so AMS 2 `.rcf` exposes all liveries (`LIVERY="51"`, `"52"`, ...).
    """
    import hashlib
    car_key = car_key.lower()
    used_mids = sorted({a.mat_id for a in plan.assignments if a.role != "SKIP" and 0 <= a.mat_id < len(kn5.materials)})

    skin_files = {}
    skin_files_by_stem = {}
    if skin_dir:
        sp = Path(skin_dir)
        if sp.is_dir():
            for f in sorted(sp.iterdir(), key=lambda p: (0 if p.suffix.lower() == ".dds" else 1, p.name.lower())):
                if f.is_file() and f.suffix.lower() in (".dds", ".png", ".jpg", ".jpeg", ".tga"):
                    fl = f.name.lower()
                    if fl in ("preview.jpg", "preview.png", "livery.png"):
                        continue
                    skin_files[fl] = f
                    skin_files_by_stem.setdefault(f.stem.lower(), f)
            if skin_files:
                log(f"AC skin '{sp.name}': {len(skin_files)} texture override(s) prioritized over embedded KN5")

    mtx_files = {}
    dds_files = {}
    mat_paths = {}
    mat_paths_nonlight = {}
    mat_paths_redlight = {}
    mirror_mat_ids = set()
    mat_uv_scales = {}
    mat_uv1_scales = {}
    mat_ao_maps = {}
    paint_mats = []
    used_names = set()
    mat_conv_specs = []
    has_carbon_layer = False
    csp_mat_ovs = resolve_material_csp_overrides(kn5, ac_data) if ac_data else {}

    # Cache already-processed identical raw texture blobs to avoid duplicating DDS across materials
    tex_cache = {}  # key tuple -> pak_path

    # Precompute per-material max UV span across meshes so cylindrical tyre treads vs square rims are distinguished
    mat_uv_spans = {}
    for nd in kn5.mesh_nodes():
        if nd.uv is None or len(nd.uv) < 3 or nd.mat_id < 0:
            continue
        u_sp = float(nd.uv[:, 0].max() - nd.uv[:, 0].min())
        v_sp = float(nd.uv[:, 1].max() - nd.uv[:, 1].min())
        prev_u, prev_v = mat_uv_spans.get(nd.mat_id, (0.0, 0.0))
        mat_uv_spans[nd.mat_id] = (max(prev_u, u_sp), max(prev_v, v_sp))

    def raw_tex_embedded(name, src_kn5=None):
        if not name:
            return None
        nl = name.lower()
        if src_kn5 is not None:
            t_lod = src_kn5.textures_by_name.get(nl)
            if t_lod and t_lod.data:
                return t_lod.data
        t = kn5.textures_by_name.get(nl)
        return t.data if (t and t.data) else None

    def raw_tex(name, src_kn5=None):
        if not name:
            return None, False
        nl = name.lower()
        sf = skin_files.get(nl) or skin_files_by_stem.get(Path(name).stem.lower())
        if sf is not None:
            return sf.read_bytes(), True
        return raw_tex_embedded(name, src_kn5), False

    def emit_standard_material(km, mid: int, ams_sh: str, stem: str, *, record_uv_ao: bool = True, force_glow_rgb=None, src_kn5=None, uv_out=None, uv1_out=None, ao_out=None):
        csp_ov = csp_mat_ovs.get(mid) if src_kn5 is None else None
        csp_tex = (csp_ov or {}).get("textures") or {}
        t_diff_name = csp_tex.get("TXDIFFUSE") or csp_tex.get("txDiffuse") or km.tex("txDiffuse")
        t_maps_name = csp_tex.get("TXMAPS") or csp_tex.get("txMaps") or km.tex("txMaps")
        t_norm_name = csp_tex.get("TXNORMAL") or csp_tex.get("txNormal") or km.tex("txNormal")
        t_det_name = csp_tex.get("TXDETAIL") or csp_tex.get("txDetail") or km.tex("txDetail")
        t_det_norm_name = csp_tex.get("TXNORMALDETAIL") or csp_tex.get("txNormalDetail") or km.tex("txNormalDetail")
        t_em_name = csp_tex.get("TXEMISSIVE") or csp_tex.get("txEmissive") or km.tex("txEmissive") or km.tex("txGlow")
        t_blur_name = km.tex("txBlur")

        diff_b, diff_from_skin = raw_tex(t_diff_name, src_kn5)
        maps_b, _ = raw_tex(t_maps_name, src_kn5)
        norm_b, _ = raw_tex(t_norm_name, src_kn5)
        det_b, _ = raw_tex(t_det_name, src_kn5)
        det_norm_b, _ = raw_tex(t_det_norm_name, src_kn5)
        em_b, _ = raw_tex(t_em_name, src_kn5)
        # Never treat a normal-map placeholder in txBlur (e.g. EXT_TYRE txBlur=NM.dds) as a diffuse blur map!
        blur_is_nm = bool(t_blur_name and any(k in t_blur_name.lower() for k in ("nm.", "_nm", "norm", "bump")))
        blur_b, _ = (None, False) if blur_is_nm else raw_tex(t_blur_name, src_kn5)

        eff_blend = csp_ov["blend_mode"] if (csp_ov and csp_ov.get("blend_mode") is not None) else km.blend_mode
        eff_at = csp_ov["alpha_tested"] if (csp_ov and csp_ov.get("alpha_tested") is not None) else km.alpha_tested
        is_strictly_opaque = (int(eff_blend) == 0 and int(eff_at) == 0)
        is_glass_shader = ams_sh in ("glass", "glass_windscreen", "dashboard_glass", "gauges_glass", "light_lens_glassy")
        keep_alpha = is_glass_shader or (
            (not is_strictly_opaque)
            and ams_sh in ("vehicles_basic_alphatest", "vehicles_basic_translucent", "wheels_translucent", "grille_radiator", "grille_mesh_translucent", "leds_emissive", "vehicles_basic_lights_alphatest")
        )
        is_light = ams_sh in ("vehicles_basic_lights", "vehicles_basic_lights_alphatest", "gauges_backlit", "leds_steeringwheel", "mechanical_exhaust")
        ml = km.name.lower()
        eff_props = dict(km.props)
        if csp_ov and csp_ov.get("props"):
            for pk, pv in csp_ov["props"].items():
                v1 = float(pv[0]) if pv else 0.0
                v2 = (float(pv[0]), float(pv[1])) if len(pv) >= 2 else (v1, 0.0)
                v3 = (float(pv[0]), float(pv[1]), float(pv[2])) if len(pv) >= 3 else (v1, v1, v1)
                v4 = (float(pv[0]), float(pv[1]), float(pv[2]), float(pv[3])) if len(pv) >= 4 else (v3[0], v3[1], v3[2], 1.0)
                eff_props[pk] = (v1, v2, v3, v4)

        def _ep1(name, default):
            v = eff_props.get(name)
            return float(v[0]) if v is not None else float(default)

        use_det = _ep1("useDetail", 0.0) > 0.5
        det_mult = round(_ep1("detailUVMultiplier", 1.0), 2)
        ks_diff_r = round(_ep1("ksDiffuse", 0.4), 2)
        ks_amb_r = round(_ep1("ksAmbient", 0.3), 2)

        eff_shader = (csp_ov.get("shader") or km.shader) if csp_ov else km.shader
        conv = ams_tex.ac_maps_to_ams2(
            diff_bytes=diff_b,
            maps_bytes=maps_b,
            norm_bytes=norm_b,
            detail_bytes=det_b,
            detail_norm_bytes=det_norm_b,
            emissive_bytes=em_b if is_light else None,
            props=eff_props,
            ams_shader=ams_sh,
            keep_alpha=keep_alpha,
            is_light=is_light,
            bake_detail=bake_detail,
            compressed=compressed_dds,
            max_dim=max_tex_dim,
            mat_name=km.name,
            detail_name=t_det_name or "",
            diff_name=t_diff_name or "",
            force_glow_rgb=force_glow_rgb,
            ac_shader=eff_shader,
        )

        if record_uv_ao:
            u_tgt = uv_out if uv_out is not None else mat_uv_scales
            u1_tgt = uv1_out if uv1_out is not None else mat_uv1_scales
            a_tgt = ao_out if ao_out is not None else mat_ao_maps
            if conv.get("uv_scale", 1.0) > 1.01:
                u_tgt[mid] = float(conv["uv_scale"])
            if conv.get("uv1_scale", 1.0) > 1.01:
                u1_tgt[mid] = float(conv["uv1_scale"])
            if conv.get("ao_rgb") is not None:
                a_tgt[mid] = conv["ao_rgb"]

        tex_prefix = f"vehicles\\textures\\{car_key}\\{stem}"
        tex_paths = {}
        mat_hint = (
            "redlight" if force_glow_rgb is not None
            else "int_glass" if (ams_sh in ("glass", "glass_windscreen") and (ml.startswith("int_") or "int_window" in ml or "int_windshield" in ml))
            else "ext_glass" if ams_sh in ("glass", "glass_windscreen")
            else "metal" if (not is_light and any(k in ml for k in ("grey", "gray", "exhaust", "metal", "steel", "chrome", "alu", "silver", "pipe", "muffler", "tip", "titan")))
            else "pattern" if conv.get("uv_scale", 1.0) > 1.01
            else ""
        )

        # Diffuse (deduplicated ONLY when source texture, shader, tint hint, light flag, alpha, AND detail match!)
        d_key = (
            "diff",
            ams_sh,
            is_light,
            mat_hint,
            (t_diff_name or f"synth_{mid}").lower(),
            diff_from_skin,
            keep_alpha,
            ks_diff_r,
            ks_amb_r,
            bool(bake_detail and use_det and det_b),
            (t_det_name or "").lower() if (bake_detail and use_det) else "",
            det_mult if (bake_detail and use_det) else 0.0,
            round(conv.get("uv_scale", 1.0), 2),
        )
        if d_key in tex_cache:
            tex_paths["diff"] = tex_cache[d_key]
        else:
            dp = f"{tex_prefix}_diff.dds"
            dds_files[dp] = conv["diff"]
            tex_cache[d_key] = dp
            tex_paths["diff"] = dp

        # Specular (include ams_sh + mat_hint + hw_detail flag so paint/glass/metal/plastic never collide!)
        s_key = (
            "spec",
            ams_sh,
            is_light,
            mat_hint,
            conv.get("uv_scale", 1.0) > 1.01,
            (t_maps_name or f"synth_{mid}").lower(),
            round(km.prop1("ksSpecular", 0.3), 2),
            round(km.prop1("ksSpecularEXP", 40.0), 1),
        )
        if s_key in tex_cache:
            tex_paths["spec"] = tex_cache[s_key]
        else:
            sp = f"{tex_prefix}_spec.dds"
            dds_files[sp] = conv["spec"]
            tex_cache[s_key] = sp
            tex_paths["spec"] = sp

        # Normal (use detail normal map key when hardware-tiled detail is active!)
        used_norm_name = t_det_norm_name if (conv.get("uv_scale", 1.0) > 1.01 and t_det_norm_name) else t_norm_name
        if conv["has_normal"] and conv["norm"]:
            n_key = (
                "norm",
                (used_norm_name or f"synth_{mid}").lower(),
                round(float(conv.get("norm_tile_mult", 1.0)), 2),
                conv.get("uv_scale", 1.0) > 1.05,
            )
            if n_key in tex_cache:
                tex_paths["norm"] = tex_cache[n_key]
            else:
                np_path = f"{tex_prefix}_norm.dds"
                dds_files[np_path] = conv["norm"]
                tex_cache[n_key] = np_path
                tex_paths["norm"] = np_path
        else:
            tex_paths["norm"] = r"vehicles\textures\common_normal_dummy.dds"

        # Keep bodywork2 strictly on bodywork2.fx (verified permutation: USE_FRESNEL + scalar fresnelFactor,
        # opaque Alpha=255, no unsupported FRESNEL_MAPPING define and no Alpha=0 mixed_carbon_vinyls mask).
        emit_sh = ams_sh

        # Glow / Emissive
        if conv["glow"]:
            gp = f"{tex_prefix}_glow.dds"
            dds_files[gp] = conv["glow"]
            tex_paths["glow"] = gp

        # Wheel, tyre & brake-disc spinning blur textures (`blurredDiffuseTexture` + `blurredSpecularTexture`)
        if ams_sh in ("wheels", "wheels_rim", "tyres", "wheels_translucent", "wheels_disc"):
            u_sp, v_sp = mat_uv_spans.get(mid, (1.0, 1.0))
            roll_axis = 0 if v_sp >= u_sp else 1
            name_tread = any(k in (ml + " " + (t_diff_name or "").lower()) for k in ("tread", "battistrada", "banda", "groove", "slick"))
            is_uv_tiled = (u_sp > 1.35 or v_sp > 1.35)
            has_ac_txblur = bool(blur_b) and not blur_is_nm

            def _prop_resize_512(rgba_in: np.ndarray) -> np.ndarray:
                h_i, w_i = rgba_in.shape[:2]
                if max(h_i, w_i) <= 512:
                    return rgba_in
                sc = 512.0 / float(max(h_i, w_i))
                nw = max(16, int(round(w_i * sc)))
                nh = max(16, int(round(h_i * sc)))
                return ams_tex._resize_rgba(rgba_in, nw, nh)

            bd_key = ("blur_diff", tex_paths["diff"], (t_blur_name or "").lower(), has_ac_txblur, name_tread, is_uv_tiled, roll_axis, keep_alpha)
            if bd_key in tex_cache:
                tex_paths["blur_diff"] = tex_cache[bd_key]
            elif has_ac_txblur:
                b_info = ams_tex.dds_info(blur_b)
                if (
                    b_info is not None
                    and ams_tex.is_ams2_dds(blur_b, require_mips=True)
                    and (not max_tex_dim or max(b_info["width"], b_info["height"]) <= max_tex_dim)
                    and (keep_alpha or b_info["fourcc"] == "DXT1")
                ):
                    bp = f"{tex_prefix}_blur_diff.dds"
                    dds_files[bp] = blur_b
                    tex_cache[bd_key] = bp
                    tex_paths["blur_diff"] = bp
                else:
                    b_rgba = ams_tex.decode_image_bytes(blur_b)
                    if b_rgba is not None:
                        if not keep_alpha:
                            b_rgba = b_rgba.copy()
                            b_rgba[..., 3] = 255
                        bp = f"{tex_prefix}_blur_diff.dds"
                        dds_files[bp] = ams_tex.dds_encode(
                            b_rgba, has_alpha=keep_alpha, compressed=compressed_dds,
                            max_dim=min(max_tex_dim, 1024) if max_tex_dim else 1024,
                        )
                        tex_cache[bd_key] = bp
                        tex_paths["blur_diff"] = bp
                    else:
                        tex_paths["blur_diff"] = tex_paths["diff"]
            else:
                d_rgba = ams_tex.decode_image_bytes(conv["diff"])
                if d_rgba is not None and min(d_rgba.shape[:2]) >= 64:
                    is_rect = (d_rgba.shape[0] != d_rgba.shape[1])
                    d_rgba = _prop_resize_512(d_rgba)
                    if (ams_sh == "tyres" and (name_tread or is_rect or is_uv_tiled)) or name_tread or is_rect:
                        blurred = ams_tex.linear_wrap_blur_rgba(d_rgba, axis=roll_axis, radius_frac=0.05, steps=15)
                    else:
                        blurred = ams_tex.radial_blur_rgba(d_rgba, steps=20, angle_deg=42.0)
                    bp = f"{tex_prefix}_blur_diff.dds"
                    dds_files[bp] = ams_tex.dds_encode(blurred, has_alpha=keep_alpha, compressed=compressed_dds)
                    tex_cache[bd_key] = bp
                    tex_paths["blur_diff"] = bp
                else:
                    tex_paths["blur_diff"] = tex_paths["diff"]

            s_rgba = ams_tex.decode_image_bytes(conv["spec"])
            if s_rgba is None or min(s_rgba.shape[:2]) < 64 or float(s_rgba.std()) < 2.0:
                tex_paths["blur_spec"] = tex_paths["spec"]
            else:
                is_rect_s = (s_rgba.shape[0] != s_rgba.shape[1])
                use_lin_s = (ams_sh == "tyres" and (name_tread or is_rect_s or is_uv_tiled)) or name_tread or is_rect_s
                bs_key = ("blur_spec", tex_paths["spec"], use_lin_s, roll_axis)
                if bs_key in tex_cache:
                    tex_paths["blur_spec"] = tex_cache[bs_key]
                else:
                    s_rgba = _prop_resize_512(s_rgba)
                    if use_lin_s:
                        blurred_s = ams_tex.linear_wrap_blur_rgba(s_rgba, axis=roll_axis, radius_frac=0.05, steps=15)
                    else:
                        blurred_s = ams_tex.radial_blur_rgba(s_rgba, steps=20, angle_deg=42.0)
                    bsp = f"{tex_prefix}_blur_spec.dds"
                    dds_files[bsp] = ams_tex.dds_encode(blurred_s, has_alpha=True, compressed=compressed_dds)
                    tex_cache[bs_key] = bsp
                    tex_paths["blur_spec"] = bsp

        # Double-sided rendering (`EBFCT_NONE`) for thin AC trims, exterior plastics, brake discs, glass, grilles,
        # nets, banners, fabrics, and interior panels so single-sided meshes never pop or turn hollow from reverse angles.
        csp_dbl = csp_ov.get("double_sided") if csp_ov else None
        double_sided = (
            bool(csp_dbl)
            if csp_dbl is not None
            else (
                emit_sh in (
                    "glass", "glass_windscreen", "dashboard_glass", "gauges_glass", "light_lens_glassy",
                    "vehicles_basic_alphatest", "vehicles_basic_translucent", "vehicles_basic_lights_alphatest",
                    "grille_radiator", "grille_mesh_translucent",
                    "bodywork_carbon_cpit", "dash_carbon", "bodywork_plastic",
                    "wheels", "wheels_rim", "tyres", "wheels_disc",
                )
                or int(eff_blend) in (1, 2)
                or bool(eff_at)
                or any(k in ml for k in (
                    "int_", "interior", "rubber", "seal", "trim", "plastic", "grille", "grill",
                    "mesh", "net", "belt", "harness", "cint", "fabric", "cloth", "alcantara",
                    "suede", "carpet", "seat", "banner", "glass", "window", "door", "carbon", "cage", "duct",
                ))
            )
        )
        cull_mode = "EBFCT_NONE" if double_sided else "EBFCT_ANTICLOCKWISE"
        force_op = (
            emit_sh in ("bodywork2", "bodywork_chrome", "bodywork_carbon", "bodywork_plastic", "bodywork_carbon_cpit", "dash_carbon", "wheels_rim", "tyres")
            or (is_strictly_opaque and emit_sh not in ("glass", "glass_windscreen", "dashboard_glass", "gauges_glass", "light_lens_glassy", "leds_emissive", "lightglow_billboard"))
        )
        alpha_ref_val = eff_props.get("ksAlphaRef", (0.5,))[0] if (eff_at and not force_op) else None
        xml = ams_mats.build_mtx_xml(
            stem.upper(), emit_sh, tex_paths, params=conv["params"], cull=cull_mode,
            force_opaque=force_op, alpha_ref=alpha_ref_val,
        )
        xml = ams_mats.ensure_wrap_samplers(xml)
        return xml, tex_paths

    shared_light_mats = getattr(plan, "shared_light_mats", None) or set()
    red_light_mats = getattr(plan, "red_light_mats", None) or set()

    for mid in used_mids:
        km = kn5.materials[mid]
        ams_sh = plan.material_shaders.get(mid, "vehicles_basic")

        # Unique clean material filename
        base_stem = _slug(km.name, 26)
        pre = stem_prefix if stem_prefix else f"{car_key}_"
        stem = f"{pre}{base_stem}"
        n = 1
        while stem in used_names:
            n += 1
            stem = f"{pre}{base_stem}_{n}"
        used_names.add(stem)

        mtx_rel = f"vehicles\\{car_key}\\{stem}.mtx"
        mat_paths[mid] = mtx_rel

        if ams_sh == "mirror":
            # Live rearview mirror shader (COMMON_MIRROR.dds + HUD technique, double-sided so never culled)
            mirror_mat_ids.add(mid)
            xml = ams_mats.build_mtx_xml(stem.upper(), "mirror", {}, cull="EBFCT_NONE")
            mtx_files[mtx_rel] = xml.encode("utf-8")
            continue

        if ams_sh in ("hud_solid", "display_lcd", "leds_emissive"):
            # LCD display / Shift LEDs use shared AMS 2 MFD texture + Motec_Emissive / HUD_Translucent_Emissive
            xml = ams_mats.build_mtx_xml(stem.upper(), ams_sh, {}, params={"emissionStrength": 0.4 if ams_sh == "leds_emissive" else 0.25})
            mtx_files[mtx_rel] = xml.encode("utf-8")
            continue

        xml, tex_paths = emit_standard_material(km, mid, ams_sh, stem, record_uv_ao=True)
        mtx_files[mtx_rel] = xml.encode("utf-8")
        if ams_sh == "bodywork2":
            paint_mats.append({
                "mat_id": mid,
                "name": km.name,
                "mtx": mtx_rel,
                "diffuse": tex_paths.get("vinyls") or tex_paths["diff"],
            })
        if km.tex("txDiffuse") and tex_paths.get("diff"):
            mat_conv_specs.append({
                "mid": mid,
                "km": km,
                "stem": stem,
                "ams_sh": ams_sh,
                "base_diff_dds": tex_paths["diff"],
                "t_diff_name": km.tex("txDiffuse"),
                "t_maps_name": km.tex("txMaps"),
                "t_det_name": km.tex("txDetail"),
                "t_det_norm_name": km.tex("txNormalDetail"),
                "keep_alpha": ams_sh in ("glass", "glass_windscreen", "dashboard_glass", "vehicles_basic_alphatest", "vehicles_basic_translucent", "wheels_translucent", "vehicles_basic_lights_alphatest"),
                "is_light": ams_sh in ("vehicles_basic_lights", "vehicles_basic_lights_alphatest"),
            })

        # If a glowing light material (e.g. MAT[30] GREY) is ALSO shared by non-light body geometry
        # (e.g. EXHAUST), emit a clean non-light metallic/basic variant for those non-light meshes!
        if mid in shared_light_mats and ams_sh in ("vehicles_basic_lights", "vehicles_basic_lights_alphatest"):
            nl_stem = f"{stem}_nonlight"
            while nl_stem in used_names:
                nl_stem += "_2"
            used_names.add(nl_stem)
            nl_mtx_rel = f"vehicles\\{car_key}\\{nl_stem}.mtx"
            nl_xml, _ = emit_standard_material(km, mid, "vehicles_basic", nl_stem, record_uv_ao=False)
            mtx_files[nl_mtx_rel] = nl_xml.encode("utf-8")
            mat_paths_nonlight[mid] = nl_mtx_rel

        # If a neutral/white light material (e.g. MAT[30] GREY using WHITE.dds) is used on rear
        # BRAKE / TAIL / RAIN lamps, emit a vivid RED-glowing variant so rear brake lights glow red!
        if mid in red_light_mats and ams_sh in ("vehicles_basic_lights", "vehicles_basic_lights_alphatest"):
            rl_stem = f"{stem}_redlight"
            while rl_stem in used_names:
                rl_stem += "_2"
            used_names.add(rl_stem)
            rl_mtx_rel = f"vehicles\\{car_key}\\{rl_stem}.mtx"
            rl_xml, _ = emit_standard_material(km, mid, ams_sh, rl_stem, record_uv_ao=False, force_glow_rgb=(255, 18, 12))
            mtx_files[rl_mtx_rel] = rl_xml.encode("utf-8")
            mat_paths_redlight[mid] = rl_mtx_rel

    # Add generic lightflares material for synthesized LIGHTGLOWS billboards
    pre = stem_prefix if stem_prefix else "generic_"
    flares_mtx = f"vehicles\\{car_key}\\{pre}lightflares.mtx"
    if flares_mtx not in mtx_files:
        mtx_files[flares_mtx] = ams_mats.build_mtx_xml(f"{pre}lightflares".upper(), "lightglow_billboard", {}).encode("utf-8")

    # Add collision-proof LCD + LCD_LIGHT + live MIRROR materials (never collide with AC materials named `LCD` or `MIRROR`!)
    pre = stem_prefix if stem_prefix else "generic_"
    lcd_mtx = f"vehicles\\{car_key}\\{pre}motec_lcd.mtx"
    lcd_light_mtx = f"vehicles\\{car_key}\\{pre}motec_lcd_light.mtx"
    mirror_mtx = f"vehicles\\{car_key}\\{pre}live_mirror.mtx"
    has_any_disp = bool(plan.by_role.get("DISPLAY_CPIT")) or any(
        classify_display_node(kn5, a.node_idx, ac_data=ac_data)
        for a in plan.by_role.get("STEERINGWHEEL_CPIT", [])
    )
    if has_any_disp:
        mtx_files[lcd_mtx] = ams_mats.build_mtx_xml(
            f"{pre}motec_lcd".upper(), "display_lcd", {},
            params={"emissionStrength": 0.25, "globalSelfIlluminationFactor": 0.45},
        ).encode("utf-8")
        mtx_files[lcd_light_mtx] = ams_mats.build_mtx_xml(
            f"{pre}motec_lcd_light".upper(), "display_lcd", {},
            params={
                "globalSpecularFactor": 0.02,
                "globalSelfIlluminationFactor": 0.0,
                "emissionStrength": 1.5,
                "additiveSelfIllumination": True,
            },
        ).encode("utf-8")
    if getattr(plan, "mirror_nodes", None):
        mtx_files[mirror_mtx] = ams_mats.build_mtx_xml(
            f"{pre}live_mirror".upper(), "mirror", {}, cull="EBFCT_NONE",
        ).encode("utf-8")

    # Convert materials for any extra AC LOD .kn5 files (reusing LODA materials/textures when identical)
    extra_lod_mats = {}
    if extra_lods:
        base_sig_to_mid = {}
        for mid in used_mids:
            km = kn5.materials[mid]
            ams_sh = plan.material_shaders.get(mid, "vehicles_basic")
            sig = (km.name.lower(), (km.tex("txDiffuse") or "").lower(), ams_sh, km.shader.lower())
            base_sig_to_mid.setdefault(sig, mid)

        for lod_tag, lod_kn5, lod_plan in extra_lods:
            l_used = sorted({a.mat_id for a in lod_plan.assignments if a.role != "SKIP" and 0 <= a.mat_id < len(lod_kn5.materials)})
            l_paths = {}
            l_nonlight = {}
            l_redlight = {}
            l_mirror = set()
            l_uv = {}
            l_uv1 = {}
            l_ao = {}
            l_shared = getattr(lod_plan, "shared_light_mats", None) or set()
            l_red = getattr(lod_plan, "red_light_mats", None) or set()
            pre = stem_prefix if stem_prefix else f"{car_key}_"

            for lmid in l_used:
                km = lod_kn5.materials[lmid]
                ams_sh = lod_plan.material_shaders.get(lmid, "vehicles_basic")
                sig = (km.name.lower(), (km.tex("txDiffuse") or "").lower(), ams_sh, km.shader.lower())
                bmid = base_sig_to_mid.get(sig)
                if bmid is not None and bmid in mat_paths:
                    l_paths[lmid] = mat_paths[bmid]
                    if bmid in mat_paths_nonlight:
                        l_nonlight[lmid] = mat_paths_nonlight[bmid]
                    if bmid in mat_paths_redlight:
                        l_redlight[lmid] = mat_paths_redlight[bmid]
                    if bmid in mirror_mat_ids:
                        l_mirror.add(lmid)
                    if bmid in mat_uv_scales:
                        l_uv[lmid] = mat_uv_scales[bmid]
                    if bmid in mat_uv1_scales:
                        l_uv1[lmid] = mat_uv1_scales[bmid]
                    if bmid in mat_ao_maps:
                        l_ao[lmid] = mat_ao_maps[bmid]
                    continue

                base_stem = _slug(km.name, 22)
                stem = f"{pre}{lod_tag}_{base_stem}"
                n = 1
                while stem in used_names:
                    n += 1
                    stem = f"{pre}{lod_tag}_{base_stem}_{n}"
                used_names.add(stem)
                mtx_rel = f"vehicles\\{car_key}\\{stem}.mtx"
                l_paths[lmid] = mtx_rel

                if ams_sh == "mirror":
                    l_mirror.add(lmid)
                    mtx_files[mtx_rel] = ams_mats.build_mtx_xml(stem.upper(), "mirror", {}, cull="EBFCT_NONE").encode("utf-8")
                    continue
                if ams_sh in ("hud_solid", "display_lcd", "leds_emissive"):
                    mtx_files[mtx_rel] = ams_mats.build_mtx_xml(stem.upper(), ams_sh, {}, params={"emissionStrength": 0.4 if ams_sh == "leds_emissive" else 0.25}).encode("utf-8")
                    continue

                xml, tex_paths = emit_standard_material(km, lmid, ams_sh, stem, record_uv_ao=True, src_kn5=lod_kn5, uv_out=l_uv, uv1_out=l_uv1, ao_out=l_ao)
                mtx_files[mtx_rel] = xml.encode("utf-8")
                if km.tex("txDiffuse") and tex_paths.get("diff"):
                    mat_conv_specs.append({
                        "mid": lmid,
                        "km": km,
                        "stem": stem,
                        "ams_sh": ams_sh,
                        "base_diff_dds": tex_paths["diff"],
                        "t_diff_name": km.tex("txDiffuse"),
                        "t_maps_name": km.tex("txMaps"),
                        "t_det_name": km.tex("txDetail"),
                        "t_det_norm_name": km.tex("txNormalDetail"),
                        "keep_alpha": ams_sh in ("glass", "glass_windscreen", "dashboard_glass", "vehicles_basic_alphatest", "vehicles_basic_translucent", "wheels_translucent"),
                        "is_light": ams_sh == "vehicles_basic_lights",
                    })
                if lmid in l_shared and ams_sh == "vehicles_basic_lights":
                    nl_stem = f"{stem}_nonlight"
                    while nl_stem in used_names:
                        nl_stem += "_2"
                    used_names.add(nl_stem)
                    nl_rel = f"vehicles\\{car_key}\\{nl_stem}.mtx"
                    nl_xml, _ = emit_standard_material(km, lmid, "vehicles_basic", nl_stem, record_uv_ao=False, src_kn5=lod_kn5)
                    mtx_files[nl_rel] = nl_xml.encode("utf-8")
                    l_nonlight[lmid] = nl_rel
                if lmid in l_red and ams_sh == "vehicles_basic_lights":
                    rl_stem = f"{stem}_redlight"
                    while rl_stem in used_names:
                        rl_stem += "_2"
                    used_names.add(rl_stem)
                    rl_rel = f"vehicles\\{car_key}\\{rl_stem}.mtx"
                    rl_xml, _ = emit_standard_material(km, lmid, "vehicles_basic_lights", rl_stem, record_uv_ao=False, force_glow_rgb=(255, 18, 12), src_kn5=lod_kn5)
                    mtx_files[rl_rel] = rl_xml.encode("utf-8")
                    l_redlight[lmid] = rl_rel

            extra_lod_mats[lod_tag] = {
                "mat_paths": l_paths,
                "mat_paths_nonlight": l_nonlight,
                "mat_paths_redlight": l_redlight,
                "mirror_mat_ids": l_mirror,
                "mat_uv_scales": l_uv,
                "mat_uv1_scales": l_uv1,
                "mat_ao_maps": l_ao,
            }

    # Convert AC skins/liveries into per-livery DDS files for AMS 2 `.rcf` selection
    liveries = []
    if all_skins:
        ordered_skins = list(all_skins)
        # In "import all" mode, put the user's selected primary skin_dir first as LIVERY="51".
        # When explicit slots were configured (`preserve_skin_order=True`), keep exact slot order.
        if skin_dir and not preserve_skin_order:
            try:
                sel_res = Path(skin_dir).resolve()
                ordered_skins.sort(key=lambda s: 0 if (s.get("path") and Path(s["path"]).resolve() == sel_res) else 1)
            except Exception:
                pass

        def _scan_skin_files(skin_path) -> tuple[dict, dict]:
            byname, bystem = {}, {}
            raw_sp = str(skin_path or "").strip()
            if not raw_sp:
                return byname, bystem
            sp = Path(raw_sp)
            if sp.is_dir():
                for f in sp.iterdir():
                    if f.is_file() and f.suffix.lower() in (".dds", ".png", ".jpg", ".jpeg", ".tga"):
                        fl = f.name.lower()
                        if fl in ("preview.jpg", "preview.png", "livery.png"):
                            continue
                        byname[fl] = f
                        bystem.setdefault(f.stem.lower(), f)
            return byname, bystem

        slot_scans = [_scan_skin_files(sk.get("path")) for sk in ordered_skins]

        # Pre-scan which base textures are overridden by ANY slot (or the base `skin_dir`) so slots that
        # omit a texture cleanly revert to the embedded KN5 texture rather than inheriting Slot #1's texture.
        overridden_base_dds = set()
        for spec in mat_conv_specs:
            bd_l = spec["base_diff_dds"].lower()
            td_l = spec["t_diff_name"].lower()
            td_st = Path(spec["t_diff_name"]).stem.lower()
            if td_l in skin_files or td_st in skin_files_by_stem:
                overridden_base_dds.add(bd_l)
                continue
            for s_by_name, s_by_stem in slot_scans:
                if td_l in s_by_name or td_st in s_by_stem:
                    overridden_base_dds.add(bd_l)
                    break

        skin_dds_cache = {}  # (mid, sha1_diff, sha1_maps, ams_sh, keep_alpha, is_light) -> dds_rel
        used_disp_names: dict[str, int] = {}
        for idx, (sk, (s_by_name, s_by_stem)) in enumerate(zip(ordered_skins, slot_scans)):
            liv_id = 51 + idx
            replaces = []
            seen_base_dds = set()
            for spec in mat_conv_specs:
                bd = spec["base_diff_dds"]
                bd_l = bd.lower()
                if bd_l in seen_base_dds:
                    continue
                td = spec["t_diff_name"]
                sf = s_by_name.get(td.lower()) or s_by_stem.get(Path(td).stem.lower())
                tm = spec["t_maps_name"]
                tdet = spec["t_det_name"]
                tdn = spec["t_det_norm_name"]
                if sf is not None:
                    seen_base_dds.add(bd_l)
                    s_diff_b = sf.read_bytes()
                    sf_m = (s_by_name.get(tm.lower()) or s_by_stem.get(Path(tm).stem.lower())) if tm else None
                    s_maps_b = sf_m.read_bytes() if sf_m is not None else raw_tex_embedded(tm)
                    sf_d = (s_by_name.get(tdet.lower()) or s_by_stem.get(Path(tdet).stem.lower())) if tdet else None
                    s_det_b = sf_d.read_bytes() if sf_d is not None else raw_tex_embedded(tdet)
                    sf_dn = (s_by_name.get(tdn.lower()) or s_by_stem.get(Path(tdn).stem.lower())) if tdn else None
                    s_dn_b = sf_dn.read_bytes() if sf_dn is not None else raw_tex_embedded(tdn)
                elif bd_l in overridden_base_dds:
                    seen_base_dds.add(bd_l)
                    s_diff_b = raw_tex_embedded(td)
                    if s_diff_b is None:
                        continue
                    s_maps_b = raw_tex_embedded(tm)
                    s_det_b = raw_tex_embedded(tdet)
                    s_dn_b = raw_tex_embedded(tdn)
                else:
                    continue

                h_diff = hashlib.sha1(s_diff_b).hexdigest()
                h_maps = hashlib.sha1(s_maps_b).hexdigest() if s_maps_b else ""
                ckey = (spec["mid"], h_diff, h_maps, spec["ams_sh"], spec["keep_alpha"], spec["is_light"])
                if ckey in skin_dds_cache:
                    skin_dds_rel = skin_dds_cache[ckey]
                else:
                    km = spec["km"]
                    conv = ams_tex.ac_maps_to_ams2(
                        diff_bytes=s_diff_b,
                        maps_bytes=s_maps_b,
                        detail_bytes=s_det_b,
                        detail_norm_bytes=s_dn_b,
                        props=km.props,
                        ams_shader=spec["ams_sh"],
                        keep_alpha=spec["keep_alpha"],
                        is_light=spec["is_light"],
                        bake_detail=bake_detail,
                        compressed=compressed_dds,
                        max_dim=max_tex_dim,
                        mat_name=km.name,
                        detail_name=spec["t_det_name"] or "",
                        diff_name=td or "",
                        ac_shader=km.shader,
                    )
                    skin_dds_rel = f"vehicles\\textures\\{car_key}\\skins\\livery_{liv_id}_{spec['stem']}.dds"
                    dds_files[skin_dds_rel] = conv["diff"]
                    skin_dds_cache[ckey] = skin_dds_rel
                replaces.append((bd, skin_dds_rel))

            base_nm = str(sk.get("display_name") or sk.get("name") or f"Livery #{idx + 1:02d}").strip()
            nm_k = base_nm.lower()
            used_disp_names[nm_k] = used_disp_names.get(nm_k, 0) + 1
            disp_nm = base_nm if used_disp_names[nm_k] == 1 else f"{base_nm} ({used_disp_names[nm_k]})"
            liveries.append({
                "id": liv_id,
                "name": disp_nm,
                "folder_name": sk.get("name", ""),
                "preview": sk.get("preview"),
                "replaces": replaces,
            })
        if liveries:
            log(f"liveries convertidas: {len(liveries)} skins de AC listas para el menú de AMS 2")

    log(f"materials converted: {len(mtx_files)} .mtx, {len(dds_files)} .dds ({sum(len(v) for v in dds_files.values())/1e6:.1f} MB)")
    return {
        "mtx_files": mtx_files,
        "dds_files": dds_files,
        "mat_paths": mat_paths,
        "mat_paths_nonlight": mat_paths_nonlight,
        "mat_paths_redlight": mat_paths_redlight,
        "mirror_mat_ids": mirror_mat_ids,
        "mat_uv_scales": mat_uv_scales,
        "mat_uv1_scales": mat_uv1_scales,
        "mat_ao_maps": mat_ao_maps,
        "has_carbon_layer": has_carbon_layer,
        "paint_mats": paint_mats,
        "extra_lod_mats": extra_lod_mats,
        "liveries": liveries,
        "flares_mtx": flares_mtx,
        "lcd_mtx": lcd_mtx,
        "lcd_light_mtx": lcd_light_mtx,
        "mirror_mtx": mirror_mtx,
    }
