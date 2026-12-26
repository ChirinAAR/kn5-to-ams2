"""Direct zero-Blender KN5 -> AMS 2 `.meb` geometry builder.

Handles:
  - Coordinate transform AC (+X left, +Y up, +Z front) -> AMS 2 (+X left, +Y up, -Z front)
  - Reflection winding flip (a, b, c) -> (a, c, b) and UV normalization v_meb = v_kn5 + 1.0
  - Local-frame baking for wheel hubs, steering pivot, and analog gauge needle pivots
  - Automatic <= 60,000-vertex partitioning so 500k-1M tri KN5 cars never violate uint16 indices
  - Donor-template stream synthesis OR canonical standalone Madness Engine stream layouts
  - TEXCOORD4 (light_id, intensity) injection on LIGHTS + synthesized LIGHTGLOWS_F/R billboards
  - Pure-NumPy LOD decimation (LODB/C/D), `_dmg.meb` morphs, and ambient shadow `*_ambsh.dds`
"""
import math
import re
import struct

import numpy as np

from .. import textures as ams_tex
from ..mesh import blend_bridge as BB, meb_read as R, meb_write as W, meshweld
from .kn5_classify import ClassificationPlan, MeshAssignment
from .kn5_decimate import decimate_arrays
from .kn5_read import Kn5File

# Default AMS 2 light IDs (verified directly from Porsche_992_cup, Porsche_992_GT3R, and BMW_M4_GT3 .meb streams:
# 1/2 = Headlights, 3/4 = Brake lights, 5/6 = Tail/Running lights, 9/10 = Reverse, 17/18 = DRL, 20 = Rain)
DEFAULT_LIGHT_IDS = {
    "HEADLIGHT_L": (1.0, -3.0),
    "HEADLIGHT_R": (2.0, -3.0),
    "BRAKE_L": (3.0, -3.0),
    "BRAKE_R": (4.0, -3.0),
    "BRAKE_C": (3.0, -3.0),
    "BRAKE_TAIL_L": (3.0, -3.0),
    "BRAKE_TAIL_R": (4.0, -3.0),
    "TAIL_L": (5.0, -1.5),
    "TAIL_R": (6.0, -1.5),
    "REVERSE_L": (9.0, -2.0),
    "REVERSE_R": (10.0, -2.0),
    "INDICATOR_L": (13.0, -3.0),
    "INDICATOR_R": (14.0, -3.0),
    "DRL_L": (17.0, -3.0),
    "DRL_R": (18.0, -3.0),
    "RAIN": (20.0, -3.0),
}

MAX_VERTS_PER_MEB = 36000
MAX_TRIS_PER_MEB = 45000

# Vanilla AMS 2 brake-disc glow light IDs in TEXCOORD1 (verified on Porsche_992_GT3R & Porsche_991_GT3_2)
DISC_LIGHT_IDS = {
    "FL": (13.0, -0.6),
    "FR": (14.0, -0.6),
    "RL": (15.0, -0.6),
    "RR": (16.0, -0.6),
}


# ------------------------------------------------------------------ Math / Coordinate transforms
def ac_to_ams2_transform(
    value,
    *,
    graphics_offset=(0.0, 0.0, 0.0),
    y_offset: float = 0.0,
    is_vector: bool = False,
    is_matrix: bool = False,
):
    """Centralized Assetto Corsa -> AMS 2 transform (GRAPHICS_OFFSET + axis conversion Z -> -Z).

    - Points / `(N, 3)` arrays: `(x + gx, y + gy + y_offset, -(z + gz))`
    - Vectors / normals (`is_vector=True`): `(vx, vy, -vz)` (no translation)
    - 4x4 row-major AC matrix (`is_matrix=True`): `(offset_ams2, quat_xyzw)`
    """
    S = np.diag([1.0, 1.0, -1.0])
    gx, gy, gz = (float(graphics_offset[0]), float(graphics_offset[1]), float(graphics_offset[2]))

    if is_matrix:
        m_ac_row = np.asarray(value, dtype=np.float64)
        t = m_ac_row[3, :3]
        offset = ac_to_ams2_transform(t, graphics_offset=graphics_offset, y_offset=y_offset)
        R_ac = m_ac_row[:3, :3].T.copy()
        u, _, vt = np.linalg.svd(R_ac)
        R_ac = u @ vt
        if np.linalg.det(R_ac) < 0:
            u[:, -1] *= -1
            R_ac = u @ vt
        R_ams = S @ R_ac @ S
        return offset, _mat3_to_quat_xyzw(R_ams)

    if isinstance(value, np.ndarray):
        arr = value.astype(np.float64).copy()
        if is_vector:
            arr[..., 2] *= -1.0
        else:
            arr[..., 0] += gx
            arr[..., 1] += gy + float(y_offset)
            arr[..., 2] = -(arr[..., 2] + gz)
        return arr

    x, y, z = float(value[0]), float(value[1]), float(value[2])
    if is_vector:
        return (x, y, -z)
    return (x + gx, y + gy + float(y_offset), -(z + gz))


def ac_matrix_to_ams2_pose(m_ac_row: np.ndarray, *, graphics_offset=(0.0, 0.0, 0.0), y_offset: float = 0.0):
    """Convert a 4x4 row-major AC world transform -> (offset_ams2 (3,), quat_xyzw (4,)) for `.vhf` <MATRIX>."""
    return ac_to_ams2_transform(m_ac_row, graphics_offset=graphics_offset, y_offset=y_offset, is_matrix=True)


def _mat3_to_quat_xyzw(m: np.ndarray):
    """Convert 3x3 column-vector rotation matrix -> unit quaternion (x, y, z, w)."""
    tr = m[0, 0] + m[1, 1] + m[2, 2]
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2.0
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2.0
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2.0
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    return (x / n, y / n, z / n, w / n)


def _quat_to_mat3(q):
    x, y, z, w = q
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ], dtype=np.float64)


def _compute_vertex_ao(role: str, p_ams: np.ndarray, p_loc: np.ndarray, n_ams: np.ndarray, pivot_off_x: float, light_kind: str) -> np.ndarray:
    """Compute per-vertex geometric ambient occlusion (0..1 float32) calibrated to official AMS 2 COLOR0 bounds."""
    n = len(p_ams)
    if n == 0:
        return np.ones(0, dtype=np.float32)
    if role == "DISPLAY_CPIT" or role.startswith("WINDOWS_") or (role == "LIGHTS" and light_kind):
        return np.ones(n, dtype=np.float32)

    ny = np.clip(n_ams[:, 1].astype(np.float32), -1.0, 1.0)
    ao = 0.80 + 0.17 * ny

    if role.startswith(("WHEEL_", "TYRE_", "DISC_", "CALIPER_")):
        sign_out = 1.0 if pivot_off_x >= 0.0 else -1.0
        axial_out = np.clip(p_loc[:, 0].astype(np.float32) * sign_out / 0.14, -1.0, 1.0)
        inward_n = np.clip(-n_ams[:, 0].astype(np.float32) * sign_out, 0.0, 1.0)
        ao = ao * (0.78 + 0.18 * axial_out) * (1.0 - 0.18 * inward_n)
        return np.clip(ao, 0.42, 0.96).astype(np.float32)

    if role in ("INTERIOR_CPIT", "INTERIOR_LODA", "STEERINGWHEEL_CPIT", "STEERINGWHEEL_LODA"):
        py = p_ams[:, 1].astype(np.float32)
        cabin_h = np.clip((py - 0.25) / 0.55, 0.0, 1.0)
        ao = (0.72 + 0.18 * ny) * (0.78 + 0.20 * cabin_h)
        return np.clip(ao, 0.45, 0.95).astype(np.float32)

    py = p_ams[:, 1].astype(np.float32)
    ground_prox = np.clip((py - 0.05) / 0.35, 0.0, 1.0)
    inward_side = np.where(
        np.abs(p_ams[:, 0]) > 0.35,
        np.clip(-(n_ams[:, 0] * np.sign(p_ams[:, 0])).astype(np.float32), 0.0, 1.0),
        0.0,
    )
    ao = ao * (0.78 + 0.22 * ground_prox) * (1.0 - 0.14 * inward_side)
    floor = 0.52 if role == "LIGHTS" else 0.48
    return np.clip(ao, floor, 0.98).astype(np.float32)


def resolve_steer_pivot_ams2(
    kn5: Kn5File,
    items: list,
    steer_pivot_ac,
    *,
    graphics_offset=(0.0, 0.0, 0.0),
) -> tuple[tuple[float, float, float], tuple[float, float, float, float]]:
    """Return `(offset_ams2, quat_xyzw)` for steering wheel so its `.meb` is centered at `(0, 0, 0)` local space
    while preserving the steering column tilt angle in the `.vhf` parent `<MATRIX>`."""
    if steer_pivot_ac is not None:
        soff, squat = ac_matrix_to_ams2_pose(steer_pivot_ac, graphics_offset=graphics_offset)
    else:
        soff, squat = (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)

    pts = []
    for a in (items or []):
        nd = kn5.nodes[a.node_idx]
        if nd.num_tris > 0 and nd.pos is not None:
            pts.append(ac_to_ams2_transform(kn5.world_positions(nd), graphics_offset=graphics_offset))
    if not pts:
        return (soff if steer_pivot_ac is not None else (0.34, 0.72, -0.30)), squat

    all_p = np.concatenate(pts, axis=0)
    cent = all_p.mean(axis=0)
    # Guard: if STEER_HR dummy was missing or left at origin (0,0,0), center pivot on wheel mesh centroid
    if steer_pivot_ac is None or (math.sqrt(soff[0] ** 2 + soff[1] ** 2 + soff[2] ** 2) < 0.08 and float(np.linalg.norm(cent)) > 0.25):
        soff = (float(cent[0]), float(cent[1]), float(cent[2]))
    return soff, squat


