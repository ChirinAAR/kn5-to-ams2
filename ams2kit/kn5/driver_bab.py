"""AMS 2 driver skeleton (`.bab`) forward-kinematics reader and 8-root-bone shifter.

Verified against `animation\\driver\\driver_2016_e3_m.bas` (127-bone hierarchy) and real AMS 2 mods:
the Madness Engine driver skeleton contains 8 independent root bones (`parent == -1`):
  - `translation_main` (parent of IK hand/foot goals)
  - `body_hips` (parent of spine, neck, head/helmet, arms, hands, legs, feet)
  - `seatbelts_root`, `hans_root`, `seatbelts_rshoulder_01`, `seatbelts_lshoulder_01`,
    `seatbelts_rwaist_01`, `seatbelts_lwaist_01`

Shifting ONLY `translation_main` moves only the IK goal targets and leaves the driver torso,
helmet, hands, HANS, and belts stuck at the donor seat position. Shifting all 8 root bones across
every clip (respecting 4-byte padded bone names and static-pose `(0x3F800000, 0)` flags) moves
the entire AMS 2 driver cleanly while preserving all vanilla meshes, textures, and animations.
"""
from __future__ import annotations

import math
import struct

from . import kn5_geometry as G

DRIVER_ROOT_BONES = (
    "translation_main",
    "body_hips",
    "seatbelts_root",
    "hans_root",
    "seatbelts_rshoulder_01",
    "seatbelts_lshoulder_01",
    "seatbelts_rwaist_01",
    "seatbelts_lwaist_01",
)

CHAIN_HEAD = (
    "body_hips",
    "body_spine_1",
    "body_spine_2",
    "body_spine_3",
    "body_spine_4",
    "body_spine_5",
    "body_neck_1",
    "body_neck_2",
    "body_head",
)
CHAIN_L_HAND = (
    "body_hips",
    "body_spine_1",
    "body_spine_2",
    "body_spine_3",
    "body_spine_4",
    "body_spine_5",
    "body_L_shoulder",
    "body_L_arm",
    "body_L_forearm",
    "body_L_hand",
)
CHAIN_R_HAND = (
    "body_hips",
    "body_spine_1",
    "body_spine_2",
    "body_spine_3",
    "body_spine_4",
    "body_spine_5",
    "body_R_shoulder",
    "body_R_arm",
    "body_R_forearm",
    "body_R_hand",
)
CHAIN_L_IK = ("translation_main", "body_L_hand_ikgoal")
CHAIN_R_IK = ("translation_main", "body_R_hand_ikgoal")

_STATIC_POSE_FLAGS = (0x3F800000, 0)
_CHAIN_BONES = tuple(dict.fromkeys(CHAIN_HEAD + CHAIN_L_HAND + CHAIN_R_HAND + CHAIN_L_IK + CHAIN_R_IK))


def _qconj(q: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return (q[0], -q[1], -q[2], -q[3])


def _qnorm(q: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    n = math.sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3])
    if n < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    inv = 1.0 / n
    return (q[0] * inv, q[1] * inv, q[2] * inv, q[3] * inv)


def _qmul(q1: tuple[float, float, float, float], q2: tuple[float, float, float, float]):
    w1, x1, y1, z1 = q1
    w2, x2, y2, z2 = q2
    return (
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
    )


def _qrot(q: tuple[float, float, float, float], v: tuple[float, float, float]):
    w, x, y, z = q
    vx, vy, vz = v
    tx = 2.0 * (y * vz - z * vy)
    ty = 2.0 * (z * vx - x * vz)
    tz = 2.0 * (x * vy - y * vx)
    return (
        vx + w * tx + (y * tz - z * ty),
        vy + w * ty + (z * tx - x * tz),
        vz + w * tz + (x * ty - y * tx),
    )


