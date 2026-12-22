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
    """Compute optimal `(dx, dy, dz)` in AMS 2 space aligning the donor `.bab` driver to AC."""
    fk = measure_driver_bab_fk(bab_bytes) if bab_bytes else None
    ac_knh = getattr(plan, "driver_knh_ams2", None) or {}
    eye_ams2 = getattr(plan, "eye_ams2", None)
    diag: dict = {
        "method": "none",
        "before_head": fk.get("head_3pv") if fk else None,
        "before_hands": fk.get("hands_mid_1pv") if fk else None,
        "target_head": None,
        "target_hands": None,
        "after_head": None,
        "after_hands": None,
        "clamped": False,
    }

    delta = (0.0, 0.0, 0.0)
    if fk and ac_knh.get("head"):
        th = tuple(float(v) for v in ac_knh["head"])
        diag["target_head"] = th
        dh = (th[0] - fk["head_3pv"][0], th[1] - fk["head_3pv"][1], th[2] - fk["head_3pv"][2])
        hl = ac_knh.get("hand_l")
        hr = ac_knh.get("hand_r")
        bh = fk.get("hands_mid_1pv")
        if hl and hr and bh and abs(hl[1] - hr[1]) < 0.12 and abs(hl[2] - hr[2]) < 0.12:
            ac_hands = (0.5 * (hl[0] + hr[0]), 0.5 * (hl[1] + hr[1]), 0.5 * (hl[2] + hr[2]))
            diag["target_hands"] = ac_hands
            dhands = (ac_hands[0] - bh[0], ac_hands[1] - bh[1], ac_hands[2] - bh[2])
            if math.dist(dh, dhands) <= 0.20:
                delta = (0.5 * (dh[0] + dhands[0]), 0.5 * (dh[1] + dhands[1]), 0.5 * (dh[2] + dhands[2]))
                diag["method"] = "knh_head_hands_blend"
            else:
                delta = dh
                diag["method"] = "knh_head"
        else:
            delta = dh
            diag["method"] = "knh_head"
    elif fk and eye_ams2 is not None:
        is_open_wheel_low = (getattr(plan, "drive_side", "") == "CENTER" and float(eye_ams2[1]) < 0.90)
        if is_open_wheel_low:
            th = (float(eye_ams2[0]), float(eye_ams2[1]) - 0.13, float(eye_ams2[2]) + 0.09)
        else:
            th = (float(eye_ams2[0]), float(eye_ams2[1]) - 0.05, float(eye_ams2[2]) + 0.04)
        diag["target_head"] = th
        dh = (th[0] - fk["head_3pv"][0], th[1] - fk["head_3pv"][1], th[2] - fk["head_3pv"][2])
        steer_piv = getattr(plan, "steer_pivot_ac", None)
        bh = fk.get("hands_mid_1pv")
        if steer_piv is not None and bh is not None:
            # steer_pivot_ac is already shifted by kn5.y_offset_applied; pass y_offset=0.0
            sw_ams2 = G.ac_to_ams2_transform(steer_piv[3, :3], graphics_offset=getattr(plan, "graphics_offset", (0.0, 0.0, 0.0)))
            ac_hands_est = (float(sw_ams2[0]), float(sw_ams2[1]) - 0.03, float(sw_ams2[2]) + 0.07)
            diag["target_hands"] = ac_hands_est
            dhands = (ac_hands_est[0] - bh[0], ac_hands_est[1] - bh[1], ac_hands_est[2] - bh[2])
            if math.dist(dh, dhands) <= 0.20:
                delta = (0.5 * (dh[0] + dhands[0]), 0.5 * (dh[1] + dhands[1]), 0.5 * (dh[2] + dhands[2]))
                diag["method"] = "eye_steer_blend"
            else:
                delta = dh
                diag["method"] = "eye_to_head_est"
        else:
            delta = dh
            diag["method"] = "eye_to_head_est"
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
            diag["after_hands"] = tuple(round(fk["hands_mid_1pv"][i] + delta[i], 4) for i in range(3))
    return delta, diag