def resolve_needle_pivot_ams2(
    kn5: Kn5File, items: list, pivot_mat_ac, sibling_pivots: dict | None = None, *, graphics_offset=(0.0, 0.0, 0.0),
):
    """Return `(offset_ams2, quat_xyzw)` for an analog needle role, repairing missing origins or flat matrices."""
    if pivot_mat_ac is not None:
        noff, nquat = ac_to_ams2_transform(pivot_mat_ac, graphics_offset=graphics_offset, is_matrix=True)
    else:
        noff, nquat = (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)

    pts = []
    for a in items:
        nd = kn5.nodes[a.node_idx]
        if nd.num_tris > 0 and nd.pos is not None:
            wp = ac_to_ams2_transform(kn5.world_positions(nd), graphics_offset=graphics_offset)
            pts.append(wp)
    if not pts:
        return noff, nquat
    all_p = np.concatenate(pts, axis=0)

    # 1. Missing origin guard: needle vertices sit at dashboard while pivot translation was left near (0,0,0)
    cent = all_p.mean(axis=0)
    if math.sqrt(noff[0] ** 2 + noff[1] ** 2 + noff[2] ** 2) < 0.08 and float(np.linalg.norm(cent)) > 0.25:
        c0 = all_p - cent
        try:
            _, _, vt = np.linalg.svd(c0, full_matrices=False)
            proj = c0 @ vt[0]
            p_lo, p_hi = float(proj.min()), float(proj.max())
            span = max(p_hi - p_lo, 1e-6)
            # Pick wider/heavier hub end (~15% into needle from blunt end)
            low_pts = c0[proj <= p_lo + 0.25 * span]
            high_pts = c0[proj >= p_hi - 0.25 * span]
            spread_lo = float(np.var(low_pts, axis=0).sum()) if len(low_pts) >= 2 else 0.0
            spread_hi = float(np.var(high_pts, axis=0).sum()) if len(high_pts) >= 2 else 0.0
            t_piv = p_lo + 0.16 * span if spread_lo >= spread_hi else p_hi - 0.16 * span
            piv = cent + t_piv * vt[0]
        except Exception:
            piv = cent
        noff = (float(piv[0]), float(piv[1]), float(piv[2]))

    # 2. Identity rotation guard on physically tilted AC needles (e.g. alfa_romeo_giulietta_QV ARROW_SPEED)
    is_ident = pivot_mat_ac is None or np.allclose(pivot_mat_ac[:3, :3], np.eye(3), atol=1e-3)
    if is_ident and len(all_p) >= 6:
        try:
            _, _, vt = np.linalg.svd(all_p - all_p.mean(axis=0), full_matrices=False)
            n_plane = vt[-1].copy()
            if n_plane[2] < 0.0:
                n_plane = -n_plane
            n_plane /= max(float(np.linalg.norm(n_plane)), 1e-9)
            adopted = False
            if sibling_pivots:
                for sm in sibling_pivots.values():
                    if sm is None or np.allclose(sm[:3, :3], np.eye(3), atol=1e-3):
                        continue
                    _, sq = ac_matrix_to_ams2_pose(sm)
                    sz = _quat_to_mat3(sq)[:, 2]
                    if sz[2] > 0.4 and abs(float(sz[2])) < 0.985 and float(np.dot(n_plane, sz)) > 0.90:
                        nquat = sq
                        adopted = True
                        break
            if not adopted and 0.15 < abs(float(n_plane[1])) < 0.78 and float(n_plane[2]) > 0.55:
                ang_x = math.atan2(-float(n_plane[1]), float(n_plane[2]))
                nquat = (math.sin(ang_x * 0.5), 0.0, 0.0, math.cos(ang_x * 0.5))
        except Exception:
            pass

    return noff, nquat


def _map_lcd_uvs(p_loc: np.ndarray, n_loc: np.ndarray, uv: np.ndarray, rect: tuple, *, planar_only: bool = False) -> np.ndarray:
    """Map an LCD screen mesh cleanly onto `rect=(u0, v0, u1, v1)` facing the driver upright & un-mirrored."""
    du0, dv0, du1, dv1 = rect
    # Build orthonormal screen plane basis in AMS 2 local space (+Z toward driver, +X driver-left, +Y up):
    # Right from driver POV = (-1, 0, 0) -> +U; Down = (0, -1, 0) -> +V
    en = n_loc.mean(axis=0).astype(np.float64)
    nl = float(np.linalg.norm(en))
    if nl < 1e-6:
        en = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    else:
        en /= nl
        if en[2] < 0.0:
            en = -en
    up_hint = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    if abs(float(np.dot(en, up_hint))) > 0.98:
        up_hint = np.array([0.0, 0.0, -1.0], dtype=np.float64)
    eu = np.cross(en, up_hint)
    eu /= max(float(np.linalg.norm(eu)), 1e-9)
    if eu[0] > 0.0:  # Ensure +u goes toward driver's RIGHT (-X in AMS 2)
        eu = -eu
    ev = np.cross(en, eu)
    ev /= max(float(np.linalg.norm(ev)), 1e-9)
    if ev[1] > 0.0:  # Ensure +v goes DOWN (-Y in AMS 2)
        ev = -ev

    rel = p_loc - p_loc.mean(axis=0)
    px = rel @ eu
    py = rel @ ev
    px_lo, px_hi = float(px.min()), float(px.max())
    py_lo, py_hi = float(py.min()), float(py.max())
    # Guard against broken/in-plane AC mesh normals collapsing either screen axis: recover true plane normal via SVD
    if (px_hi - px_lo < 1e-4 or py_hi - py_lo < 1e-4) and len(p_loc) >= 3:
        try:
            _, _, vt = np.linalg.svd(rel, full_matrices=False)
            en_svd = vt[-1].copy()
            if en_svd[2] < 0.0:
                en_svd = -en_svd
            en_svd /= max(float(np.linalg.norm(en_svd)), 1e-9)
            uh2 = np.array([0.0, 1.0, 0.0], dtype=np.float64)
            if abs(float(np.dot(en_svd, uh2))) > 0.98:
                uh2 = np.array([0.0, 0.0, -1.0], dtype=np.float64)
            eu2 = np.cross(en_svd, uh2)
            eu2 /= max(float(np.linalg.norm(eu2)), 1e-9)
            if eu2[0] > 0.0:
                eu2 = -eu2
            ev2 = np.cross(en_svd, eu2)
            ev2 /= max(float(np.linalg.norm(ev2)), 1e-9)
            if ev2[1] > 0.0:
                ev2 = -ev2
            px2, py2 = rel @ eu2, rel @ ev2
            if float(px2.max() - px2.min()) > 1e-4 and float(py2.max() - py2.min()) > 1e-4:
                px, py = px2, py2
                px_lo, px_hi = float(px.min()), float(px.max())
                py_lo, py_hi = float(py.min()), float(py.max())
        except Exception:
            pass
    nu_p = (px - px_lo) / max(px_hi - px_lo, 1e-5)
    nv_p = (py - py_lo) / max(py_hi - py_lo, 1e-5)

    u_lo, u_hi = float(uv[:, 0].min()), float(uv[:, 0].max())
    v_lo, v_hi = float(uv[:, 1].min()), float(uv[:, 1].max())
    u_span = u_hi - u_lo
    v_span = v_hi - v_lo

    use_existing = False
    if not planar_only and 1e-3 <= u_span <= 1.25 and 1e-3 <= v_span <= 1.25 and len(p_loc) <= 24:
        nu_raw = (uv[:, 0] - u_lo) / u_span
        nv_raw = (uv[:, 1] - v_lo) / v_span
        du = nu_raw - nu_raw.mean()
        dv = nv_raw - nv_raw.mean()
        dpx = nu_p - nu_p.mean()
        dpy = nv_p - nv_p.mean()
        cuu = float(np.sum(du * dpx))
        cvv = float(np.sum(dv * dpy))
        cuv = float(np.sum(du * dpy))
        cvu = float(np.sum(dv * dpx))
        if cuu > 0.05 and cvv > 0.05 and cuu > abs(cuv) and cvv > abs(cvu):
            use_existing = True

    nu = ((uv[:, 0] - u_lo) / u_span) if use_existing else nu_p
    nv = ((uv[:, 1] - v_lo) / v_span) if use_existing else nv_p
    out = uv.copy()
    out[:, 0] = du0 + np.clip(nu, 0.0, 1.0) * (du1 - du0)
    out[:, 1] = dv0 + np.clip(nv, 0.0, 1.0) * (dv1 - dv0)
    return out


def _map_led_uvs(p_loc: np.ndarray, uv: np.ndarray, rect: tuple) -> np.ndarray:
    """Map an RPM or warning LED mesh into the inset core of `rect=(u0, v0, u1, v1)`."""
    lu0, lv0, lu1, lv1 = rect
    du_p = lu1 - lu0
    dv_p = lv1 - lv0
    ilu0 = lu0 + 0.04 * du_p
    ilu1 = lu1 - 0.04 * du_p
    ilv0 = lv0 + 0.04 * dv_p
    ilv1 = lv1 - 0.04 * dv_p

    u_lo, u_hi = float(uv[:, 0].min()), float(uv[:, 0].max())
    v_lo, v_hi = float(uv[:, 1].min()), float(uv[:, 1].max())
    if (u_hi - u_lo) < 1e-3 or (v_hi - v_lo) < 1e-3:
        px = -p_loc[:, 0]
        py = -p_loc[:, 1]
        px_lo, px_hi = float(px.min()), float(px.max())
        py_lo, py_hi = float(py.min()), float(py.max())
        nu = (px - px_lo) / (px_hi - px_lo) if (px_hi - px_lo) > 1e-5 else np.full(len(px), 0.5)
        nv = (py - py_lo) / (py_hi - py_lo) if (py_hi - py_lo) > 1e-5 else np.full(len(py), 0.5)
    else:
        nu = (uv[:, 0] - u_lo) / (u_hi - u_lo)
        nv = (uv[:, 1] - v_lo) / (v_hi - v_lo)
    out = uv.copy()
    out[:, 0] = ilu0 + np.clip(nu, 0.0, 1.0) * (ilu1 - ilu0)
    out[:, 1] = ilv0 + np.clip(nv, 0.0, 1.0) * (ilv1 - ilv0)
    return out