def _vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vcross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vnorm(v: tuple[float, float, float]) -> tuple[tuple[float, float, float], float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n < 1e-12:
        return (0.0, 0.0, 0.0), 0.0
    inv = 1.0 / n
    return (v[0] * inv, v[1] * inv, v[2] * inv), n


def _q_from_two_vectors(u: tuple[float, float, float], v: tuple[float, float, float]) -> tuple[float, float, float, float]:
    un, ul = _vnorm(u)
    vn, vl = _vnorm(v)
    if ul < 1e-9 or vl < 1e-9:
        return (1.0, 0.0, 0.0, 0.0)
    d = _vdot(un, vn)
    if d >= 0.9999999:
        return (1.0, 0.0, 0.0, 0.0)
    if d <= -0.9999999:
        ortho = _vcross((1.0, 0.0, 0.0), un)
        ax, al = _vnorm(ortho)
        if al < 1e-6:
            ax, _ = _vnorm(_vcross((0.0, 1.0, 0.0), un))
        return (0.0, ax[0], ax[1], ax[2])
    c = _vcross(un, vn)
    return _qnorm((1.0 + d, c[0], c[1], c[2]))


def _iter_bone_pose_offsets(buf: bytes | bytearray, bone_name: str):
    """Yield every aligned static-pose struct offset (`end_nm`) for `bone_name` in `.bab` bytes."""
    tok = bone_name.encode("ascii")
    nlen = len(tok)
    i = 0
    total = len(buf)
    while True:
        i = buf.find(tok, i)
        if i < 0:
            break
        if i >= 4 and struct.unpack_from("<I", buf, i - 4)[0] == nlen:
            end_nm = (i + nlen + 3) & ~3
            if end_nm + 48 <= total and struct.unpack_from("<2I", buf, end_nm + 40) == _STATIC_POSE_FLAGS:
                qw, qx, qy, qz, tx, ty, tz = struct.unpack_from("<7f", buf, end_nm)
                vals = (qw, qx, qy, qz, tx, ty, tz)
                q2 = qw * qw + qx * qx + qy * qy + qz * qz
                if all(math.isfinite(v) for v in vals) and max(abs(tx), abs(ty), abs(tz)) < 5.0 and 0.5 <= q2 <= 1.5:
                    yield end_nm
        i += nlen


def _iter_bone_anim_tracks(buf: bytes | bytearray, bone_name: str):
    """Yield `(hdr_off, chan, nframes, data_off)` for every animated track of `bone_name` in `.bab` bytes."""
    tok = bone_name.encode("ascii")
    nlen = len(tok)
    i = 0
    total = len(buf)
    while True:
        i = buf.find(tok, i)
        if i < 0:
            break
        if i >= 24 and struct.unpack_from("<I", buf, i - 4)[0] == nlen:
            end_nm = (i + nlen + 3) & ~3
            if end_nm + 48 <= total and struct.unpack_from("<2I", buf, end_nm + 40) == _STATIC_POSE_FLAGS:
                i += nlen
                continue
            ttype, chan, nframes, _t0_u, _dur_u = struct.unpack_from("<5I", buf, i - 24)
            if ttype == 1 and chan in (0, 1) and 2 <= nframes <= 2000 and end_nm + 4 <= total:
                dt = struct.unpack_from("<f", buf, end_nm)[0]
                stride = 3 if chan == 0 else 4
                data_off = end_nm + 4
                if math.isfinite(dt) and 0.001 <= dt <= 1.0 and data_off + nframes * stride * 4 <= total:
                    yield (i - 4, chan, nframes, data_off)
        i += nlen


def measure_driver_bab_fk(bab_bytes: bytes) -> dict | None:
    """Compute world-space AMS 2 coordinates of key driver bones from a `.bab` binary via FK."""
    if not bab_bytes:
        return None
    poses: dict[str, list[tuple[tuple[float, float, float, float], tuple[float, float, float]]]] = {}
    for bn in _CHAIN_BONES:
        hits = []
        for off in _iter_bone_pose_offsets(bab_bytes, bn):
            qw, qx, qy, qz, tx, ty, tz = struct.unpack_from("<7f", bab_bytes, off)
            hits.append(((qw, qx, qy, qz), (tx, ty, tz)))
        poses[bn] = hits

    if not poses.get("body_hips") or not poses.get("body_head"):
        return None

    def _fk(chain: tuple[str, ...], clip_idx: int):
        q = (1.0, 0.0, 0.0, 0.0)
        px = py = pz = 0.0
        for bn in chain:
            hs = poses.get(bn)
            if not hs:
                continue
            lq, lp = hs[min(clip_idx, len(hs) - 1)]
            rx, ry, rz = _qrot(q, lp)
            px += rx
            py += ry
            pz += rz
            q = _qmul(q, lq)
        return (px, py, pz)

    idx_3pv = 2 if len(poses["body_hips"]) >= 3 else (len(poses["body_hips"]) - 1)
    hl = _fk(CHAIN_L_HAND, 0) if poses.get("body_L_hand") else None
    hr = _fk(CHAIN_R_HAND, 0) if poses.get("body_R_hand") else None
    arm_l = _fk(CHAIN_L_HAND[:-2], 0) if poses.get("body_L_arm") else None
    arm_r = _fk(CHAIN_R_HAND[:-2], 0) if poses.get("body_R_arm") else None
    ik_l = _fk(CHAIN_L_IK, 0) if poses.get("body_L_hand_ikgoal") else None
    ik_r = _fk(CHAIN_R_IK, 0) if poses.get("body_R_hand_ikgoal") else None

    out = {
        "hips_1pv": _fk(("body_hips",), 0),
        "hips_3pv": _fk(("body_hips",), idx_3pv),
        "head_1pv": _fk(CHAIN_HEAD, 0),
        "head_3pv": _fk(CHAIN_HEAD, idx_3pv),
    }
    if hl is not None:
        out["hand_l_1pv"] = hl
    if hr is not None:
        out["hand_r_1pv"] = hr
    if arm_l is not None:
        out["arm_l_1pv"] = arm_l
    if arm_r is not None:
        out["arm_r_1pv"] = arm_r
    if poses.get("body_L_forearm") and poses.get("body_L_hand"):
        _, v1 = _vnorm(poses["body_L_forearm"][0][1])
        _, v2 = _vnorm(poses["body_L_hand"][0][1])
        out["arm_l1"] = v1
        out["arm_l2"] = v2
    if hl is not None and hr is not None:
        out["hands_mid_1pv"] = (0.5 * (hl[0] + hr[0]), 0.5 * (hl[1] + hr[1]), 0.5 * (hl[2] + hr[2]))
    if ik_l is not None and ik_r is not None:
        out["ik_mid_1pv"] = (0.5 * (ik_l[0] + ik_r[0]), 0.5 * (ik_l[1] + ik_r[1]), 0.5 * (ik_l[2] + ik_r[2]))
    return out


def reposition_driver_bab(
    bab_bytes: bytes,
    delta_xyz: tuple[float, float, float],
    *,
    return_stats: bool = False,
):
    """Shift all 8 AMS 2 driver root bones across every clip in `.bab` by `(dx, dy, dz)`."""
    dx, dy, dz = (float(delta_xyz[0]), float(delta_xyz[1]), float(delta_xyz[2]))
    if not bab_bytes or (abs(dx) + abs(dy) + abs(dz) < 1e-4):
        return (bab_bytes, {}) if return_stats else bab_bytes
    if not all(math.isfinite(v) for v in (dx, dy, dz)):
        return (bab_bytes, {}) if return_stats else bab_bytes

    buf = bytearray(bab_bytes)
    stats: dict[str, int] = {}
    for root_bone in DRIVER_ROOT_BONES:
        count = 0
        for end_nm in _iter_bone_pose_offsets(buf, root_bone):
            px, py, pz = struct.unpack_from("<3f", buf, end_nm + 16)
            struct.pack_into("<3f", buf, end_nm + 16, px + dx, py + dy, pz + dz)
            count += 1
        if count:
            stats[root_bone] = count
    out = bytes(buf)
    return (out, stats) if return_stats else out


def _solve_2bone_arm_ik(
    p_arm: tuple[float, float, float],
    q_parent: tuple[float, float, float, float],
    q_arm_loc: tuple[float, float, float, float],
    v_fore: tuple[float, float, float],
    q_fore_loc: tuple[float, float, float, float],
    v_hand: tuple[float, float, float],
    q_hand_loc: tuple[float, float, float, float],
    err_w: tuple[float, float, float],
    weight: float,
    side: str,
    prev_qs: tuple | None = None,
):
    """Solve exact 2-bone analytical IK in world space while preserving upper/lower arm lengths & hand orientation."""
    q_arm_w = _qmul(q_parent, q_arm_loc)
    e_vec = _qrot(q_arm_w, v_fore)
    p_el = (p_arm[0] + e_vec[0], p_arm[1] + e_vec[1], p_arm[2] + e_vec[2])
    q_fore_w = _qmul(q_arm_w, q_fore_loc)
    h_vec = _qrot(q_fore_w, v_hand)
    p_wr = (p_el[0] + h_vec[0], p_el[1] + h_vec[1], p_el[2] + h_vec[2])
    q_hand_w = _qmul(q_fore_w, q_hand_loc)

    _, l1 = _vnorm(v_fore)
    _, l2 = _vnorm(v_hand)
    if l1 < 1e-4 or l2 < 1e-4:
        return q_arm_loc, q_fore_loc, q_hand_loc, p_wr, 0.0

    p_tgt = (p_wr[0] + weight * err_w[0], p_wr[1] + weight * err_w[1], p_wr[2] + weight * err_w[2])
    d_vec = (p_tgt[0] - p_arm[0], p_tgt[1] - p_arm[1], p_tgt[2] - p_arm[2])
    dir_t, d_raw = _vnorm(d_vec)
    if d_raw < 1e-6:
        dir_t = (0.0, 0.0, -1.0)
    d_min = abs(l1 - l2) + 0.015
    d_max = 0.985 * (l1 + l2)
    d = min(d_max, max(d_min, d_raw))
    p_tgt_eff = (p_arm[0] + d * dir_t[0], p_arm[1] + d * dir_t[1], p_arm[2] + d * dir_t[2])

    edot = _vdot(e_vec, dir_t)
    pole_raw = (e_vec[0] - edot * dir_t[0], e_vec[1] - edot * dir_t[1], e_vec[2] - edot * dir_t[2])
    u_pole, p_len = _vnorm(pole_raw)
    if p_len < 1e-5:
        fb = (0.8, -0.6, 0.0) if side == "L" else (-0.8, -0.6, 0.0)
        fdot = _vdot(fb, dir_t)
        u_pole, _ = _vnorm((fb[0] - fdot * dir_t[0], fb[1] - fdot * dir_t[1], fb[2] - fdot * dir_t[2]))

    cos_a = max(-1.0, min(1.0, (l1 * l1 + d * d - l2 * l2) / max(2.0 * l1 * d, 1e-9)))
    sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
    p_el_new = (
        p_arm[0] + (l1 * cos_a) * dir_t[0] + (l1 * sin_a) * u_pole[0],
        p_arm[1] + (l1 * cos_a) * dir_t[1] + (l1 * sin_a) * u_pole[1],
        p_arm[2] + (l1 * cos_a) * dir_t[2] + (l1 * sin_a) * u_pole[2],
    )

    dq1 = _q_from_two_vectors(e_vec, (p_el_new[0] - p_arm[0], p_el_new[1] - p_arm[1], p_el_new[2] - p_arm[2]))
    q_arm_w_new = _qnorm(_qmul(dq1, q_arm_w))
    q_arm_loc_new = _qnorm(_qmul(_qconj(q_parent), q_arm_w_new))

    q_fore_mid = _qmul(q_arm_w_new, q_fore_loc)
    u2_cur = _qrot(q_fore_mid, v_hand)
    u2_new = (p_tgt_eff[0] - p_el_new[0], p_tgt_eff[1] - p_el_new[1], p_tgt_eff[2] - p_el_new[2])
    dq2 = _q_from_two_vectors(u2_cur, u2_new)
    q_fore_w_new = _qnorm(_qmul(dq2, q_fore_mid))
    q_fore_loc_new = _qnorm(_qmul(_qconj(q_arm_w_new), q_fore_w_new))
    q_hand_loc_new = _qnorm(_qmul(_qconj(q_fore_w_new), q_hand_w))

    ref = prev_qs or (q_arm_loc, q_fore_loc, q_hand_loc)
    q_arm_loc_new = _match_hemisphere(q_arm_loc_new, ref[0])
    q_fore_loc_new = _match_hemisphere(q_fore_loc_new, ref[1])
    q_hand_loc_new = _match_hemisphere(q_hand_loc_new, ref[2])

    res_err = math.dist(p_tgt, p_tgt_eff)
    return q_arm_loc_new, q_fore_loc_new, q_hand_loc_new, p_tgt_eff, res_err


def _match_hemisphere(
    q: tuple[float, float, float, float],
    ref: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    dot = q[0] * ref[0] + q[1] * ref[1] + q[2] * ref[2] + q[3] * ref[3]
    if dot < 0.0:
        return (-q[0], -q[1], -q[2], -q[3])
    return q


def retarget_driver_arms_bab(
    bab_bytes: bytes,
    err_l: tuple[float, float, float],
    err_r: tuple[float, float, float],
    *,
    return_stats: bool = False,
):
    """Retarget left/right arm FK chains & IK goals in `.bab` via 2-bone analytical IK across static and animated tracks."""
    el = (float(err_l[0]), float(err_l[1]), float(err_l[2]))
    er = (float(err_r[0]), float(err_r[1]), float(err_r[2]))
    mag_l = math.sqrt(el[0] * el[0] + el[1] * el[1] + el[2] * el[2])
    mag_r = math.sqrt(er[0] * er[0] + er[1] * er[1] + er[2] * er[2])
    if not bab_bytes or (mag_l < 0.004 and mag_r < 0.004):
        return (bab_bytes, {"static_sides": 0, "anim_frames": 0}) if return_stats else bab_bytes
    if not all(math.isfinite(v) for v in (*el, *er)):
        return (bab_bytes, {"static_sides": 0, "anim_frames": 0}) if return_stats else bab_bytes

    buf = bytearray(bab_bytes)
    all_bones = tuple(dict.fromkeys(
        CHAIN_L_HAND + CHAIN_R_HAND + ("translation_main", "body_L_hand_ikgoal", "body_R_hand_ikgoal")
    ))
    statics: dict[str, list[int]] = {bn: list(_iter_bone_pose_offsets(buf, bn)) for bn in all_bones}
    anims: dict[str, list[tuple[int, int, int, int]]] = {bn: list(_iter_bone_anim_tracks(buf, bn)) for bn in all_bones}

    arm_anchors = statics.get("body_L_arm") or []
    if not arm_anchors:
        return (bab_bytes, {"static_sides": 0, "anim_frames": 0}) if return_stats else bab_bytes

    # Partition .bab into clip spans anchored by each static pose of `body_L_arm`
    clip_starts: list[int] = []
    for k, a_off in enumerate(arm_anchors):
        prev_lim = clip_starts[-1] + 48 if clip_starts else 0
        # Include torso/hips static table immediately preceding body_L_arm (~1-2 KB)
        earliest = a_off
        for bn in ("body_hips", "body_spine_1", "body_head", "body_L_shoulder"):
            for off in statics.get(bn, ()):
                if prev_lim <= off <= a_off and (a_off - off) <= 2200 and off < earliest:
                    earliest = off
        clip_starts.append(earliest)
    clip_spans = [
        (clip_starts[k], clip_starts[k + 1] if k + 1 < len(clip_starts) else len(buf))
        for k in range(len(clip_starts))
    ]

    # Inherited static poses across RollIn/RollOut/sub-clips (main clips define hips/translation_main)
    last_static: dict[str, tuple[int, tuple[float, float, float, float], tuple[float, float, float]]] = {}
    stats = {"static_sides": 0, "anim_tracks": 0, "anim_frames": 0, "max_residual": 0.0}

    def _read_static(off: int):
        qw, qx, qy, qz, tx, ty, tz = struct.unpack_from("<7f", buf, off)
        return ((qw, qx, qy, qz), (tx, ty, tz))

    def _parent_fk_before_arm(clip_poses: dict, chain: tuple[str, ...], anim_frame_map: dict, f_idx: int | None):
        q = (1.0, 0.0, 0.0, 0.0)
        px = py = pz = 0.0
        for bn in chain[:-3]:
            pose = clip_poses.get(bn)
            if not pose:
                continue
            sq, sp = pose[1], pose[2]
            rx, ry, rz = _qrot(q, sp)
            px += rx; py += ry; pz += rz
            if f_idx is not None and bn in anim_frame_map and f_idx < anim_frame_map[bn][0]:
                doff = anim_frame_map[bn][1] + f_idx * 16
                lq = struct.unpack_from("<4f", buf, doff)
            else:
                lq = sq
            q = _qmul(q, lq)
        # Arm translation relative to shoulder
        arm_pose = clip_poses.get(chain[-3])
        if arm_pose:
            rx, ry, rz = _qrot(q, arm_pose[2])
            px += rx; py += ry; pz += rz
        return (px, py, pz), q

    for c_start, c_end in clip_spans:
        clip_poses = dict(last_static)
        local_statics: dict[str, list[int]] = {}
        for bn in all_bones:
            hits = [o for o in statics.get(bn, ()) if c_start <= o < c_end]
            if hits:
                local_statics[bn] = hits
                q, p = _read_static(hits[0])
                clip_poses[bn] = (hits[0], q, p)
                last_static[bn] = clip_poses[bn]

        for side, chain, ik_bn, err_w in (
            ("L", CHAIN_L_HAND, "body_L_hand_ikgoal", el),
            ("R", CHAIN_R_HAND, "body_R_hand_ikgoal", er),
        ):
            mag = math.sqrt(err_w[0] * err_w[0] + err_w[1] * err_w[1] + err_w[2] * err_w[2])
            if mag < 0.004:
                continue
            b_sh = chain[-4]
            b_arm, b_fore, b_hand = chain[-3], chain[-2], chain[-1]
            if not (clip_poses.get(b_arm) and clip_poses.get(b_fore) and clip_poses.get(b_hand)):
                continue

            # Divide clip span into sub-spans if a side has multiple static sub-clips (e.g. gearshift after main clip)
            arm_sub_offs = local_statics.get(b_arm) or [c_start]
            side_spans = [
                (
                    c_start if si == 0 else arm_sub_offs[si] - 128,
                    arm_sub_offs[si + 1] - 128 if si + 1 < len(arm_sub_offs) else c_end,
                )
                for si in range(len(arm_sub_offs))
            ]

            other_arm_bn = "body_R_arm" if side == "L" else "body_L_arm"
            for s_lo, s_hi in side_spans:
                sub_poses = dict(clip_poses)
                for bn in (b_sh, b_arm, b_fore, b_hand, ik_bn):
                    shits = [o for o in local_statics.get(bn, ()) if s_lo <= o < s_hi]
                    if shits:
                        q, p = _read_static(shits[0])
                        sub_poses[bn] = (shits[0], q, p)

                off_arm, q_arm0, p_arm_loc = sub_poses[b_arm]
                off_fore, q_fore0, v_fore = sub_poses[b_fore]
                off_hand, q_hand0, v_hand = sub_poses[b_hand]

                # 1. Solve static pose first
                p_arm_w0, q_par0 = _parent_fk_before_arm(sub_poses, chain, {}, None)
                qn_arm, qn_fore, qn_hand, _, r_err0 = _solve_2bone_arm_ik(
                    p_arm_w0, q_par0, q_arm0, v_fore, q_fore0, v_hand, q_hand0, err_w, 1.0, side,
                )
                if off_arm >= c_start:
                    struct.pack_into("<4f", buf, off_arm, *qn_arm)
                if off_fore >= c_start:
                    struct.pack_into("<4f", buf, off_fore, *qn_fore)
                if off_hand >= c_start:
                    struct.pack_into("<4f", buf, off_hand, *qn_hand)
                stats["static_sides"] += 1
                stats["max_residual"] = max(stats["max_residual"], r_err0)

                # Shift ikgoal static pose once if it belongs to this clip
                ik_pose = sub_poses.get(ik_bn)
                tm_pose = sub_poses.get("translation_main")
                tm_q = tm_pose[1] if tm_pose else (1.0, 0.0, 0.0, 0.0)
                err_tm = _qrot(_qconj(tm_q), err_w)
                if ik_pose and c_start <= ik_pose[0] < c_end and (s_lo <= ik_pose[0] < s_hi or s_lo == c_start):
                    ik_p = ik_pose[2]
                    struct.pack_into("<3f", buf, ik_pose[0] + 16, ik_p[0] + err_tm[0], ik_p[1] + err_tm[1], ik_p[2] + err_tm[2])

                # 2. Gather matching animated tracks inside [s_lo, s_hi)
                a_arm_l = [t for t in anims.get(b_arm, ()) if s_lo <= t[0] < s_hi and t[1] == 1]
                a_fore_l = [t for t in anims.get(b_fore, ()) if s_lo <= t[0] < s_hi and t[1] == 1]
                a_hand_l = [t for t in anims.get(b_hand, ()) if s_lo <= t[0] < s_hi and t[1] == 1]
                a_sh_l = [t for t in anims.get(b_sh, ()) if s_lo <= t[0] < s_hi and t[1] == 1]
                a_ik_pos_l = [t for t in anims.get(ik_bn, ()) if s_lo <= t[0] < s_hi and t[1] == 0]
                other_a_l = [t for t in anims.get(other_arm_bn, ()) if s_lo <= t[0] < s_hi and t[1] == 1]

                # Also collect optional torso/head anim tracks in this clip for exact parent FK
                parent_anims: dict[str, tuple[int, int]] = {}
                for bn in chain[:-4]:
                    tr_l = [t for t in anims.get(bn, ()) if c_start <= t[0] < c_end and t[1] == 1]
                    if tr_l:
                        parent_anims[bn] = (tr_l[0][2], tr_l[0][3])

                for j, tr_arm in enumerate(a_arm_l):
                    nf = tr_arm[2]
                    tr_fore = a_fore_l[j] if j < len(a_fore_l) and a_fore_l[j][2] == nf else next((t for t in a_fore_l if t[2] == nf), None)
                    tr_hand = a_hand_l[j] if j < len(a_hand_l) and a_hand_l[j][2] == nf else next((t for t in a_hand_l if t[2] == nf), None)
                    if tr_fore is None or tr_hand is None:
                        continue
                    tr_sh = a_sh_l[j] if j < len(a_sh_l) and a_sh_l[j][2] == nf else next((t for t in a_sh_l if t[2] == nf), None)
                    tr_ik = a_ik_pos_l[j] if j < len(a_ik_pos_l) and a_ik_pos_l[j][2] == nf else next((t for t in a_ik_pos_l if t[2] == nf), None)

                    anim_map = dict(parent_anims)
                    if tr_sh is not None:
                        anim_map[b_sh] = (tr_sh[2], tr_sh[3])

                    # Compute original wrist positions across frames to distinguish one-handed gearshift clips
                    orig_wr_pos = []
                    for f in range(nf):
                        p_a, q_p = _parent_fk_before_arm(sub_poses, chain, anim_map, f)
                        qa = struct.unpack_from("<4f", buf, tr_arm[3] + f * 16)
                        qf = struct.unpack_from("<4f", buf, tr_fore[3] + f * 16)
                        qaw = _qmul(q_p, qa)
                        pe = _qrot(qaw, v_fore)
                        pw = _qrot(_qmul(qaw, qf), v_hand)
                        orig_wr_pos.append((p_a[0] + pe[0] + pw[0], p_a[1] + pe[1] + pw[1], p_a[2] + pe[2] + pw[2]))

                    max_excursion = max((math.dist(pw, orig_wr_pos[0]) for pw in orig_wr_pos), default=0.0)
                    is_one_handed_shift = (max_excursion > 0.14) and not any(t[2] == nf for t in other_a_l)

                    prev_qs = (qn_arm, qn_fore, qn_hand)
                    for f in range(nf):
                        if is_one_handed_shift:
                            ex = math.dist(orig_wr_pos[f], orig_wr_pos[0])
                            w_f = max(0.0, min(1.0, 1.0 - max(0.0, ex - 0.05) / 0.12))
                        else:
                            w_f = 1.0
                        p_a, q_p = _parent_fk_before_arm(sub_poses, chain, anim_map, f)
                        qa = struct.unpack_from("<4f", buf, tr_arm[3] + f * 16)
                        qf = struct.unpack_from("<4f", buf, tr_fore[3] + f * 16)
                        qh = struct.unpack_from("<4f", buf, tr_hand[3] + f * 16)
                        na, nfo, nh, _, r_err = _solve_2bone_arm_ik(
                            p_a, q_p, qa, v_fore, qf, v_hand, qh, err_w, w_f, side, prev_qs=prev_qs,
                        )
                        prev_qs = (na, nfo, nh)
                        struct.pack_into("<4f", buf, tr_arm[3] + f * 16, *na)
                        struct.pack_into("<4f", buf, tr_fore[3] + f * 16, *nfo)
                        struct.pack_into("<4f", buf, tr_hand[3] + f * 16, *nh)
                        if tr_ik is not None:
                            ix, iy, iz = struct.unpack_from("<3f", buf, tr_ik[3] + f * 12)
                            struct.pack_into(
                                "<3f", buf, tr_ik[3] + f * 12,
                                ix + w_f * err_tm[0], iy + w_f * err_tm[1], iz + w_f * err_tm[2],
                            )
                        stats["anim_frames"] += 1
                        stats["max_residual"] = max(stats["max_residual"], r_err)
                    stats["anim_tracks"] += 1

    out = bytes(buf)
    return (out, stats) if return_stats else out


def reposition_and_retarget_driver_bab(
    bab_bytes: bytes,
    delta_xyz: tuple[float, float, float],
    hand_err_l: tuple[float, float, float] | None = None,
    hand_err_r: tuple[float, float, float] | None = None,
    *,
    return_stats: bool = False,
):
    """Shift 8 driver root bones by `delta_xyz`, then solve analytical arm IK for exact L/R wheel grip."""
    cur, root_stats = reposition_driver_bab(bab_bytes, delta_xyz, return_stats=True)
    ik_stats = {"static_sides": 0, "anim_frames": 0}
    el = hand_err_l or (0.0, 0.0, 0.0)
    er = hand_err_r or (0.0, 0.0, 0.0)
    if (abs(el[0]) + abs(el[1]) + abs(el[2]) + abs(er[0]) + abs(er[1]) + abs(er[2])) >= 0.004:
        cur, ik_stats = retarget_driver_arms_bab(cur, el, er, return_stats=True)
    if return_stats:
        return cur, {**root_stats, "_arm_ik": ik_stats}
    return cur


def _clamp_delta(delta: tuple[float, float, float]):
    dx, dy, dz = (float(delta[0]), float(delta[1]), float(delta[2]))
    if not all(math.isfinite(v) for v in (dx, dy, dz)):
        return (0.0, 0.0, 0.0), True
    clamped = (abs(dx) > 1.5 or abs(dy) > 1.5 or abs(dz) > 2.5)
    dx = max(-1.5, min(1.5, dx))
    dy = max(-1.5, min(1.5, dy))
    dz = max(-2.5, min(2.5, dz))
    return (dx, dy, dz), clamped


def compute_driver_delta_from_bab(
    plan,
    bab_bytes: bytes | None,
    donor_eye_pos: tuple[float, float, float] | None = None,
    donor_vhf_pos: tuple[float, float, float] | None = None,
) -> tuple[tuple[float, float, float], dict]:
    """Compute optimal `(dx, dy, dz)` and L/R hand IK residuals aligning the donor `.bab` driver to AC."""
    fk = measure_driver_bab_fk(bab_bytes) if bab_bytes else None
    ac_knh = getattr(plan, "driver_knh_ams2", None) or {}
    eye_ams2 = getattr(plan, "eye_ams2", None)
    grips = getattr(plan, "steer_grips_ams2", None)
    diag: dict = {
        "method": "none",
        "before_head": fk.get("head_3pv") if fk else None,
        "before_hands": fk.get("hands_mid_1pv") if fk else None,
        "target_head": None,
        "target_hands": None,
        "target_hand_l": None,
        "target_hand_r": None,
        "after_head": None,
        "after_hands": None,
        "after_hands_rigid": None,
        "hand_err_l": (0.0, 0.0, 0.0),
        "hand_err_r": (0.0, 0.0, 0.0),
        "knh_head_valid": False,
        "knh_hands_valid": False,
        "clamped": False,
    }

    # 1. Validate KNH head & hands against actual AC geometry (eye_ams2 & 3D steering wheel grips)
    knh_head = tuple(float(v) for v in ac_knh["head"]) if ac_knh.get("head") else None
    knh_head_valid = bool(knh_head)
    if knh_head_valid and eye_ams2 is not None:
        # In AMS 2 (-Z front), head must not sit >8 cm ahead of eye nor >25 cm from eye
        if knh_head[2] < float(eye_ams2[2]) - 0.08 or math.dist(knh_head, eye_ams2) > 0.25:
            knh_head_valid = False
    diag["knh_head_valid"] = knh_head_valid

    hl = ac_knh.get("hand_l")
    hr = ac_knh.get("hand_r")
    knh_hands_valid = bool(hl and hr and abs(hl[1] - hr[1]) < 0.12 and abs(hl[2] - hr[2]) < 0.12)
    if knh_hands_valid and grips:
        kmid = (0.5 * (hl[0] + hr[0]), 0.5 * (hl[1] + hr[1]), 0.5 * (hl[2] + hr[2]))
        gmid = grips["mid"]
        # Wrists must sit behind the wheel rim (+0.01..+0.16 m Z in AMS 2), not piercing forward!
        if not (0.01 <= (kmid[2] - gmid[2]) <= 0.16 and abs(kmid[1] - gmid[1]) <= 0.12 and abs(kmid[0] - gmid[0]) <= 0.10):
            knh_hands_valid = False
    diag["knh_hands_valid"] = knh_hands_valid

    # 2. Resolve target head
    target_head = None
    head_src = "none"
    if knh_head_valid:
        target_head = knh_head
        head_src = "knh"
    elif eye_ams2 is not None:
        is_open_wheel_low = (getattr(plan, "drive_side", "") == "CENTER" and float(eye_ams2[1]) < 0.90)
        if is_open_wheel_low:
            target_head = (float(eye_ams2[0]), float(eye_ams2[1]) - 0.13, float(eye_ams2[2]) + 0.09)
        else:
            target_head = (float(eye_ams2[0]), float(eye_ams2[1]) - 0.05, float(eye_ams2[2]) + 0.04)
        head_src = "eye"
    diag["target_head"] = target_head

    # 3. Resolve target left/right wrists
    th_l = None
    th_r = None
    hands_src = "none"
    if knh_hands_valid:
        th_l = [float(hl[0]), float(hl[1]), float(hl[2])]
        th_r = [float(hr[0]), float(hr[1]), float(hr[2])]
        if grips:
            th_l[2] = max(th_l[2], float(grips["left"][2]) + 0.060)
            th_r[2] = max(th_r[2], float(grips["right"][2]) + 0.060)
        hands_src = "knh"
    elif grips:
        gl = grips["left"]
        gr = grips["right"]
        th_l = [float(gl[0]), float(gl[1]) - 0.020, float(gl[2]) + 0.080]
        th_r = [float(gr[0]), float(gr[1]) - 0.020, float(gr[2]) + 0.080]
        hands_src = "steer_grips"
    elif fk and getattr(plan, "steer_pivot_ac", None) is not None and fk.get("hand_l_1pv") and fk.get("hand_r_1pv"):
        steer_piv = plan.steer_pivot_ac
        sw_ams2 = G.ac_to_ams2_transform(steer_piv[3, :3], graphics_offset=getattr(plan, "graphics_offset", (0.0, 0.0, 0.0)))
        half_span = 0.5 * abs(fk["hand_l_1pv"][0] - fk["hand_r_1pv"][0])
        th_l = [float(sw_ams2[0]) + half_span, float(sw_ams2[1]) - 0.03, float(sw_ams2[2]) + 0.07]
        th_r = [float(sw_ams2[0]) - half_span, float(sw_ams2[1]) - 0.03, float(sw_ams2[2]) + 0.07]
        hands_src = "steer_pivot"

    # 4. Solve optimal 8-root delta + L/R arm IK residuals
    delta = (0.0, 0.0, 0.0)
    if fk and target_head is not None:
        dh = (target_head[0] - fk["head_3pv"][0], target_head[1] - fk["head_3pv"][1], target_head[2] - fk["head_3pv"][2])
        delta = dh
        diag["method"] = "knh_head" if head_src == "knh" else "eye_to_head_est"

        bh = fk.get("hands_mid_1pv")
        if th_l is not None and th_r is not None and bh is not None:
            th_mid = (0.5 * (th_l[0] + th_r[0]), 0.5 * (th_l[1] + th_r[1]), 0.5 * (th_l[2] + th_r[2]))
            diag["target_hands"] = tuple(round(v, 4) for v in th_mid)
            diag["target_hand_l"] = tuple(round(v, 4) for v in th_l)
            diag["target_hand_r"] = tuple(round(v, 4) for v in th_r)
            dhands = (th_mid[0] - bh[0], th_mid[1] - bh[1], th_mid[2] - bh[2])

            t_opt = 0.0
            if head_src == "knh" and hands_src == "knh" and math.dist(dh, dhands) <= 0.20:
                t_opt = 0.5
                diag["method"] = "knh_head_hands_blend"
            elif head_src == "eye" and hands_src == "steer_pivot" and math.dist(dh, dhands) <= 0.20:
                t_opt = 0.5
                diag["method"] = "eye_steer_blend"
            else:
                diag["method"] = f"{head_src}_head+{hands_src}_arm_ik"

            # Ensure shoulders shifted by `delta` keep both hands comfortably reachable for 2-bone IK
            arm_l0 = fk.get("arm_l_1pv")
            arm_r0 = fk.get("arm_r_1pv")
            l1 = float(fk.get("arm_l1", 0.268))
            l2 = float(fk.get("arm_l2", 0.238))
            if arm_l0 and arm_r0 and (l1 + l2) > 0.20:
                r_max = 0.94 * (l1 + l2)
                r_min = 0.52 * (l1 + l2)

                def _reach_penalty(t_val: float) -> float:
                    c = (dh[0] + t_val * (dhands[0] - dh[0]), dh[1] + t_val * (dhands[1] - dh[1]), dh[2] + t_val * (dhands[2] - dh[2]))
                    sl = (arm_l0[0] + c[0], arm_l0[1] + c[1], arm_l0[2] + c[2])
                    sr = (arm_r0[0] + c[0], arm_r0[1] + c[1], arm_r0[2] + c[2])
                    dl = math.dist(sl, th_l)
                    dr = math.dist(sr, th_r)
                    return max(0.0, dl - r_max, r_min - dl) + max(0.0, dr - r_max, r_min - dr)

                if _reach_penalty(t_opt) > 1e-4:
                    best_t = t_opt
                    best_pen = _reach_penalty(t_opt)
                    for step in range(51):
                        cand_t = step / 50.0
                        pen = _reach_penalty(cand_t)
                        if pen <= 1e-4:
                            best_t = cand_t
                            best_pen = 0.0
                            break
                        if pen < best_pen - 1e-5:
                            best_pen = pen
                            best_t = cand_t
                    t_opt = best_t

            delta = (
                dh[0] + t_opt * (dhands[0] - dh[0]),
                dh[1] + t_opt * (dhands[1] - dh[1]),
                dh[2] + t_opt * (dhands[2] - dh[2]),
            )
    elif donor_eye_pos is not None and eye_ams2 is not None:
        delta = (
            float(eye_ams2[0]) - float(donor_eye_pos[0]),
            float(eye_ams2[1]) - float(donor_eye_pos[1]),
            float(eye_ams2[2]) - float(donor_eye_pos[2]),
        )
        diag["method"] = "eye_fallback"
    elif donor_vhf_pos is not None and getattr(plan, "driver_pos_ams2", None) is not None:
        dp = plan.driver_pos_ams2
        delta = (float(dp[0]) - float(donor_vhf_pos[0]), float(dp[1]) - float(donor_vhf_pos[1]), float(dp[2]) - float(donor_vhf_pos[2]))
        diag["method"] = "vhf_fallback"

    delta, clamped = _clamp_delta(delta)
    diag["clamped"] = clamped
    diag["delta"] = tuple(round(v, 4) for v in delta)
    if fk:
        diag["after_head"] = tuple(round(fk["head_3pv"][i] + delta[i], 4) for i in range(3))
        if fk.get("hands_mid_1pv"):
            diag["after_hands_rigid"] = tuple(round(fk["hands_mid_1pv"][i] + delta[i], 4) for i in range(3))
            diag["after_hands"] = diag["after_hands_rigid"]
        if th_l is not None and th_r is not None and fk.get("hand_l_1pv") and fk.get("hand_r_1pv"):
            hl_r = tuple(fk["hand_l_1pv"][i] + delta[i] for i in range(3))
            hr_r = tuple(fk["hand_r_1pv"][i] + delta[i] for i in range(3))
            el_out = tuple(round(th_l[i] - hl_r[i], 4) for i in range(3))
            er_out = tuple(round(th_r[i] - hr_r[i], 4) for i in range(3))
            diag["hand_err_l"] = el_out
            diag["hand_err_r"] = er_out
            if (max(abs(v) for v in el_out) >= 0.004) or (max(abs(v) for v in er_out) >= 0.004):
                diag["after_hands"] = diag["target_hands"]
    return delta, diag