def _fit_circular_led_disc(
    kn5: Kn5File,
    node,
    p_ams: np.ndarray,
    n_ams: np.ndarray,
    uv_dx: np.ndarray,
    tex_rgba_cache: dict,
):
    """Replace an alpha-cutout flat LED sprite quad (`num_tris <= 4`) with a fitted 12-gon circular 3D disc."""
    if node.num_tris > 4 or len(p_ams) < 3 or not (0 <= node.mat_id < len(kn5.materials)):
        return None
    mat = kn5.materials[node.mat_id]
    if mat.blend_mode != 1 and mat.alpha_tested != 1:
        return None
    tname = mat.tex("txDiffuse") or mat.tex("txEmissive")
    if not tname:
        return None
    tk = tname.lower()
    if tk not in tex_rgba_cache:
        kt = kn5.textures_by_name.get(tname) or next(
            (v for nm, v in kn5.textures_by_name.items() if nm.lower() == tk), None
        )
        tex_rgba_cache[tk] = ams_tex.decode_image_bytes(kt.data) if (kt and kt.data) else None
    arr = tex_rgba_cache[tk]
    if arr is None or arr.ndim != 3 or arr.shape[2] < 4:
        return None

    ush = math.floor(float(uv_dx[:, 0].min()) + 1e-4)
    vsh = math.floor(float(uv_dx[:, 1].min()) + 1e-4)
    uw = np.clip(uv_dx[:, 0] - ush, 0.0, 1.0)
    vw = np.clip(uv_dx[:, 1] - vsh, 0.0, 1.0)
    if float(uw.max() - uw.min()) < 1e-3 or float(vw.max() - vw.min()) < 1e-3:
        return None

    h_im, w_im = arr.shape[:2]
    x0 = max(0, int(round(float(uw.min()) * w_im)))
    x1 = min(w_im, int(round(float(uw.max()) * w_im)))
    y0 = max(0, int(round(float(vw.min()) * h_im)))
    y1 = min(h_im, int(round(float(vw.max()) * h_im)))
    if (x1 - x0) < 4 or (y1 - y0) < 4:
        return None

    patch_a = arr[y0:y1, x0:x1, 3]
    corners_a = (int(patch_a[0, 0]), int(patch_a[0, -1]), int(patch_a[-1, 0]), int(patch_a[-1, -1]))
    use_alpha = max(corners_a) < 40 and int(patch_a.max()) > 120
    if use_alpha:
        mask = patch_a >= 64
    elif mat.blend_mode == 1 and int(patch_a.min()) >= 240:
        patch_l = arr[y0:y1, x0:x1, :3].max(axis=-1)
        corners_l = (int(patch_l[0, 0]), int(patch_l[0, -1]), int(patch_l[-1, 0]), int(patch_l[-1, -1]))
        if max(corners_l) >= 32 or int(patch_l.max()) <= 120:
            return None
        mask = patch_l >= 64
    else:
        return None

    fill = float(mask.mean())
    if fill < 0.04 or fill > 0.78:
        return None
    ys, xs = np.where(mask)
    if len(xs) < 4:
        return None

    cu = (x0 + 0.5 * (int(xs.min()) + int(xs.max()))) / float(w_im)
    cv = (y0 + 0.5 * (int(ys.min()) + int(ys.max()))) / float(h_im)
    ru = 0.5 * (int(xs.max()) - int(xs.min()) + 1) / float(w_im)
    rv = 0.5 * (int(ys.max()) - int(ys.min()) + 1) / float(h_im)

    a_mat = np.column_stack([uw, vw, np.ones(len(uw), dtype=np.float64)])
    m_fit, _, rank, _ = np.linalg.lstsq(a_mat, p_ams, rcond=None)
    if rank < 3 or float(np.max(np.linalg.norm(a_mat @ m_fit - p_ams, axis=1))) >= 2e-3:
        return None

    n_segs = 12
    thetas = np.linspace(0.0, 2.0 * math.pi, n_segs, endpoint=False)
    cos_t = np.cos(thetas)
    sin_t = np.sin(thetas)
    u_pts = np.concatenate([[cu], cu + ru * cos_t])
    v_pts = np.concatenate([[cv], cv + rv * sin_t])
    p_disc = np.column_stack([u_pts, v_pts, np.ones(n_segs + 1, dtype=np.float64)]) @ m_fit

    n_avg = n_ams.mean(axis=0).astype(np.float64)
    n_len = float(np.linalg.norm(n_avg))
    n_avg = (n_avg / n_len) if n_len > 1e-6 else np.array([0.0, 0.0, 1.0], dtype=np.float64)
    n_disc = np.repeat(n_avg[None, :], n_segs + 1, axis=0)

    uv_u = np.concatenate([[0.5], 0.5 + 0.5 * cos_t])
    uv_v = np.concatenate([[0.5], 0.5 + 0.5 * sin_t])
    uv_disc = np.column_stack([uv_u, uv_v])

    tris_disc = np.array([(0, 1 + k, 1 + ((k + 1) % n_segs)) for k in range(n_segs)], dtype=np.int64)
    e1 = p_disc[tris_disc[:, 1]] - p_disc[tris_disc[:, 0]]
    e2 = p_disc[tris_disc[:, 2]] - p_disc[tris_disc[:, 0]]
    if float(np.mean(np.cross(e1, e2) @ n_avg)) < 0.0:
        tris_disc = tris_disc[:, [0, 2, 1]]
    return p_disc, n_disc, uv_disc, tris_disc


def extract_display_layout_from_meb(dm: R.Meb) -> dict | None:
    """Inspect a donor cockpit `.meb` across ALL IndexBuffers to extract LCD UV rect, RPM LED UVs, and warning LED UVs."""
    try:
        if not dm.ibufs or dm.num_verts < 3:
            return None
        uv_stream = dm.decoded(3, 0)
        pos_stream = dm.decoded(0)
        if uv_stream is None or pos_stream is None:
            return None
        pos = np.asarray(pos_stream, dtype=np.float64)
        uv = np.asarray(uv_stream, dtype=np.float64)

        has_lcd_mat = any(
            any(k in ib.material.lower() for k in ("lcd", "motec", "display"))
            and "mirror" not in ib.material.lower()
            for ib in dm.ibufs
        )
        mname_l = f"{dm.file_name} {dm.name}".lower()
        is_dedicated_display = ("display" in mname_l) or ("motec" in mname_l)

        comp_info = []
        for bi, ib in enumerate(dm.ibufs):
            ml = (ib.material or "").lower()
            if "mirror" in ml:
                continue
            is_light_ib = (
                "lcd_light" in ml or "lcd_lights" in ml or "lcd2" in ml
                or ("leds" in ml and "lcd" not in ml)
            )
            is_lcd_ib = ("lcd" in ml or "motec" in ml or "display" in ml) and not is_light_ib
            if has_lcd_mat and not (is_lcd_ib or is_light_ib):
                continue
            if not has_lcd_mat and not is_dedicated_display:
                continue
            if not has_lcd_mat and is_dedicated_display and bi > 0 and not is_light_ib:
                continue

            tris = np.asarray(ib.indices, dtype=np.int64).reshape(-1, 3)
            if len(tris) == 0:
                continue
            parent = list(range(dm.num_verts))

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for a, b, c in tris:
                ra, rb, rc = find(int(a)), find(int(b)), find(int(c))
                parent[rb] = ra
                parent[rc] = ra
            comps = {}
            for idx in np.unique(tris):
                comps.setdefault(find(int(idx)), []).append(int(idx))

            kind = "LIGHT" if is_light_ib else "LCD"
            for idxs in comps.values():
                if len(idxs) < 3:
                    continue
                p = pos[idxs]
                u = uv[idxs]
                dx = float(p[:, 0].max() - p[:, 0].min())
                dy = float(p[:, 1].max() - p[:, 1].min())
                dz = float(p[:, 2].max() - p[:, 2].min())
                area = max(dx * dy, dx * dz, dy * dz)
                comp_info.append({
                    "kind": kind,
                    "area": area,
                    "dx": dx,
                    "dy": dy,
                    "dz": dz,
                    "xc": float(p[:, 0].mean()),
                    "yc": float(p[:, 1].mean()),
                    "zc": float(p[:, 2].mean()),
                    "x0": float(p[:, 0].min()),
                    "y0": float(p[:, 1].min()),
                    "x1": float(p[:, 0].max()),
                    "y1": float(p[:, 1].max()),
                    "uv": (float(u[:, 0].min()), float(u[:, 1].min()), float(u[:, 0].max()), float(u[:, 1].max())),
                })
        if not comp_info:
            return None

        lcd_cands = [c for c in comp_info if c["kind"] == "LCD"]
        if not lcd_cands:
            return None
        lcd0 = max(lcd_cands, key=lambda c: c["area"])
        # Merge tiled/split main LCD sub-quads adjacent to lcd0 (e.g. McLaren 720S 4-tile screen)
        lcd_group = [lcd0]
        for c in lcd_cands:
            if c is lcd0 or c["area"] < 0.08 * lcd0["area"]:
                continue
            gap_x = max(0.0, max(c["x0"] - lcd0["x1"], lcd0["x0"] - c["x1"]))
            gap_y = max(0.0, max(c["y0"] - lcd0["y1"], lcd0["y0"] - c["y1"]))
            if gap_x <= 0.025 and gap_y <= 0.025 and abs(c["zc"] - lcd0["zc"]) <= 0.03:
                lcd_group.append(c)
        lcd_set = set(id(c) for c in lcd_group)
        lcd_uv = (
            min(c["uv"][0] for c in lcd_group),
            min(c["uv"][1] for c in lcd_group),
            max(c["uv"][2] for c in lcd_group),
            max(c["uv"][3] for c in lcd_group),
        )
        lcd_yc = sum(c["yc"] for c in lcd_group) / len(lcd_group)
        lcd_x0 = min(c["x0"] for c in lcd_group)
        lcd_x1 = max(c["x1"] for c in lcd_group)
        lcd_y0 = min(c["y0"] for c in lcd_group)
        lcd_y1 = max(c["y1"] for c in lcd_group)
        lcd_w = max(lcd_x1 - lcd_x0, 1e-4)
        lcd_h = max(lcd_y1 - lcd_y0, 1e-4)
        led_max_dim = max(0.045, 0.35 * lcd_h)

        small_leds = [
            c for c in comp_info
            if id(c) not in lcd_set and max(c["dx"], c["dy"], c["dz"]) <= led_max_dim and c["area"] < 0.25 * lcd0["area"]
        ]
        # Scale-invariant horizontal top RPM LED row (handles both 1x and 0.1x scaled MEBs like Porsche Cup)
        rpm_leds = []
        top_cands = [
            c for c in small_leds
            if (c["yc"] >= lcd_y1 - 0.18 * lcd_h or (c["yc"] >= lcd_yc and c["uv"][3] <= lcd_uv[1] + 0.05))
        ]
        for y_tol, z_tol in ((0.08 * lcd_h, 0.45 * lcd_h), (0.20 * lcd_h, 0.70 * lcd_h)):
            best_row = []
            best_score = (0, 0, 0.0)
            for seed in top_cands:
                row = [
                    c for c in top_cands
                    if abs(c["yc"] - seed["yc"]) <= y_tol and abs(c["zc"] - seed["zc"]) <= z_tol
                ]
                if len(row) < 4:
                    continue
                x_span = max(c["xc"] for c in row) - min(c["xc"] for c in row)
                near_lcd = sum(1 for c in row if (lcd_x0 - 0.5 * lcd_w) <= c["xc"] <= (lcd_x1 + 0.5 * lcd_w))
                score = (1 if x_span > 0.25 * lcd_w else 0, near_lcd, x_span + 0.02 * lcd_w * len(row))
                if score > best_score:
                    best_score = score
                    best_row = row
            if best_row:
                rpm_leds = best_row
                break
        if not rpm_leds:
            rpm_leds = [c for c in small_leds if c["uv"][3] <= lcd_uv[1] + 0.04]
        rpm_leds.sort(key=lambda c: -c["xc"])
        rpm_set = set(id(c) for c in rpm_leds)

        warn_leds = [c for c in small_leds if id(c) not in rpm_set]
        warn_leds.sort(key=lambda c: (-c["yc"], -c["xc"]))
        return {
            "lcd_uv": lcd_uv,
            "rpm_leds": [c["uv"] for c in rpm_leds],
            "warn_leds": [c["uv"] for c in warn_leds],
        }
    except Exception:
        return None


DEFAULT_MFD_LAYOUT = {
    "lcd_uv": (0.0029, 0.1073, 0.9988, 0.8893),
    "rpm_leds": [(0.015 + i * 0.06, 0.015, 0.045 + i * 0.06, 0.070) for i in range(16)],
    "warn_leds": [(0.065 + i * 0.04, 0.015, 0.091 + i * 0.04, 0.070) for i in range(4)],
}


def resolve_display_mappings(
    kn5: Kn5File,
    items: list,
    base_layout: dict | None,
    mat_res: dict,
    ac_data: dict | None = None,
) -> dict:
    """Compute per-node UV rectangles and materials (`_LCD` vs `_LCD_LIGHT`) for dash and wheel display/LED nodes."""
    from .kn5_classify import classify_display_node

    layout = base_layout or DEFAULT_MFD_LAYOUT
    lcd_uv = tuple(layout["lcd_uv"]) if layout.get("lcd_uv") else DEFAULT_MFD_LAYOUT["lcd_uv"]
    rpm_slots = list(layout.get("rpm_leds") or [])
    warn_slots = list(layout.get("warn_leds") or [])
    if not rpm_slots:
        du0, dv0, du1, dv1 = lcd_uv
        rpm_slots = [
            (du0 + (i / 10.0) * (du1 - du0), dv0, du0 + ((i + 0.8) / 10.0) * (du1 - du0), dv0 + 0.12 * (dv1 - dv0))
            for i in range(10)
        ]
    if not warn_slots:
        warn_slots = [rpm_slots[-1], rpm_slots[0]]

    dig = (ac_data or {}).get("digital") or {}
    rpm_ini_order = {}
    for oi, entry in enumerate(dig.get("rpm_leds") or []):
        nm = (entry.get("name") or "").lower()
        if nm:
            rpm_ini_order.setdefault(nm, oi)
    for ser in (dig.get("rpm_series") or []):
        base_oi = len(rpm_ini_order) + 100
        for si, nm in enumerate(ser.get("names") or []):
            rpm_ini_order.setdefault(nm.lower(), base_oi + si)

    static_nodes = set(layout.get("static_display_nodes") or ())
    rearcam_nodes = set(layout.get("rearcam_nodes") or ())

    node_kinds = {}
    node_force_mats = {}
    led_uv_map = {}
    lcd_items, led_items, static_items, rearcam_items = [], [], [], []
    by_group_rpm = {}  # role -> [a] (map DISPLAY_CPIT & STEERINGWHEEL_CPIT shift strips independently)
    warn_list = []

    lcd_mtx = mat_res.get("lcd_mtx")
    lcd_light_mtx = mat_res.get("lcd_light_mtx") or lcd_mtx
    mirror_mtx = mat_res.get("mirror_mtx")
    panel_rects = layout.get("panel_uv_rects") or {}

    for a in items:
        if a.node_idx in static_nodes:
            static_items.append(a)
            continue
        if a.node_idx in rearcam_nodes:
            if mirror_mtx:
                node_force_mats[a.node_idx] = mirror_mtx
            rearcam_items.append(a)
            continue
        dk = classify_display_node(kn5, a.node_idx, ac_data=ac_data)
        if not dk and (a.role == "DISPLAY_CPIT" or a.node_idx in panel_rects):
            dk = "LCD"
        if not dk:
            continue
        node_kinds[a.node_idx] = dk
        if dk == "LCD":
            if lcd_mtx:
                node_force_mats[a.node_idx] = lcd_mtx
            lcd_items.append(a)
        elif dk == "RPM_LED":
            if lcd_light_mtx:
                node_force_mats[a.node_idx] = lcd_light_mtx
            by_group_rpm.setdefault(a.role, []).append(a)
            led_items.append(a)
        elif dk == "WARN_LED":
            if lcd_light_mtx:
                node_force_mats[a.node_idx] = lcd_light_mtx
            warn_list.append(a)
            led_items.append(a)

    def _rpm_sort_key(a):
        nl = a.node_name.lower()
        if nl in rpm_ini_order:
            return (0, rpm_ini_order[nl], 0.0, nl)
        base_nm = re.sub(r"\.\d+$", "", nl)
        m_num = re.search(r"(\d+)(?!.*\d)", base_nm)
        return (1, -round(float(a.centroid_ac[0]), 4), int(m_num.group(1)) if m_num else 0, nl)

    for r_items in by_group_rpm.values():
        r_items.sort(key=_rpm_sort_key)
        n_r = len(r_items)
        m_r = len(rpm_slots)
        for i, a in enumerate(r_items):
            if n_r == 1:
                ti = m_r - 1
            elif n_r == m_r:
                ti = i
            else:
                ti = int(round(i * (m_r - 1) / (n_r - 1)))
            led_uv_map[a.node_idx] = rpm_slots[min(max(ti, 0), m_r - 1)]

    warn_list.sort(key=lambda a: (-round(float(a.centroid_ac[1]), 4), -round(float(a.centroid_ac[0]), 4), a.node_name.lower()))
    for i, a in enumerate(warn_list):
        led_uv_map[a.node_idx] = warn_slots[i % len(warn_slots)]

    preset_led_uvs = layout.get("led_uv_map") or {}
    for ni, rect_v in preset_led_uvs.items():
        if ni in node_kinds:
            led_uv_map[ni] = tuple(rect_v)

    display_uv_rects = {
        a.node_idx: tuple(panel_rects.get(a.node_idx, lcd_uv))
        for a in lcd_items
    }

    return {
        "display_uv_rect": lcd_uv,
        "display_uv_rects": display_uv_rects,
        "custom_hud": bool(layout.get("bgui_bytes")),
        "led_uv_map": led_uv_map,
        "node_force_materials": node_force_mats,
        "display_node_kinds": node_kinds,
        "lcd_items": lcd_items,
        "led_items": led_items,
        "static_items": static_items,
        "rearcam_items": rearcam_items,
    }


def _extract_group_arrays(
    kn5: Kn5File,
    items: list[MeshAssignment],
    mat_paths: dict,
    *,
    pivot_offset_ams2=(0.0, 0.0, 0.0),
    pivot_quat_xyzw=(0.0, 0.0, 0.0, 1.0),
    force_material: str | None = None,
    node_force_materials: dict | None = None,
    mat_uv_scales: dict | None = None,
    mat_uv1_scales: dict | None = None,
    mat_ao_maps: dict | None = None,
    mat_paths_nonlight: dict | None = None,
    mat_paths_redlight: dict | None = None,
    mirror_mat_ids: set | None = None,
    mirror_nodes: set | None = None,
    mirror_slots: dict | None = None,
    node_z_nudges: dict | None = None,
    display_uv_rect: tuple | None = None,
    display_uv_rects: dict | None = None,
    planar_lcd_uvs: bool = False,
    rpm_led_uvs: dict | None = None,
    display_node_kinds: dict | None = None,
    graphics_offset=(0.0, 0.0, 0.0),
):
    """Collect a list of KN5 MeshAssignments into unified AMS 2 local-space arrays.

    Returns dict(pos, nrm, uv_meb, uv1_meb, col, tris, tri_mat, mats, tri_light_kinds) or None if empty.
    """
    pos_list, nrm_list, uv_list, uv1_list, col_list, tri_list, mat_list, lk_list = [], [], [], [], [], [], [], []
    has_any_uv1 = False
    mats = []
    mat_idx_map = {}

    piv_off = np.array(pivot_offset_ams2, dtype=np.float64)
    piv_rot = _quat_to_mat3(pivot_quat_xyzw)
    piv_rot_inv = piv_rot.T  # orthonormal inverse
    led_tex_cache = {}

    v_off = 0
    for a in items:
        node = kn5.nodes[a.node_idx]
        if node.num_tris == 0 or node.pos is None:
            continue
        # World AC positions & normals -> AMS 2 car space via centralized ac_to_ams2_transform
        wp_ac = kn5.world_positions(node).astype(np.float64)
        wn_ac = kn5.world_normals(node).astype(np.float64)
        p_ams = ac_to_ams2_transform(wp_ac, graphics_offset=graphics_offset)
        n_ams = ac_to_ams2_transform(wn_ac, is_vector=True)

        # Transform into slot's local frame (undo pivot translation & rotation)
        p_loc = (p_ams - piv_off) @ piv_rot_inv.T
        n_loc = n_ams @ piv_rot_inv.T
        nl = np.linalg.norm(n_loc, axis=1, keepdims=True)
        bad_n = nl[:, 0] < 1e-6
        if bad_n.any():
            n_loc[bad_n] = np.array([0.0, 1.0, 0.0], dtype=np.float64)
            nl[bad_n] = 1.0
        n_loc /= nl
        if node_z_nudges and a.node_idx in node_z_nudges:
            # Nudge coplanar LCD or rear-camera quads forward toward driver (+Z in AMS 2) to eliminate Z-fighting
            n_dir = n_loc.copy()
            if float(n_dir[:, 2].mean()) < 0.0:
                n_dir = -n_dir
            p_loc = p_loc + n_dir * float(node_z_nudges[a.node_idx])

        # UV0: AC stores v_kn5 = -v_fbx (mostly in [-1, 0]); normalize to DirectX V-down [0, 1] by +1.0
        uv = node.uv.astype(np.float64).copy()
        uv[:, 1] = uv[:, 1] + 1.0

        # Dashboard Motec LCD & RPM/warning shift-LED UV remapping (works in both DISPLAY_CPIT and STEERINGWHEEL_CPIT).
        # Always compute planar screen UVs from neutral upright AMS 2 world coordinates (`p_ams`, `n_ams`) rather than
        # pivot-rotated `p_loc` so steering-wheel displays whose `STEER_HR` dummy is tilted/rotated in AC stay upright!
        dkind = display_node_kinds.get(a.node_idx, "") if display_node_kinds else ""
        is_disp_or_led = bool(dkind) or (a.role == "DISPLAY_CPIT") or bool(rpm_led_uvs and a.node_idx in rpm_led_uvs)
        node_lcd_rect = (display_uv_rects or {}).get(a.node_idx) or display_uv_rect
        synth_tris = None
        if rpm_led_uvs and a.node_idx in rpm_led_uvs:
            disc = _fit_circular_led_disc(kn5, node, p_ams, n_ams, uv, led_tex_cache)
            if disc is not None:
                p_ams, n_ams, uv, synth_tris = disc
                p_loc = (p_ams - piv_off) @ piv_rot_inv.T
                n_loc = n_ams @ piv_rot_inv.T
                nl = np.linalg.norm(n_loc, axis=1, keepdims=True)
                bad_n = nl[:, 0] < 1e-6
                if bad_n.any():
                    n_loc[bad_n] = np.array([0.0, 1.0, 0.0], dtype=np.float64)
                    nl[bad_n] = 1.0
                n_loc /= nl
                if node_z_nudges and a.node_idx in node_z_nudges:
                    n_dir = n_loc.copy()
                    if float(n_dir[:, 2].mean()) < 0.0:
                        n_dir = -n_dir
                    p_loc = p_loc + n_dir * float(node_z_nudges[a.node_idx])
            uv = _map_led_uvs(p_ams, uv, rpm_led_uvs[a.node_idx])
        elif node_lcd_rect is not None and (dkind == "LCD" or (not dkind and a.role == "DISPLAY_CPIT")):
            uv = _map_lcd_uvs(p_ams, n_ams, uv, node_lcd_rect, planar_only=planar_lcd_uvs)

        # Live AMS 2 rearview mirror UV mapping (COMMON_MIRROR.dds):
        # Verified on porsche_992_cup: LEFT x>0.35 -> u in [0.50, 0.98], RIGHT x<-0.35 -> u in [0.02, 0.50],
        # CENTER -> u in [0.02, 0.98], always corr(x, u) = +1.0 and corr(y, v) = -1.0.
        is_mirror_mesh = bool((mirror_mat_ids and a.mat_id in mirror_mat_ids) or (mirror_nodes and a.node_idx in mirror_nodes))
        if is_mirror_mesh and len(p_ams) >= 3:
            cx_m = float(p_ams[:, 0].mean())
            x_lo, x_hi = float(p_ams[:, 0].min()), float(p_ams[:, 0].max())
            y_lo, y_hi = float(p_ams[:, 1].min()), float(p_ams[:, 1].max())
            nx_m = (p_ams[:, 0] - x_lo) / max(x_hi - x_lo, 1e-4)
            ny_m = (y_hi - p_ams[:, 1]) / max(y_hi - y_lo, 1e-4)
            mslot = (mirror_slots or {}).get(a.node_idx, "")
            if mslot == "MIRROR_L" or (not mslot and cx_m > 0.35):
                uv[:, 0] = 0.50 + nx_m * 0.48
                uv[:, 1] = 0.05 + ny_m * 0.90
            elif mslot == "MIRROR_R" or (not mslot and cx_m < -0.35):
                uv[:, 0] = 0.02 + nx_m * 0.48
                uv[:, 1] = 0.05 + ny_m * 0.90
            else:
                uv[:, 0] = 0.02 + nx_m * 0.96
                uv[:, 1] = 0.18 + ny_m * 0.64

        # Per-vertex AO (COLOR0 RGB): combine detail AO maps (if present) with geometric hemisphere/cavity AO
        col = np.full((len(p_loc), 4), 255, dtype=np.uint8)
        if not is_mirror_mesh and not is_disp_or_led:
            ao_geom = _compute_vertex_ao(a.role, p_ams, p_loc, n_ams, float(piv_off[0]), a.light_kind or "")
            if mat_ao_maps and a.mat_id in mat_ao_maps:
                ao_img = mat_ao_maps[a.mat_id]
                ah, aw = ao_img.shape[:2]
                u_m = np.mod(uv[:, 0], 1.0)
                v_m = np.mod(uv[:, 1], 1.0)
                px = np.clip((u_m * (aw - 1)).astype(np.int32), 0, aw - 1)
                py = np.clip((v_m * (ah - 1)).astype(np.int32), 0, ah - 1)
                ao_samp = ao_img[py, px, :3].astype(np.float32)
                base_col = 115.0 + ao_samp * (140.0 / 255.0)
                col[:, :3] = np.clip(base_col * (0.85 + 0.15 * ao_geom[:, None]) + 0.5, 108, 255).astype(np.uint8)
            elif not (a.role == "DISPLAY_CPIT" or a.role.startswith("WINDOWS_") or (a.role == "LIGHTS" and a.light_kind)):
                v_c = np.clip(ao_geom[:, None] * 255.0 + 0.5, 105, 250).astype(np.uint8)
                col[:, :3] = v_c

        # Hardware WRAP tiling for repeating micro-pattern detail materials (never scale LCD/LED UVs!)
        uv1 = uv.copy()
        if not is_mirror_mesh and not is_disp_or_led and mat_uv_scales and a.mat_id in mat_uv_scales:
            uv *= float(mat_uv_scales[a.mat_id])
            uv1 = uv.copy()
        elif not is_mirror_mesh and not is_disp_or_led and mat_uv1_scales and a.mat_id in mat_uv1_scales:
            uv1 = uv * float(mat_uv1_scales[a.mat_id])
            has_any_uv1 = True

        # Triangles: evaluate det(M) strictly in AC space (before fixed AC -> AMS 2 Z -> -Z reflection)
        # so mirrored AC nodes (det_ac < 0) never suffer double index inversion (0, 2, 1):
        #   - det_ac >= 0 (normal AC node): 0 AC flips + 1 Z-reflection flip = 1 net flip.
        #   - det_ac <  0 (mirrored AC node): 1 AC mirror flip + 1 Z-reflection flip = 0 net flips.
        if synth_tris is not None:
            t = synth_tris.copy()
        else:
            t = node.indices.astype(np.int64).reshape(-1, 3)
            ok = (t[:, 0] < len(p_loc)) & (t[:, 1] < len(p_loc)) & (t[:, 2] < len(p_loc))
            ok &= (t[:, 0] != t[:, 1]) & (t[:, 1] != t[:, 2]) & (t[:, 0] != t[:, 2])
            t = t[ok]
            if not len(t):
                continue
            det_ac = float(np.linalg.det(node.world_matrix[:3, :3]))
            needs_ac_flip = det_ac < -1e-9
            needs_z_flip = True
            if needs_ac_flip ^ needs_z_flip:
                t = t[:, [0, 2, 1]]
        e1 = p_loc[t[:, 1]] - p_loc[t[:, 0]]
        e2 = p_loc[t[:, 2]] - p_loc[t[:, 0]]
        fn = np.cross(e1, e2)
        fn_l = np.linalg.norm(fn, axis=1, keepdims=True)
        valid_f = (fn_l[:, 0] > 1e-10)
        if valid_f.any():
            fn_u = fn[valid_f] / fn_l[valid_f]
            vn_u = (n_loc[t[valid_f, 0]] + n_loc[t[valid_f, 1]] + n_loc[t[valid_f, 2]]) / 3.0
            if float(np.mean(np.sum(fn_u * vn_u, axis=1))) < -0.25:
                t = t[:, [0, 2, 1]]

        if node_force_materials and a.node_idx in node_force_materials:
            mpath = node_force_materials[a.node_idx]
        elif force_material:
            mpath = force_material
        elif a.role == "LIGHTS" and a.light_kind.startswith(("BRAKE", "TAIL", "RAIN")) and mat_paths_redlight and a.mat_id in mat_paths_redlight:
            mpath = mat_paths_redlight[a.mat_id]
        elif a.role != "LIGHTS" and mat_paths_nonlight and a.mat_id in mat_paths_nonlight:
            mpath = mat_paths_nonlight[a.mat_id]
        else:
            mpath = mat_paths.get(a.mat_id, r"vehicles\unknown\unknown.mtx")
        if mpath not in mat_idx_map:
            mat_idx_map[mpath] = len(mats)
            mats.append(mpath)
        mi = mat_idx_map[mpath]

        pos_list.append(p_loc.astype(np.float32))
        nrm_list.append(n_loc.astype(np.float32))
        uv_list.append(uv.astype(np.float32))
        uv1_list.append(uv1.astype(np.float32))
        col_list.append(col)
        tri_list.append(t + v_off)
        mat_list.append(np.full(len(t), mi, dtype=np.int64))
        lk_list.append(np.full(len(t), a.light_kind or "", dtype=object))
        v_off += len(p_loc)

    if not tri_list:
        return None
    res = {
        "pos": np.concatenate(pos_list, axis=0),
        "nrm": np.concatenate(nrm_list, axis=0),
        "uv_meb": np.concatenate(uv_list, axis=0),
        "col": np.concatenate(col_list, axis=0),
        "tris": np.concatenate(tri_list, axis=0),
        "tri_mat": np.concatenate(mat_list, axis=0),
        "mats": mats,
        "tri_light_kinds": np.concatenate(lk_list, axis=0),
    }
    if has_any_uv1:
        res["uv1_meb"] = np.concatenate(uv1_list, axis=0)
    return res


def partition_assignments(
    items: list[MeshAssignment],
    max_verts: int = MAX_VERTS_PER_MEB,
    max_tris: int = MAX_TRIS_PER_MEB,
) -> list[list[MeshAssignment]]:
    """Split MeshAssignments into chunks safely under BOTH AMS 2's vertex limit and 65,535-tri/ibuf ceiling."""
    if not items:
        return []
    # Sort by material so identical materials stay together whenever possible
    ordered = sorted(items, key=lambda a: (a.mat_id, -a.verts))
    chunks = []
    cur = []
    cur_v = 0
    cur_t = 0
    for a in ordered:
        est_v = max(a.verts, int(a.verts * 1.05))
        est_t = a.tris
        if cur and (cur_v + est_v > max_verts or cur_t + est_t > max_tris):
            chunks.append(cur)
            cur = [a]
            cur_v = est_v
            cur_t = est_t
        else:
            cur.append(a)
            cur_v += est_v
            cur_t += est_t
    if cur:
        chunks.append(cur)
    return chunks


def can_fit_single_meb(
    arrs: dict | None,
    max_verts: int = 65000,
    max_tris_per_mat: int = 65000,
) -> bool:
    """Return True if `arrs` welds strictly under `max_verts` and every material stays <= `max_tris_per_mat`."""
    if arrs is None or not len(arrs.get("tris", ())):
        return False
    tris = np.asarray(arrs["tris"], dtype=np.int64)
    tri_mat = np.asarray(arrs["tri_mat"], dtype=np.int64)
    for g in np.unique(tri_mat):
        if int((tri_mat == g).sum()) > max_tris_per_mat:
            return False
    if len(arrs["pos"]) <= 30000:
        return True
    c_idx = tris.ravel()
    dump = {
        "pos": np.asarray(arrs["pos"], dtype=np.float32)[c_idx],
        "nrm": np.asarray(arrs["nrm"], dtype=np.float32)[c_idx],
        "vidx": c_idx,
        "mat": tri_mat.astype(np.int32),
        "uv0": np.asarray(arrs["uv_meb"], dtype=np.float32)[c_idx],
        "donor": np.zeros(len(c_idx), dtype=np.int8),
    }
    if arrs.get("uv1_meb") is not None:
        dump["uv1"] = np.asarray(arrs["uv1_meb"], dtype=np.float32)[c_idx]
    first, _ = meshweld.weld(dump)
    return len(first) <= max_verts


def _split_arrays_by_verts(
    arrs: dict,
    max_verts: int = MAX_VERTS_PER_MEB,
    max_tris: int = MAX_TRIS_PER_MEB,
) -> list[dict]:
    """If an array dict exceeds max_verts OR max_tris (e.g. a 99k-tri single AC mesh), split triangles safely.

    Guarantees every output chunk AND every per-material IndexBuffer stays strictly <= max_tris (< 65,535)
    and <= max_verts (< 65,535), preventing Madness Engine external/replay camera stretched-vertex glitches!
    """
    nt = len(arrs["tris"])
    nv = len(arrs["pos"])
    if nv <= max_verts and nt <= max_tris:
        return [arrs]
    # Pick conservative triangle slice size that satisfies BOTH vertex and triangle budgets
    steps = []
    if nt > max_tris:
        steps.append(max_tris)
    if nv > max_verts:
        steps.append(max(200, int(nt * (max_verts / max(1, nv)) * 0.80)))
    step = min(steps) if steps else max_tris

    out = []
    # Keep per-material ordering intact so splitting never fragments unrelated materials unnecessarily
    order = np.argsort(arrs["tri_mat"], kind="stable")
    tris_s = arrs["tris"][order]
    tmat_s = arrs["tri_mat"][order]
    tlk_s = arrs["tri_light_kinds"][order] if arrs.get("tri_light_kinds") is not None else None

    pos = 0
    while pos < nt:
        cur_step = min(step, nt - pos)
        while True:
            sub_t = tris_s[pos:pos + cur_step]
            used, inv = np.unique(sub_t.ravel(), return_inverse=True)
            if len(used) <= max_verts or cur_step <= 500:
                break
            cur_step = max(500, int(cur_step * (max_verts / len(used)) * 0.85))
        entry = {
            "pos": arrs["pos"][used],
            "nrm": arrs["nrm"][used],
            "uv_meb": arrs["uv_meb"][used],
            "tris": inv.reshape(-1, 3),
            "tri_mat": tmat_s[pos:pos + cur_step],
            "mats": arrs["mats"],
            "tri_light_kinds": tlk_s[pos:pos + cur_step] if tlk_s is not None else np.full(cur_step, "", dtype=object),
        }
        if arrs.get("col") is not None:
            entry["col"] = arrs["col"][used]
        if arrs.get("uv1_meb") is not None:
            entry["uv1_meb"] = arrs["uv1_meb"][used]
        out.append(entry)
        pos += cur_step
    return out


# ------------------------------------------------------------------ Light ID resolution
def resolve_light_id(light_kind: str, pos_ams2: np.ndarray, tmpl: BB._Template | None = None, donor_light_ids: dict | None = None):
    """Map a semantic light kind -> (light_id, intensity) in AMS 2 TEXCOORD4."""
    if not light_kind:
        return (0.0, 0.0)
    if donor_light_ids:
        if light_kind in donor_light_ids:
            return tuple(float(x) for x in donor_light_ids[light_kind])
        # Match by category prefix if exact side wasn't recorded
        prefix = light_kind.split("_")[0]
        for k, val in donor_light_ids.items():
            if k.startswith(prefix):
                return tuple(float(x) for x in val)
    if tmpl is not None and tmpl.lights:
        # Pick donor stream carrying light IDs
        k = next(iter(tmpl.lights))
        donor_lights = tmpl.lights[k]
        # Match by semantic side & front/rear against donor's real lamp centroids
        is_front = light_kind.startswith(("HEADLIGHT", "DRL"))
        is_left = light_kind.endswith("_L")
        is_right = light_kind.endswith("_R")
        best = None
        for lid, (centroid, val) in donor_lights.items():
            c_front = centroid[2] < 0.0  # AMS 2: -Z is front
            if is_front != c_front:
                continue
            score = float(np.sum((centroid - pos_ams2) ** 2))
            if is_left and centroid[0] < -0.05:
                score += 10.0
            if is_right and centroid[0] > 0.05:
                score += 10.0
            if best is None or score < best[0]:
                best = (score, (float(lid), float(val)))
        if best is not None:
            return best[1]
    return DEFAULT_LIGHT_IDS.get(light_kind, (1.0, -3.0))


# ------------------------------------------------------------------ MEB serialization (Direct)
def build_meb_from_arrays(
    arrs: dict,
    file_name: str,
    mesh_name: str,
    *,
    role_kind: str = "body",
    corner: str = "",
    template: BB._Template | None = None,
    donor_light_ids: dict | None = None,
    encrypt_pos: bool = True,
    dyn_env: int = 1,
) -> R.Meb:
    """Build a valid AMS 2 static `.meb` directly from AMS 2 local-space arrays (zero Blender).

    Supports both:
      - `template` given: reproduces the donor's exact stream layout (filling extra streams via `_Template`).
      - `template=None` (standalone): generates canonical Madness Engine stream layouts per `role_kind`.
    """
    pos_in = np.asarray(arrs["pos"], dtype=np.float32)
    nrm_in = np.asarray(arrs["nrm"], dtype=np.float32)
    uv_in = np.asarray(arrs["uv_meb"], dtype=np.float32)
    uv1_in = np.asarray(arrs["uv1_meb"], dtype=np.float32) if arrs.get("uv1_meb") is not None else None
    tris = np.asarray(arrs["tris"], dtype=np.int64)
    tri_mat = np.asarray(arrs["tri_mat"], dtype=np.int64)
    mats = list(arrs["mats"])
    tri_lk = arrs.get("tri_light_kinds")

    # Build per-corner dump for meshweld (note: meshweld expects uv0 in any consistent space)
    c_idx = tris.ravel()
    dump = {
        "pos": pos_in[c_idx],
        "nrm": nrm_in[c_idx],
        "vidx": c_idx.astype(np.int64),
        "mat": tri_mat.astype(np.int32),
        "uv0": uv_in[c_idx],
        "donor": np.zeros(len(c_idx), dtype=np.int8),
    }
    if uv1_in is not None:
        dump["uv1"] = uv1_in[c_idx]
    if tri_lk is not None and role_kind == "lights":
        # Encode light kind ID as float corner attr so vertices with different lamps don't weld together
        uniq_lk, lk_inv = np.unique(tri_lk.astype(str), return_inverse=True)
        dump["attr:LIGHT_GRP"] = np.repeat(lk_inv.astype(np.float32), 3)
    else:
        uniq_lk = None

    first, inv = meshweld.weld(dump)
    nv = len(first)
    if nv == 0:
        raise ValueError(f"{file_name}: empty mesh after welding")
    if nv > 65535:
        raise ValueError(f"{file_name}: {nv} vertices > 65535 limit after welding")

    tri_idx = inv.reshape(-1, 3)
    vmat = np.repeat(tri_mat, 3)[first]
    pos = dump["pos"][first].astype(np.float32).astype(np.float64)
    nrm = dump["nrm"][first].astype(np.float64)
    nl = np.linalg.norm(nrm, axis=1, keepdims=True)
    bad_n = nl[:, 0] < 1e-6
    if bad_n.any():
        nrm[bad_n] = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        nl[bad_n] = 1.0
    nrm /= nl
    uv0 = dump["uv0"][first].astype(np.float64)
    uv1 = dump["uv1"][first].astype(np.float64) if "uv1" in dump else None

    # Lengyel tangents: AMS 2 swaps semantic 4 (TANGENT = +dP/dv = B) and 5 (BINORMAL = +dP/du = T)
    T, B = BB.tangents_np(pos, nrm, uv0, tri_idx.ravel())

    # Light control TEXCOORD4 for lights meshes (split bilateral merged meshes into L/R electric IDs!)
    tc4_lights = None
    if role_kind == "lights" and uniq_lk is not None:
        tc4_lights = np.zeros((nv, 2), dtype=np.float64)
        vlk = np.repeat(lk_inv, 3)[first]
        for gi, kind_str in enumerate(uniq_lk):
            if not kind_str:
                continue
            sel = vlk == gi
            if not sel.any():
                continue
            k_str = str(kind_str)
            pts_sel = pos[sel]
            if k_str.endswith(("_L", "_R")) and pts_sel[:, 0].min() < -0.25 and pts_sel[:, 0].max() > 0.25:
                sel_l = sel & (pos[:, 0] >= 0.0)
                sel_r = sel & (pos[:, 0] < 0.0)
                k_base = k_str[:-2]
                if sel_l.any():
                    lid_l, val_l = resolve_light_id(f"{k_base}_L", pos[sel_l].mean(axis=0), template, donor_light_ids=donor_light_ids)
                    tc4_lights[sel_l, 0] = lid_l
                    tc4_lights[sel_l, 1] = val_l
                if sel_r.any():
                    lid_r, val_r = resolve_light_id(f"{k_base}_R", pos[sel_r].mean(axis=0), template, donor_light_ids=donor_light_ids)
                    tc4_lights[sel_r, 0] = lid_r
                    tc4_lights[sel_r, 1] = val_r
            else:
                cent = pts_sel.mean(axis=0)
                lid, val = resolve_light_id(k_str, cent, template, donor_light_ids=donor_light_ids)
                tc4_lights[sel, 0] = lid
                tc4_lights[sel, 1] = val

    m = R.Meb()
    m.file_name = file_name
    m.version = template.m.version if template is not None else 0x01000000
    m.has_bones = 0
    m.dyn_env = template.m.dyn_env if template is not None else (0 if role_kind in ("needle", "display") else dyn_env)
    m.pad = 0
    m.name = mesh_name.upper()
    m.num_verts = nv
    bb = BB._np_aabb(pos)
    m.aabb = bb
    m.sphere = BB._np_mesh_sphere(pos, bb)

    pos_fmt = R.FMT_ENC_POS if encrypt_pos else 2
    pos_raw = pos.astype("<f4").tobytes()
    if pos_fmt == R.FMT_ENC_POS:
        pos_raw = R.crypt_positions(pos_raw, file_name)

    if arrs.get("col") is not None:
        col_in = np.asarray(arrs["col"], dtype=np.uint8)
        col = col_in[c_idx][first].copy()
    else:
        col = np.full((nv, 4), 255, dtype=np.uint8)
    if template is not None and template.col is not None:
        for g in np.unique(vmat):
            col[vmat == g, 3] = template.alpha(mats[g])

    if template is not None:
        for s in template.m.streams:
            sem = s.semantic
            if sem == 0:
                raw = pos.astype("<f4").tobytes()
                if s.fmt == R.FMT_ENC_POS:
                    raw = R.crypt_positions(raw, file_name)
                m.streams.append(R.Stream(s.fmt, 0, 0, raw))
            elif sem == 2:
                m.streams.append(R.Stream(s.fmt, 2, 0, nrm.astype("<f4").tobytes()))
            elif sem == 4:
                m.streams.append(R.Stream(s.fmt, 4, 0, B.astype("<f4").tobytes()))
            elif sem == 5:
                m.streams.append(R.Stream(s.fmt, 5, 0, T.astype("<f4").tobytes()))
            elif sem == 6:
                m.streams.append(R.Stream(s.fmt, 6, 0, col.tobytes()))
            elif sem == 3:
                k = s.index
                comps = BB.FMT_COMPS[s.fmt]
                if k == 0:
                    arr = np.zeros((nv, comps), dtype=np.float32)
                    arr[:, :2] = uv0.astype(np.float32)
                elif k in template.light_ids and tc4_lights is not None:
                    arr = np.zeros((nv, comps), dtype=np.float32)
                    arr[:, :2] = tc4_lights.astype(np.float32)
                else:
                    arr = np.zeros((nv, comps), dtype=np.float32)
                    for g in np.unique(vmat):
                        sel = vmat == g
                        arr[sel] = template.fit(mats[g], k, comps)(pos[sel]).astype(np.float32)
                m.streams.append(R.Stream(s.fmt, 3, k, arr.astype("<f4").tobytes()))
    else:
        # Canonical standalone Madness Engine stream layouts (verified from vanilla AMS 2 .bff & mods)
        m.streams.append(R.Stream(pos_fmt, 0, 0, pos_raw))
        m.streams.append(R.Stream(4, 6, 0, col.tobytes()))
        m.streams.append(R.Stream(2, 2, 0, nrm.astype("<f4").tobytes()))
        if role_kind == "display":
            m.streams.append(R.Stream(1, 3, 0, uv0.astype("<f4").tobytes()))
        else:
            m.streams.append(R.Stream(2, 4, 0, B.astype("<f4").tobytes()))
            m.streams.append(R.Stream(2, 5, 0, T.astype("<f4").tobytes()))
            if role_kind in ("wheel", "disc"):
                # Vanilla AMS 2 wheel & brake disc meshes use float3 TEXCOORD0 (u, v, 0)
                uv3 = np.zeros((nv, 3), dtype="<f4")
                uv3[:, :2] = uv0.astype("<f4")
                m.streams.append(R.Stream(2, 3, 0, uv3.tobytes()))
                if role_kind == "disc":
                    # Vanilla AMS 2 wheels.fx + USE_LIGHT_CONTROL reads brake glow ID from TEXCOORD1 (FL=13, FR=14, RL=15, RR=16)
                    dlid, dval = DISC_LIGHT_IDS.get(corner.upper(), (13.0, -0.6))
                    tc1 = np.empty((nv, 2), dtype="<f4")
                    tc1[:, 0] = dlid
                    tc1[:, 1] = dval
                    m.streams.append(R.Stream(1, 3, 1, tc1.tobytes()))
            else:
                m.streams.append(R.Stream(1, 3, 0, uv0.astype("<f4").tobytes()))
                if uv1 is not None:
                    m.streams.append(R.Stream(1, 3, 1, uv1.astype("<f4").tobytes()))
                if role_kind in ("body", "windows", "interior", "needle", "steer", "caliper"):
                    # Include TEXCOORD3 (crumple), TEXCOORD2 (bodywork_carbon / livery / rain), and TEXCOORD4
                    # so bodywork_carbon.fx / bodywork2.fx / mechanical_metal / vehicles_basic never read an unbound vertex stream!
                    m.streams.append(R.Stream(0, 3, 3, np.zeros((nv, 1), dtype="<f4").tobytes()))
                    m.streams.append(R.Stream(1, 3, 2, uv0.astype("<f4").tobytes()))
                    m.streams.append(R.Stream(1, 3, 4, np.zeros((nv, 2), dtype="<f4").tobytes()))
                elif role_kind == "lights":
                    m.streams.append(R.Stream(0, 3, 3, np.zeros((nv, 1), dtype="<f4").tobytes()))
                    m.streams.append(R.Stream(1, 3, 2, uv0.astype("<f4").tobytes()))
                    tc4 = tc4_lights if tc4_lights is not None else np.zeros((nv, 2), dtype=np.float64)
                    m.streams.append(R.Stream(1, 3, 4, tc4.astype("<f4").tobytes()))

    # Build contiguous per-material index buffers
    for g in range(len(mats)):
        sel = tri_mat == g
        if not sel.any():
            continue
        ix = tri_idx[sel].ravel()
        sub = pos[np.unique(ix)]
        b2 = BB._np_aabb(sub)
        sph = W.ibuf_sphere(b2)
        m.ibufs.append(R.IndexBuffer(mats[g], 0, tuple(int(x) for x in ix), int(ix.min()), int(ix.max()), sph, b2))

    return m


# ------------------------------------------------------------------ Synthesized Lightglow Billboards
def build_lightglows_meb(
    lamps: list,
    file_name: str,
    mesh_name: str,
    flares_mtx: str,
    *,
    is_front: bool = True,
    encrypt_pos: bool = True,
) -> R.Meb | None:
    """Synthesize `*_LIGHTGLOWS_F_LODA.meb` or `*_LIGHTGLOWS_R_LODA.meb` flare billboards.

    Matches verified AMS 2 `lightglow_billboard.fx` meshes (`porsche_992_cup_lightglows_f/r_loda.meb`) 1:1:
      - `POSITION0`: 4 actual non-degenerate quad corners in the rotated node frame (NOT collapsed to 1 point!)
      - `TEXCOORD0`: single 4x2 sprite-sheet cell of `common_lightflares.dds` (front white vs rear red)
      - `TEXCOORD1`: matching per-corner billboard offsets `(ox, oy, 0)`
      - `TEXCOORD2`: `(light_id, intensity)` (`17/-3` front, `3/-3` rear)
      - `indices`: `(2, 3, 1, 1, 0, 2)` winding matching native Madness Engine billboards
    """
    if not lamps:
        return None
    # Node matrix in VHF:
    #   front uses Rx(-90): (x, y, z)_car -> local = (x, -z, y)
    #   rear  uses Rx(+90): (x, y, z)_car -> local = (x, z, -y)
    pos, nrm, col, uv0, tc1, tc2, idx = [], [], [], [], [], [], []
    if is_front:
        # White headlight/DRL cell in common_lightflares.dds (top-right 1/4 x 1/2 cell)
        corners_uv = [
            (0.750, 0.502), (0.998, 0.502),
            (0.750, 0.001), (0.998, 0.001),
        ]
    else:
        # Red tail/brake cell in common_lightflares.dds (top-left 1/4 x 1/2 cell)
        corners_uv = [
            (0.001, 0.502), (0.249, 0.502),
            (0.001, 0.001), (0.249, 0.001),
        ]

    for li, lm in enumerate(lamps):
        cx, cy, cz = lm["pos_ams2"]
        sz = float(np.clip(lm.get("size", 0.11 if is_front else 0.08), 0.03, 0.18))
        lid = float(lm["light_id"])
        inten = float(lm.get("intensity", -3.0))
        if is_front:
            lx, ly, lz = cx, -cz, cy
            corners_pos = [
                (lx - sz, ly, lz - sz), (lx + sz, ly, lz - sz),
                (lx - sz, ly, lz + sz), (lx + sz, ly, lz + sz),
            ]
            offsets = [
                (-sz, -sz, 0.0), (sz, -sz, 0.0),
                (-sz, sz, 0.0), (sz, sz, 0.0),
            ]
        else:
            lx, ly, lz = cx, cz, -cy
            corners_pos = [
                (lx + sz, ly, lz + sz), (lx - sz, ly, lz + sz),
                (lx + sz, ly, lz - sz), (lx - sz, ly, lz - sz),
            ]
            offsets = [
                (sz, sz, 0.0), (-sz, sz, 0.0),
                (sz, -sz, 0.0), (-sz, -sz, 0.0),
            ]
        base = li * 4
        for c_i in range(4):
            pos.append(corners_pos[c_i])
            nrm.append((0.0, 1.0, 0.0))
            col.append((255, 255, 255, 255))
            uv0.append(corners_uv[c_i])
            tc1.append(offsets[c_i])
            tc2.append((lid, inten))
        # Native AMS 2 billboard quad winding (verified from porsche_992_cup_lightglows_r_loda.meb)
        idx += [base + 2, base + 3, base + 1, base + 1, base + 0, base + 2]

    pos_arr = np.array(pos, dtype=np.float64)
    nv = len(pos_arr)
    bb = BB._np_aabb(pos_arr)
    sph = BB._np_mesh_sphere(pos_arr, bb)

    m = R.Meb()
    m.file_name = file_name
    m.version = 0x01000000
    m.has_bones = 0
    m.dyn_env = 1
    m.pad = 0
    m.name = mesh_name.upper()
    m.num_verts = nv
    m.aabb = bb
    m.sphere = sph

    pos_fmt = R.FMT_ENC_POS if encrypt_pos else 2
    praw = pos_arr.astype("<f4").tobytes()
    if pos_fmt == R.FMT_ENC_POS:
        praw = R.crypt_positions(praw, file_name)

    m.streams = [
        R.Stream(pos_fmt, 0, 0, praw),
        R.Stream(4, 6, 0, np.array(col, dtype=np.uint8).tobytes()),
        R.Stream(2, 2, 0, np.array(nrm, dtype="<f4").tobytes()),
        R.Stream(1, 3, 0, np.array(uv0, dtype="<f4").tobytes()),
        R.Stream(2, 3, 1, np.array(tc1, dtype="<f4").tobytes()),
        R.Stream(1, 3, 2, np.array(tc2, dtype="<f4").tobytes()),
    ]
    m.ibufs = [R.IndexBuffer(flares_mtx, 0, tuple(idx), 0, nv - 1, W.ibuf_sphere(bb), bb)]
    return m


# ------------------------------------------------------------------ Ambient Shadow projection
def build_ambient_shadow_dds(kn5: Kn5File, width_m: float = 5.0, length_m: float = 7.0, size: int = 128) -> bytes:
    """Rasterize a soft top-down car silhouette shadow (`<car>_ambsh.dds`) in AMS 2's native 8-bit L8 format.

    Verified against real AMS 2 mods (`Porsche_992_cup_ambsh.dds`, `Ruf_CTR_Yellowbird_ambsh.dds`):
      - Format: 128x128 uncompressed 8-bit Luminance (`DDPF_LUMINANCE`, 1 mip)
      - Polarity: 0 (black) = NO shadow at outer edges; ~245 (white) = FULL shadow under the car footprint!
    """
    from PIL import Image, ImageFilter

    pts = []
    for n in kn5.mesh_nodes():
        if not n.active or not n.is_visible:
            continue
        wp = kn5.world_positions(n)
        if len(wp):
            pts.append(wp[::max(1, len(wp) // 800)])
    mask_f = np.zeros((size, size), dtype=np.float32)
    if pts:
        p = np.concatenate(pts, axis=0)
        # Keep projection well inside the quad margins so edges always fade cleanly to 0;
        # weight opacity by height proximity so low chassis/undertray cast darker AO than high wings/mirrors.
        w_m = max(float(width_m), 4.0)
        l_m = max(float(length_m), 6.0)
        u = ((p[:, 0] / w_m) + 0.5) * (size - 1)
        v = ((-p[:, 2] / l_m) + 0.5) * (size - 1)
        pad = max(6, size // 16)
        ok = (u >= pad) & (u < size - pad) & (v >= pad) & (v < size - pad)
        ui = u[ok].astype(np.int32)
        vi = v[ok].astype(np.int32)
        h_w = np.clip((1.15 - p[ok, 1].astype(np.float32)) / 0.95, 0.42, 1.0) * 248.0
        np.maximum.at(mask_f, (vi, ui), h_w)
    mask = np.clip(mask_f + 0.5, 0, 250).astype(np.uint8)
    im = Image.fromarray(mask, "L").filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(radius=5.0))
    arr = np.asarray(im, dtype=np.float32)
    # Guarantee an exact 0 border all around the quad so no rectangular seam can ever appear on track
    yy, xx = np.mgrid[0:size, 0:size]
    edge_dist = np.minimum.reduce([xx, size - 1 - xx, yy, size - 1 - yy]).astype(np.float32)
    fade = np.clip((edge_dist - 2.0) / 10.0, 0.0, 1.0)
    arr = np.clip(arr * fade + 0.5, 0, 250).astype(np.uint8)
    return ams_tex.dds_l8(arr)
