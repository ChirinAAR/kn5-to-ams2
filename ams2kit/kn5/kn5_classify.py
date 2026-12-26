"""4-tier semantic classifier for Assetto Corsa `.kn5` scene trees -> Automobilista 2 vehicle roles.

Classification priority:
  1. Explicit user overrides (`overrides['nodes']`, `overrides['materials']`, `overrides['lights']`)
  2. AC `data/*.ini` metadata (`lights.ini`, `analog_instruments.ini`, `tyres.ini`, `suspensions.ini`)
  3. Standard AC hierarchy (`WHEEL_*`, `DISC_*`, `SUSP_*`, `COCKPIT_HR/LR`, `STEER_HR/LR`, `ARROW_*`, `WIPER*`)
  4. Kunos shader + naming + 3D spatial heuristics (front/rear Z, left/right X, dominant colour)

Also extracts vehicle dimensions (wheelbase, front/rear tracks, wheel centres, tyre sizes, LHD/RHD,
steering pivot matrix, and estimated cockpit camera eye position) in AMS 2 game space.
"""
from dataclasses import dataclass, field
import math
import re

import numpy as np

from .kn5_read import Kn5File, Kn5Material, Kn5Node

CORNER_TOKENS = {
    "LF": "FL", "FL": "FL",
    "RF": "FR", "FR": "FR",
    "LR": "RL", "RL": "RL",
    "RR": "RR",
}

SKIP_NODE_PATTERNS = (
    "FLYCAM", "COLLIDER", "SHADOW_CATCHER", "AC_CREW", "DRIVER_HEAD", "DRIVER:", "GEO_DRIVER",
    "SEATBELT_OFF", "CINTURE_OFF", "DAMAGE_GLASS", "AC_PIT", "FLAME", "EXHAUST_FLAME",
)


@dataclass
class MeshAssignment:
    node_idx: int
    node_name: str
    mat_id: int
    mat_name: str
    shader: str
    role: str            # BODY, BONNET, REARWING, WINDOWS, LIGHTS, WHEEL_FL..RR, WHEEL_BLUR_FL..RR,
                         # DISC_FL..RR, CALIPER_FL..RR, TYRE_FL..RR, INTERIOR_CPIT, INTERIOR_LODA,
                         # STEERINGWHEEL_CPIT, STEERINGWHEEL_LODA, DISPLAY_CPIT, NEEDLE_*_CPIT, WIPER, SKIP
    light_kind: str = ""  # HEADLIGHT_L/R, DRL_L/R, TAIL_L/R, BRAKE_L/R, BRAKE_C, REVERSE_L/R, RAIN, INDICATOR_L/R
    corner: str = ""      # FL, FR, RL, RR
    ams2_shader: str = "vehicles_basic"
    verts: int = 0
    tris: int = 0
    centroid_ac: tuple = (0.0, 0.0, 0.0)


@dataclass
class ClassificationPlan:
    assignments: list          # [MeshAssignment]
    by_role: dict              # role -> [MeshAssignment]
    material_shaders: dict     # mat_id -> ams2 shader key
    wheel_centres_ac: dict     # FL/FR/RL/RR -> (x, y, z) in AC space
    wheel_centres_ams2: dict   # FL/FR/RL/RR -> (x, y, z) in AMS 2 space
    tyre_dims: dict            # FL/FR/RL/RR -> {width_m, diameter_m, rim_diameter_in, size_str}
    wheel_quats_ams2: dict = field(default_factory=dict)  # FL/FR/RL/RR -> (x, y, z, w) AC static camber/toe pose in AMS 2 space
    steer_pivot_ac: np.ndarray | None = None   # 4x4 AC world matrix
    needle_pivots_ac: dict = field(default_factory=dict)  # role -> 4x4 AC world matrix
    drive_side: str = "LHD"    # LHD | RHD | CENTER
    eye_ams2: tuple = (0.34, 1.02, 0.05)
    dimensions: dict = field(default_factory=dict)  # wheelbase_m, track_front_m, track_rear_m, etc.
    ac_specs: dict = field(default_factory=dict)
    ground_y_offset: float = 0.0
    shared_light_mats: set = field(default_factory=set)  # mat_ids used by both LIGHTS and non-light meshes
    red_light_mats: set = field(default_factory=set)     # mat_ids needing a red-glowing variant for rear BRAKE/TAIL/RAIN
    display_bg_overrides: dict = field(default_factory=dict)  # lcd node_idx -> best background mat_id from coplanar stack
    mirror_nodes: set = field(default_factory=set)            # node_idxs of dedicated mirror/rear-cam quads (e.g. MIRRORFT)
    mirror_slots: dict = field(default_factory=dict)          # node_idx -> 'MIRROR_L'|'MIRROR_C'|'MIRROR_R'
    primary_display_nodes: set = field(default_factory=set)   # node_idxs of primary Motec/LCD screens
    secondary_display_nodes: set = field(default_factory=set) # node_idxs of secondary dash/console screens
    hud_candidates: list = field(default_factory=list)        # UI list of candidate HUD/mirror nodes
    graphics_offset: tuple = (0.0, 0.0, 0.0)                  # AC car.ini GRAPHICS_OFFSET
    driver_pos_ams2: tuple | None = None                      # driver3d.ini / STEER_HR derived driver root in AMS 2 space
    driver_knh_ams2: dict = field(default_factory=dict)       # driver_base_pos.knh bones in AMS 2 space (head, hips, hand_l/r, ...)
    steer_grips_ams2: dict | None = None                      # 3D steering wheel L/R grip bounds in AMS 2 space
    display_z_nudges: dict = field(default_factory=dict)      # node_idx -> extra +normal offset (m) to prevent Z-fighting
    warnings: list = field(default_factory=list)

    def summary(self) -> dict:
        role_stats = {}
        for role, items in sorted(self.by_role.items()):
            role_stats[role] = {
                "meshes": len(items),
                "verts": sum(a.verts for a in items),
                "tris": sum(a.tris for a in items),
                "sample_nodes": [a.node_name for a in items[:5]],
            }
        lights = {}
        for a in self.by_role.get("LIGHTS", []):
            k = a.light_kind or "UNLIT_HOUSING"
            lights.setdefault(k, []).append(a.node_name)
        mats = {}
        for a in self.assignments:
            if a.mat_id not in mats:
                mats[a.mat_id] = {
                    "id": a.mat_id, "name": a.mat_name, "ac_shader": a.shader,
                    "ams2_shader": self.material_shaders.get(a.mat_id, "vehicles_basic"),
                    "roles": set(), "lights": set(), "tris": 0,
                }
            mats[a.mat_id]["roles"].add(a.role)
            if a.light_kind:
                mats[a.mat_id]["lights"].add(a.light_kind)
            mats[a.mat_id]["tris"] += a.tris
        mat_list = [
            {**v, "roles": sorted(v["roles"]), "lights": sorted(v["lights"])}
            for _, v in sorted(mats.items())
        ]
        return {
            "drive_side": self.drive_side,
            "ground_y_offset": round(self.ground_y_offset, 4),
            "dimensions": self.dimensions,
            "wheel_centres_ams2": {k: [round(x, 4) for x in v] for k, v in self.wheel_centres_ams2.items()},
            "tyre_dims": self.tyre_dims,
            "eye_ams2": [round(x, 4) for x in self.eye_ams2],
            "driver_pos_ams2": [round(x, 4) for x in self.driver_pos_ams2] if self.driver_pos_ams2 else None,
            "graphics_offset": [round(x, 4) for x in self.graphics_offset],
            "roles": role_stats,
            "lights": lights,
            "materials": mat_list,
            "hud_candidates": list(self.hud_candidates),
            "ac_specs": self.ac_specs,
            "warnings": self.warnings,
        }


def _detect_corner_from_names(names) -> str:
    for nm in names:
        u = nm.upper()
        for tok in re.split(r"[^A-Z0-9]+", u):
            if tok in CORNER_TOKENS:
                return CORNER_TOKENS[tok]
        for k, v in (("WHEEL_LF", "FL"), ("WHEEL_RF", "FR"), ("WHEEL_LR", "RL"), ("WHEEL_RR", "RR"),
                     ("HUB_LF", "FL"), ("HUB_RF", "FR"), ("HUB_LR", "RL"), ("HUB_RR", "RR"),
                     ("SUSP_LF", "FL"), ("SUSP_RF", "FR"), ("SUSP_LR", "RL"), ("SUSP_RR", "RR"),
                     ("DISC_LF", "FL"), ("DISC_RF", "FR"), ("DISC_LR", "RL"), ("DISC_RR", "RR")):
            if k in u:
                return v
    return ""


def _corner_from_pos_ac(cx: float, cz: float) -> str:
    if cz >= 0:
        return "FL" if cx >= 0 else "FR"
    return "RL" if cx >= 0 else "RR"


def _is_paint(name: str, mat: Kn5Material) -> bool:
    sh = mat.shader.lower()
    if "damage_dirt" in sh:
        return True
    mn = mat.name.lower()
    td = (mat.tex("txDiffuse") or "").lower()
    s = mn + " " + td
    if any(b in mn for b in ("plastic", "rubber", "chrome", "glass", "carbon", "interior", "rim", "caliper", "disc")):
        return False
    toks = set(re.split(r"[^a-z0-9]+", mn))
    if "paint" in toks or "carpaint" in toks or "livery" in toks or "skin" in toks:
        return True
    if any(k in s for k in ("carpaint", "car_paint", "ext_skin", "skin_00", "skin_colour", "body_paint", "livery", "ext_body", "paint.dds")):
        if not any(b in s for b in ("plastic", "rubber", "chrome", "glass", "carbon", "interior", "rim")):
            return True
    return False


def _is_carbon(name: str, mat: Kn5Material) -> bool:
    if _is_paint(name, mat):
        return False
    # Prefer material/node/diffuse naming; only check txDetail if material itself isn't paint/plastic/etc.
    s = (name + " " + mat.name + " " + (mat.tex("txDiffuse") or "")).lower()
    if "carbon" in s or "cf_" in s or "_cf" in s:
        return True
    tdet = (mat.tex("txDetail") or "").lower()
    if "carbon" in tdet and not any(k in mat.name.lower() for k in ("paint", "body", "skin", "livery")):
        return True
    return False


def _is_glass(name: str, mat: Kn5Material) -> bool:
    sh = mat.shader.lower()
    if sh in ("kswindscreen", "ksbrokenglass"):
        return True
    mn = mat.name.lower()
    if any(b in mn for b in ("frame", "trim", "seal", "rubber", "banner", "sticker", "decal", "wiper")):
        return False
    s = (name + " " + mn).lower()
    if mat.blend_mode == 1 and any(k in s for k in ("glass", "window", "windscreen", "windshield", "lens", "plexiglass", "visor")):
        return True
    if any(k in s for k in ("windscreen", "windshield", "glass_out", "glass_in", "front_glass", "rear_glass", "side_glass", "sideglass", "lightglass", "headlight_glass", "taillight_glass")):
        return True
    if mn in ("glass", "ext_glass", "int_glass", "ext_windows", "int_windows", "windows"):
        return True
    return False


def _is_mirror_glass(mat: Kn5Material) -> bool:
    """True when `mat` is a live rearview / side-mirror reflective glass surface (not a mirror housing)."""
    mn = mat.name.lower()
    td = (mat.tex("txDiffuse") or "").lower()
    if any(b in mn for b in ("housing", "case", "cap", "frame", "cover", "arm", "stalk", "body", "paint", "carbon", "plastic", "trim")):
        return False
    if "mirror" in mn:
        return True
    if td.startswith("mirror.") or td.endswith("_mirror.dds") or td == "mirror.dds":
        return True
    return False


def _is_ext_plastic(mat: Kn5Material) -> bool:
    """True for unpainted exterior matte/satin plastic trims (diffuser, splitter, louvers, vents, wing mounts)."""
    if _is_paint(mat.name, mat) or _is_carbon(mat.name, mat) or _is_glass(mat.name, mat) or _is_mirror_glass(mat):
        return False
    sh = mat.shader.lower()
    if mat.alpha_tested or mat.blend_mode != 0 or sh.endswith("_at") or "_at_" in sh or sh in ("ksperpixelat", "ksperpixelalpha"):
        return False
    mn = mat.name.lower()
    if mn in ("black", "matte", "matt", "dark_plastic", "ext_plastic", "ext_black", "ext_trim"):
        return True
    return any(k in mn for k in (
        "plastic", "black_matt", "black_mat", "matte_black", "matt_black",
        "trim", "rubber", "splitter", "diffuser", "louvre", "louver", "vent", "intake", "skirt", "aero",
    ))


def _is_alcantara(mat: Kn5Material) -> bool:
    """True for interior alcantara, suede, or microfiber trim."""
    if _is_glass(mat.name, mat) or _is_mirror_glass(mat) or mat.alpha_tested or mat.blend_mode != 0:
        return False
    s = (mat.name + " " + (mat.tex("txDiffuse") or "") + " " + (mat.tex("txDetail") or "")).lower()
    return any(k in s for k in ("alcantara", "alcnt", "suede", "microfiber"))


def _is_chrome(mat: Kn5Material) -> bool:
    """True for bare chrome, stainless exhausts, polished aluminum, or bright reflective metallic trim."""
    if _is_paint(mat.name, mat) or _is_carbon(mat.name, mat) or _is_glass(mat.name, mat) or _is_mirror_glass(mat):
        return False
    sh = mat.shader.lower()
    if mat.alpha_tested or mat.blend_mode != 0 or sh.endswith("_at") or "_at_" in sh:
        return False
    mn = mat.name.lower()
    if any(b in mn for b in ("plastic", "rubber", "matte", "matt", "alcantara", "leather", "fabric")):
        return False
    if mat.prop1("fresnelC", 0.08) >= 0.72:
        return True
    return any(k in mn for k in (
        "chrome", "crom", "polished_alu", "polished_metal", "stainless",
        "nickel", "exhaust", "muffler", "tailpipe", "manifold", "heatshield",
    ))


def _is_int_plastic(mat: Kn5Material, role: str) -> bool:
    """True for satin cockpit plastics, vinyls, leather, dashboards, seats, and rollcage padding."""
    if role not in ("INTERIOR_CPIT", "INTERIOR_LODA", "STEERINGWHEEL_CPIT", "STEERINGWHEEL_LODA"):
        return False
    if _is_glass(mat.name, mat) or _is_mirror_glass(mat) or _is_carbon(mat.name, mat) or _is_alcantara(mat) or _is_chrome(mat):
        return False
    sh = mat.shader.lower()
    if mat.alpha_tested or mat.blend_mode != 0 or sh.endswith("_at") or "_at_" in sh or sh in ("ksperpixelat", "ksperpixelalpha"):
        return False
    mn = mat.name.lower()
    if any(k in mn for k in ("metal", "alu", "steel", "iron", "screw", "bolt", "rivet", "buckle", "display", "screen", "lcd", "led", "gauge", "dial", "needle")):
        return False
    return any(k in mn for k in (
        "plastic", "dash", "trim", "rubber", "seal", "vinyl", "leather", "pleather",
        "seat", "console", "rollcage", "cage", "steering", "sw_", "paddle", "switch",
        "button", "knob", "grill", "vent", "carpet", "mat_", "fabric", "cloth", "door", "belt", "net",
    ))


def _classify_light(node_name: str, anc_names: list, mat: Kn5Material, centroid_ac: tuple, ac_lights: dict, ac_data: dict = None):
    """Return light_kind string or '' if not a light."""
    cx, cy, cz = centroid_ac
    all_names = [node_name] + anc_names
    lower_names = [n.lower() for n in all_names]
    mat_l = mat.name.lower()

    # 1. Exact lights.ini + CSP [EMISSIVE_*] lookup (mesh, ancestor, or material)
    ini_role = ""
    ini_hit_name = ""
    for ln in lower_names + [mat_l]:
        if ln in ac_lights:
            ini_role = ac_lights[ln]
            ini_hit_name = ln
            break

    light_entries = (ac_data or {}).get("light_entries") or []
    combined_brake = set((ac_data or {}).get("combined_brake_lights") or ())
    entry_is_light = False
    entry_is_brake = False
    for ent in light_entries:
        if ent.get("name_lower") in lower_names or ent.get("name_lower") == mat_l:
            if ent.get("is_light"):
                entry_is_light = True
            if ent.get("is_brake"):
                entry_is_brake = True

    sh = mat.shader.lower()
    em = mat.prop3("ksEmissive", (0.0, 0.0, 0.0))
    has_em = ("emissive" in sh) or (mat.tex("txEmissive") is not None) or (max(em) > 0.15)
    joined = " ".join(all_names + [mat.name]).upper()

    # Never misclassify exhaust flame/glow nodes or painted/trim covers as exterior vehicle lights.
    if not ini_role:
        if any(k in joined for k in ("EXHAUST", "BACKFIRE", "MUFFLER", "TAILPIPE")):
            return ""
        if not has_em and (
            _is_paint(node_name, mat)
            or any(k in joined for k in ("COVER", "BEZEL", "SURROUND", "FRAME", "TRIM", "HOUSING"))
        ):
            return ""

    is_light_named = any(k in joined for k in (
        "HEADLIGHT", "FRONT_LIGHT", "REAR_LIGHT", "TAILLIGHT", "TAIL_LIGHT", "BRAKE_LIGHT",
        "REVERSE_LIGHT", "RAIN_LIGHT", "LIGHTS_DAY", "LIGHTS_ENDUR", "LIGHTS_ENDR", "LOWBEAM", "HIGHBEAM",
        "LEFT_BEAM", "RIGHT_BEAM", "LOW_BEAM", "HIGH_BEAM",
        "LIGHT_00", "EXT_LIGHT", "EXT_EMISSIVE", "DRL", "BLINKER", "INDICATOR", "LED_LIGHT",
    ))

    # Skip outer transparent lens glass unless explicitly listed in lights.ini / CSP emissives
    if _is_glass(node_name, mat) and not ini_role and not ("EMISSIVE" in joined or "LED" in joined or "DRL" in joined):
        return ""

    if not ini_role and not has_em and not is_light_named:
        return ""

    # Determine specific lamp function
    side = "L" if cx >= 0 else "R"
    if ini_hit_name in combined_brake or (entry_is_light and entry_is_brake):
        if cz < 0.0:
            return f"BRAKE_TAIL_{side}"
        return f"HEADLIGHT_{side}"
    if ini_role == "BRAKE" or "BRAKE" in joined or "STOP" in joined:
        if abs(cx) < 0.28 and ("CENT" in joined or "THIRD" in joined or "3RD" in joined or cy > 0.85):
            return "BRAKE_C"
        return f"BRAKE_{side}"
    if ini_role == "REVERSE" or "REVERSE" in joined or "REV_LIGHT" in joined or "BACKUP" in joined:
        return f"REVERSE_{side}"
    if ini_role == "RAIN" or "RAIN_LIGHT" in joined or "RAINLIGHT" in joined or "REAR_RAIN" in joined or "FOG_R" in joined:
        return "RAIN"
    if ini_role == "INDICATOR" or "INDICATOR" in joined or "BLINKER" in joined or "TURN_" in joined:
        return f"INDICATOR_{side}"
    if "DRL" in joined or "LIGHTS_DAY" in joined or "DAYLIGHT" in joined or "POSITION" in joined:
        return f"DRL_{side}" if cz >= 0 else f"TAIL_{side}"
    # For [LIGHT_*] / [EMISSIVE_LIGHT_*], classify front vs rear strictly by Z centroid sign!
    if entry_is_light or ini_role in ("HEADLIGHT", "TAIL", "LIGHT"):
        if cz < 0.0:
            if abs(cx) < 0.22 and cy < 0.60 and "RAIN" in joined:
                return "RAIN"
            return f"TAIL_{side}"
        return f"HEADLIGHT_{side}"

    # Fallback by Z position (AC +Z = front, -Z = rear)
    if cz > 0.45:
        return f"HEADLIGHT_{side}"
    if cz < -0.45:
        if abs(cx) < 0.22 and cy < 0.60:
            return "RAIN"
        return f"TAIL_{side}"
    return ""


def _gauge_kind(names) -> str:
    u = " ".join(names).upper()
    if any(k in u for k in ("RPM", "TACH", "REV", "GIRI")):
        return "TACH"
    if any(k in u for k in ("SPEED", "KMH", "MPH")):
        return "SPEED"
    if "BOOST" in u or "TURBO" in u:
        return "BOOST"
    if any(k in u for k in ("FUELP", "FUEL_P", "FUEL_PRESS", "PRESS_BENZ")):
        return "FUELP"
    if "FUEL" in u or "BENZ" in u:
        return "FUEL"
    if any(k in u for k in ("OILP", "OIL_P", "OIL_PRESS", "OILPRESS", "PRESS_OLIO", "DRUCK")):
        return "OILP"
    if "OIL" in u or "OLIO" in u:
        return "OILT"
    if any(k in u for k in ("WATER", "COOLANT", "ACQUA", "TEMP")):
        return "WATER"
    return "AUX"


_RPM_LED_NAME_RE = re.compile(
    r"^(?:RPM_?LED|LED_?RPM|SHIFT_?LED|REV_?LED|LRPM|RPM_SERIE|RPM_SERIES|FT_RPM_BAR(?:_SHIFT)?|"
    r"LED_[LR]|LED[LR]|LED_TURBO|FUEL_LED|WATER_LED|RPM|LED|TAG)(?:_?\d+(?:\.\d+)?|\.\d+)?$",
    re.I,
)
_RPM_LED_PREFIX_RE = re.compile(
    r"^(?:RPM_?LED|LED_?RPM|SHIFT_?LED|REV_?LED|LRPM|FT_RPM_BAR|LED_[LR]|led[lr]|FUEL_LED|WATER_LED|LED_TURBO)",
    re.I,
)
_EXPLICIT_RPM_LED_RE = re.compile(
    r"^(?:RPM_?LED|LED_?RPM|SHIFT_?LED|REV_?LED|LRPM|FT_RPM_BAR)",
    re.I,
)
_WARN_LED_NAME_RE = re.compile(
    r"^(?:RPM_?LED_LIMITER|LED_LIMIT\w*|PIT_LIMIT\w*|LIMITER_LED\w*|LED_SLIP\w*|LED_INDICATOR\w*|"
    r"LED_TC\w*|LED_ABS\w*|LED_ON|LED_STD\w*|LED_LIGHT\w*|SHIFT_UP\w*|WARN_LED\w*|INT_LED_?\d+|"
    r"IND_DELTA|IND_FUEL|LED_REGULAGEM\w*)$",
    re.I,
)
_INVISIBLE_ANCHOR_MATS = {
    "TRANSPARENTE", "TRANSPARENT", "INVISIBLE", "NULL", "EMPTY", "DUMMY", "NONE",
}


def classify_display_node(kn5: Kn5File, node_or_idx, ac_data: dict = None) -> str:
    """Classify a KN5 mesh node into `'LCD'`, `'RPM_LED'`, `'WARN_LED'`, or `''`.

    Uses `ac_data['digital']` (when `digital_instruments.ini` / `data.acd` is present) plus node /
    direct-parent / material heuristics while rejecting exterior lights, flag/spotter boards,
    invisible text-anchor quads, ancestor false positives, overlays, and housings.
    """
    if isinstance(node_or_idx, int):
        if node_or_idx < 0 or node_or_idx >= len(kn5.nodes):
            return ""
        node = kn5.nodes[node_or_idx]
    else:
        node = node_or_idx
    if node.num_tris == 0 or node.pos is None:
        return ""
    mat = kn5.materials[node.mat_id] if (0 <= node.mat_id < len(kn5.materials)) else None
    mat_up = mat.name.upper() if mat is not None else ""
    sh_lw = mat.shader.lower() if mat is not None else ""
    tx_d = (mat.tex("txDiffuse") or "").upper() if mat is not None else ""
    tx_e = (mat.tex("txEmissive") or mat.tex("txGlow") or "").upper() if mat is not None else ""

    node_up = node.name.upper()
    # Direct dummy parent (for name heuristics) + up to 3 dummy ancestors (for INI display_parents/LED matching)
    par = kn5.nodes[node.parent] if (node.parent is not None and 0 <= node.parent < len(kn5.nodes)) else None
    par_up = par.name.upper() if (par is not None and par.num_tris == 0 and len(par.children) <= 3) else ""
    near_anc_lowers = []
    cur_p = node.parent
    for _ in range(3):
        if cur_p is None or not (0 <= cur_p < len(kn5.nodes)):
            break
        pn = kn5.nodes[cur_p]
        pu = pn.name.upper()
        if pu in ("COCKPIT_HR", "COCKPIT_LR", "STEER_HR", "STEER_LR", "MAIN BODY", "ROOT") or pu.startswith("FBX:"):
            break
        if pn.num_tris == 0:
            near_anc_lowers.append(pn.name.lower())
        cur_p = pn.parent
    local_joined = f"{node_up} {par_up} {mat_up}".strip()

    # Reject invisible AC digital_instruments text-anchor quads (e.g. Ginetta `GEAR`, `RPM` with `TRANSPARENTE`),
    # interior rear-view camera screens (`MIRRORFT`, `CMIRROR`), and FIA flag / spotter / number panels (`DISPLAY_FLAGS`)
    if mat_up in _INVISIBLE_ANCHOR_MATS:
        return ""
    if node_up.startswith(("MIRROR", "CMIRROR", "LMIRROR", "RMIRROR", "REARCAM", "REAR_CAM")):
        return ""
    if any(f in node_up or f in mat_up or f in par_up for f in (
        "DISPLAY_FLAG", "INT_FLAG", "_FLAGS", "FLAG_PANEL", "LUMIRANK", "SPOTTER", "RACE_NUM", "LED_NUM",
    )):
        return ""

    # Reject exterior lamp/body parts & mirrors/glass/analog-dial/non-display structural materials immediately
    if any(b in node_up or b in mat_up for b in (
        "EXT_", "HEADLIGHT", "TAILLIGHT", "REAR_LIGHT", "FRONT_LIGHT", "BRAKE_LIGHT", "REVERSE_LIGHT",
        "RAIN_LIGHT", "DRL", "BLINKER", "POS_LED", "MIRROR", "GLASS", "VETRO", "WINDOW", "WINDSCREEN", "WINDSHIELD",
        "DIALS", "GAUGE", "TACHO", "SPEEDO",
        "CARBON", "ALCANTARA", "LEATHER", "SUEDE", "BELT", "SEAT", "CAGE", "DOOR", "FLOOR", "ROOF",
        "OVERLAY", "FUNDODATELA", "FUNDOTELA",
    )):
        if not any(ok in node_up for ok in ("RPM_LED", "RPMLED", "SHIFT_LED", "SHIFTLED", "LED_SLIP", "LED_LIMIT", "LRPM")):
            return ""
    has_explicit_lcd_tex = any(k in tx_d or k in tx_e for k in ("FT700", "SWDIPLAY", "SWDISPLAY", "MOTEC", "LCD", "DISPLAY"))
    if ("GLASS" in mat_up or "MIRROR" in mat_up or "OVERLAY" in mat_up or (
        sh_lw in ("kswindscreen", "ksperpixelat")
        and "LCD" not in mat_up and "DISPLAY" not in mat_up and "MOTEC" not in mat_up and "MOTEC" not in node_up
        and not has_explicit_lcd_tex
    )):
        if not any(ok in node_up for ok in ("RPM_LED", "RPMLED", "TELA", "SWDISPLAY", "FT_RPM_BAR", "LRPM")):
            # Allow `tela` (`Material #51`, ksPerPixelAT) ONLY if explicitly display-named quad without overlay
            if "OVERLAY" in node_up or "OVERLAY" in mat_up or "OVERLAY" in tx_d or not (
                node_up in ("TELA", "SWDISPLAY", "DISPLAY", "DASH", "LCD") and node.num_tris <= 8
            ):
                return ""

    # World-space extent guard
    pos = np.asarray(node.pos, dtype=np.float64)
    wp = kn5.world_positions(node) if hasattr(kn5, "world_positions") else pos
    ext = (wp.max(axis=0) - wp.min(axis=0)) if len(wp) else np.zeros(3)
    ext_sorted = sorted(float(v) for v in ext)
    min_ext, max_ext = ext_sorted[0], ext_sorted[2]

    # 1. Explicit INI mappings from `digital_instruments.ini` / `analog_instruments.ini`
    dig = (ac_data or {}).get("digital") or {}
    name_l = node.name.lower()
    par_l = par.name.lower() if par is not None else ""
    rpm_led_names = {x["name"].lower() for x in dig.get("rpm_leds", []) if isinstance(x, dict) and x.get("name")}
    rpm_serie_names = {n.lower() for s in dig.get("rpm_series", []) for n in s.get("names", [])}
    warn_names = {x.lower() for x in dig.get("warn_leds", [])}
    for s in (ac_data or {}).get("analog_led_series", []):
        pref = s.get("prefix", "")
        for i in range(int(s.get("start_idx", 0)), int(s.get("end_idx", -1)) + 1):
            rpm_serie_names.add(f"{pref}{i}".lower())
    graph_pars = {x.lower() for x in dig.get("rpm_graph_parents", [])}
    disp_pars = {x.lower() for x in dig.get("display_parents", [])}
    kers_led_names = {x.lower() for x in dig.get("kers_leds", [])}

    if name_l in warn_names or par_l in warn_names:
        return "WARN_LED"
    if name_l in rpm_led_names or par_l in rpm_led_names or name_l in rpm_serie_names or par_l in rpm_serie_names:
        if node.num_tris <= 220 and max_ext < 0.30:
            return "RPM_LED"
    if name_l in graph_pars or par_l in graph_pars:
        return "RPM_LED"
    if name_l in kers_led_names or par_l in kers_led_names:
        return ""

    # 2. Warning / Limiter / Slip / Shift-Up / Status LEDs
    if any(k in node_up for k in ("LIMITER", "LED_LIMIT", "LED_SLIP", "LED_INDICATOR", "SHIFT_UP", "LED_ON", "LED_STD", "IND_DELTA", "IND_FUEL", "GEAR_IND", "WARN_LED")):
        if max_ext < 0.25:
            return "WARN_LED"
    if re.match(r"^INT_LED_?\d+$", node_up) or re.match(r"^LED_LIGHT\w*$", node_up):
        if max_ext < 0.08:
            return "WARN_LED"

    # 3. Progressive RPM Shift LEDs / Bars (allow up to 192 tris for molded 3D LED domes like Ginetta RPMLED_0..4)
    if _WARN_LED_NAME_RE.match(node.name):
        # Ignore big wheel-rotary button clusters (`LED_REGULAGEM_*`, `LED_VOLANTE_*`)
        if "REGULAGEM" in node_up or "VOLANTE" in node_up:
            return ""
        if max_ext < 0.08:
            return "WARN_LED"
    tri_cap = 192 if _EXPLICIT_RPM_LED_RE.match(node.name) else 64
    if (_RPM_LED_NAME_RE.match(node.name) or _RPM_LED_PREFIX_RE.match(node.name)) and node.num_tris <= tri_cap and max_ext < 0.28:
        # Exclude lone generic `TAG` or huge meshes unless clearly small LED/RPM strip
        if node_up not in ("TAG", "RPM") or "LED" in local_joined or "EMISSIVE" in sh_lw or max_ext < 0.04:
            if not any(b in node_up for b in ("BUMPER", "SPOILER", "LIGHT_", "SWLEDS", "RPMLEDS")):
                return "RPM_LED"
    if node_up in ("RPM_LED", "RPMLED", "SHIFT_LED", "REV_LED") or re.match(r"^RPM_?LED_\d+", node_up):
        return "RPM_LED"

    # Reject tiny 5-25mm sub-segment quads (`LCD_BAR_*`, `LCD_FUEL_*`, `LCD_STEP_*`, `CHAR_*`, `ENER_*`, `LED_KERS_*`)
    # so they never masquerade as full LCD screens
    if max_ext < 0.030 or (
        max_ext < 0.050 and node.num_tris <= 8
        and node_up.startswith(("LCD_BAR", "LCD_FUEL", "LCD_STEP", "CHAR_", "ENER_", "LED_KERS", "LED_FUEL", "TAG_", "STEP"))
    ):
        return ""

    # 4. Digital LCD Screen mesh (NOT housing/bezel and NOT 3D multi-part cabin chunks!)
    is_screen_shape = (0.030 <= max_ext <= 0.55 and min_ext <= 0.085)
    if not is_screen_shape:
        return ""
    in_disp_par_direct = (name_l in disp_pars or par_l in disp_pars)
    in_disp_par_anc = any(a in disp_pars for a in near_anc_lowers) and (
        node.num_tris <= 32 and min_ext <= 0.045 and not node_up.startswith(("LED", "RPM", "ENER", "CHAR", "TAG", "STEP"))
    )
    explicit_lcd_node = (
        any(k in node_up for k in (
            "GEO_DISPLAY", "G_DISPLAY", "INT_DISPLAY", "G_INT_DISPLAY", "DISPLAY_DATA",
            "DASH_DISPLAY", "DASH_LCD", "DASH_SCREEN", "LCD_SCREEN", "DIGITAL_DASH", "CLUSTER_LCD",
            "STEER_DISPLAY", "STEER_LCD", "SWDISPLAY", "SW_DISPLAY", "SW_LCD", "SW_SCREEN",
            "WHEEL_DISPLAY", "MOTEC", "DISPALY", "DDU7", "DDU8", "DDU10", "C125", "C185", "C187",
        ))
        or node_up in ("DISPLAY", "DASH", "SCREEN", "LCD", "TELA", "G_LCD", "GEO_LCD", "RACELOGIC", "MFD")
        or (
            node_up.startswith(("TELAFT", "LCD_", "DISPLAY_", "SWDISPLAY", "G_LCD", "GEO_LCD", "INT_LCD"))
            and not node_up.startswith(("LCD_BAR", "LCD_FUEL", "LCD_STEP", "DISPLAY_FLAG"))
        )
        or (node_up == "DEDOSTELA" and has_explicit_lcd_tex)
    )
    lcd_name_hit = explicit_lcd_node or in_disp_par_direct
    lcd_mat_hit = (
        mat_up in ("LCD", "DISPLAY", "MOTEC", "SCREEN", "DASH_LCD", "DASH_DISPLAY")
        or mat_up.endswith("LCD")
        or "STEERLCD" in mat_up
        or "DASHLCD" in mat_up
        or any(k in mat_up for k in (
            "MOTEC", "_LCD", "LCD_", "_DISPLAY", "DISPLAY_", "INT_SCREEN", "BDL_FT700", "FT700",
            "COSWORTH", "AIM_DASH", "BOSCH_DDU",
        ))
        or ("DISPLAY_RACELOGIC" in mat_up and (node_up.startswith("SWDISPLAY") or in_disp_par_direct or node_up == "RACELOGIC"))
    )
    # Reject LED cutouts / alpha-tested LED overlays when node itself is not explicitly LCD-named
    if not explicit_lcd_node and (
        "LED" in mat_up
        or "LED" in tx_d
        or (
            mat is not None
            and (sh_lw == "ksperpixelat" or bool(mat.alpha_tested))
            and ("_AT" in mat_up or not has_explicit_lcd_tex)
        )
    ):
        return ""
    # Reject LED-named meshes that happen to share an `LCD` material (e.g. SF70H `LED_KERS_*`, `LED_FUEL*`)
    if lcd_mat_hit and not lcd_name_hit and node_up.startswith(("LED", "RPM", "ENER", "CHAR", "TAG", "STEP", "IND_")):
        return ""
    if (lcd_name_hit or lcd_mat_hit or in_disp_par_anc) and not node_up.startswith(("ARROW_", "ARROWS_", "G_ARROW", "GEO_ARROW", "NEEDLE_")):
        # Reject structural 3D housing/bezel/mount meshes (e.g. `telaft.001` 371 tris `ksPerPixelReflection` `1.dds`)
        if any(b in node_up or b in mat_up for b in ("HOUSING", "BEZEL", "FRAME", "CASE", "BODY", "MOUNT", "PLASTIC", "RUBBER", "KNOB", "BUTTON", "SWITCH")):
            return ""
        has_lcd_mat = (
            "emissive" in sh_lw
            or bool(tx_e)
            or has_explicit_lcd_tex
            or lcd_mat_hit
            or any(k in mat_up + tx_d for k in ("LCD", "MOTEC", "FT700", "DISPLAY", "DASH", "SCREEN"))
        )
        # Bezel heuristic: high-poly (>32 tris) non-emissive mesh with non-LCD name (`telaft.001` vs `telaft.002`)
        if node.num_tris > 32 and not has_lcd_mat:
            return ""
        # Non-tiny flat/curved screen check: reject >128 tris meshes unless explicit LCD name + LCD material
        if node.num_tris <= 128 or (node_up in ("DISPLAY", "DASH", "LCD", "G_LCD", "GEO_LCD") and has_lcd_mat):
            return "LCD"
    return ""


def _tyre_size_str(width_m: float, diam_m: float, rim_diam_in: int) -> str:
    """Format measured tyre geometry as an AMS 2 `tyres.py` size string like `285/35R18`."""
    w_mm = int(round(width_m * 1000.0 / 5.0)) * 5
    w_mm = max(145, min(w_mm, 425))
    rim_in = max(13, min(int(rim_diam_in), 22))
    sidewall_m = max(0.03, (diam_m - rim_in * 0.0254) * 0.5)
    aspect = int(round((sidewall_m / max(width_m, 0.1)) * 100.0 / 5.0)) * 5
    aspect = max(25, min(aspect, 80))
    return f"{w_mm}/{aspect}R{rim_in}"


def _choose_ams2_shader(mat: Kn5Material, role: str, light_kind: str, csp_ov: dict | None = None) -> str:
    sh = (csp_ov.get("shader") or mat.shader).lower() if csp_ov else mat.shader.lower()
    eff_blend = csp_ov["blend_mode"] if (csp_ov and csp_ov.get("blend_mode") is not None) else mat.blend_mode
    eff_at = csp_ov["alpha_tested"] if (csp_ov and csp_ov.get("alpha_tested") is not None) else mat.alpha_tested
    strictly_opaque = (int(eff_blend) == 0 and int(eff_at) == 0)

    if role == "DISPLAY_CPIT":
        return "display_lcd"
    if _is_mirror_glass(mat) or ("mirror" in sh):
        return "mirror"
    if role == "LIGHTS" and light_kind:
        if not strictly_opaque and (eff_at or eff_blend == 1):
            return "vehicles_basic_lights_alphatest"
        return "vehicles_basic_lights"
    if role.startswith("WHEEL_BLUR_"):
        return "wheels_translucent" if (not strictly_opaque and (eff_blend == 1 or eff_at)) else "wheels_rim"
    if role.startswith("TYRE_"):
        return "tyres"
    if role.startswith("WHEEL_"):
        return "wheels_rim"
    if role.startswith("DISC_"):
        return "wheels_disc"
    ml = mat.name.lower()
    if any(k in ml for k in ("grille", "grill", "radiator", "rad_", "mesh_vent", "honeycomb", "intake_mesh")):
        if not strictly_opaque and eff_blend == 1 and not eff_at:
            return "grille_mesh_translucent"
        return "grille_radiator" if (eff_at or not strictly_opaque) else "mechanical_metal"
    if any(k in ml for k in ("gauge", "tacho", "speedo", "dial", "cluster", "rpm_face")) and not _is_glass(mat.name, mat):
        return "gauges_backlit"
    if sh in ("kswindscreen", "ksbrokenglass") or role in ("WINDOWS_LODA", "WINDOWS_CPIT") or _is_glass(mat.name, mat):
        if any(k in ml for k in ("gauge", "tacho", "dial", "dash")):
            return "dashboard_glass"
        return "glass"
    if role == "WIPER" and any(k in ml for k in ("wiper", "black", "plastic", "rubber")):
        return "bodywork_plastic"
    if role in ("BODY", "BONNET", "REARWING") and _is_paint(mat.name, mat):
        return "bodywork2"
    if _is_carbon(mat.name, mat):
        if "CPIT" in role and any(k in ml for k in ("dash", "console", "cluster")):
            return "dash_carbon"
        return "bodywork_carbon_cpit" if "CPIT" in role else "bodywork_carbon"
    if role in ("BODY", "BONNET", "REARWING") and _is_ext_plastic(mat):
        return "bodywork_plastic"
    if any(k in ml for k in ("exhaust", "muffler", "tailpipe", "header", "manifold")):
        return "mechanical_exhaust"
    if any(k in ml for k in ("susp", "wishbone", "pushrod", "pullrod", "chassis", "engine", "gearbox", "caliper", "spring", "damper", "shock", "frame", "rollcage", "cage", "strut")):
        return "mechanical_metal"
    if _is_alcantara(mat):
        return "vehicles_basic_alcantara"
    if any(k in ml for k in ("leather", "cuero", "stitch")):
        return "leather_interior"
    if _is_chrome(mat):
        return "bodywork_chrome" if role in ("BODY", "BONNET", "REARWING") else "vehicles_basic_chrome"
    if "CPIT" in role and any(k in ml for k in ("dash", "console")):
        return "dash_plastic"
    if _is_int_plastic(mat, role):
        return "vehicles_basic_plastic"
    # Strictly opaque materials (alphaBlendMode == 0 and alphaTested == 0) MUST stay opaque!
    if strictly_opaque:
        return "vehicles_basic"
    if eff_at or sh.endswith("_at") or "_at_" in sh or sh == "ksperpixelat":
        return "vehicles_basic_alphatest"
    if eff_blend == 1 or sh == "ksperpixelalpha":
        return "vehicles_basic_translucent"
    return "vehicles_basic"


def _wheel_mesh_kind(node_name: str, anc_upper: list, mat: Kn5Material, ac_data: dict = None) -> tuple[bool, bool]:
    """Return `(is_tyre, is_blur)` for a mesh inside a `WHEEL_*` subtree."""
    sh_l = mat.shader.lower()
    tex_names_u = " ".join(str(tn).upper() for _, _, tn in (mat.tex_maps or []))
    is_tyre = (sh_l == "kstyres") or (
        any(k in (node_name + " " + mat.name).upper() for k in ("TYRE", "TIRE"))
        and "RIM" not in (node_name + " " + mat.name).upper()
    )
    blur_names = set((ac_data or {}).get("blurred_names") or ())
    static_names = set((ac_data or {}).get("static_wheel_names") or ())
    nl = node_name.lower()
    anc_lowers = [a.lower() for a in anc_upper]
    if nl in blur_names or any(a in blur_names for a in anc_lowers):
        return False, True
    if nl in static_names:
        return is_tyre, False
    is_blur = (not is_tyre) and (
        ("BLUR" in " ".join([node_name.upper()] + anc_upper + [mat.name.upper(), tex_names_u]))
        or ("blurLevel" in mat.props)
    )
    return is_tyre, is_blur


def _estimate_ground_y_offset(kn5: Kn5File) -> float:
    """Compute rigid vertical offset (meters, +Y up) needed so resting AC tyres touch AMS 2 ground (Y=0)."""
    tyre_mins = {}
    wheel_combined_mins = {}
    body_min_y = None
    mats = kn5.materials

    for node in kn5.mesh_nodes(include_skinned=True):
        if not node.active or not node.is_visible or not node.is_renderable:
            continue
        anc_upper = [a.name.upper() for a in kn5.ancestors(node)]
        all_upper = [node.name.upper()] + anc_upper
        if any(any(pat in nm for pat in SKIP_NODE_PATTERNS) for nm in all_upper):
            continue
        wp = kn5.world_positions(node)
        if not len(wp):
            continue
        min_y = float(wp[:, 1].min())
        wheel_anc = next((a for a in all_upper if re.match(r"^WHEEL_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
        if wheel_anc:
            mat = mats[node.mat_id] if 0 <= node.mat_id < len(mats) else mats[0]
            is_tyre, is_blur = _wheel_mesh_kind(node.name, anc_upper, mat)
            corner = CORNER_TOKENS.get(wheel_anc.split("_")[-1], wheel_anc.split("_")[-1])
            if is_tyre:
                prev = tyre_mins.get(corner)
                tyre_mins[corner] = min_y if prev is None else min(prev, min_y)
            elif not is_blur:
                span_y = float(wp[:, 1].max()) - min_y
                if span_y >= 0.58:
                    prev = wheel_combined_mins.get(corner)
                    wheel_combined_mins[corner] = min_y if prev is None else min(prev, min_y)
        elif not _is_glass(node.name, mats[node.mat_id] if 0 <= node.mat_id < len(mats) else mats[0]):
            body_min_y = min_y if body_min_y is None else min(body_min_y, min_y)

    bot_map = tyre_mins or wheel_combined_mins
    front_vals = [bot_map[c] for c in ("FL", "FR") if c in bot_map]
    rear_vals = [bot_map[c] for c in ("RL", "RR") if c in bot_map]
    cur_delta = 0.0
    if front_vals and rear_vals:
        f_bot = sum(front_vals) / len(front_vals)
        r_bot = sum(rear_vals) / len(rear_vals)
        # Shift only when both axles consistently deviate from ground (preserves static staggered rake).
        if (f_bot > 0.008 and r_bot > 0.008) or (f_bot < -0.008 and r_bot < -0.008):
            cur_delta = -0.5 * (f_bot + r_bot)
    elif bot_map:
        single_bot = sum(bot_map.values()) / len(bot_map)
        if abs(single_bot) > 0.008:
            cur_delta = -single_bot
    elif body_min_y is not None and body_min_y < -0.015:
        cur_delta = -body_min_y + 0.06
    return round(kn5.y_offset_applied + cur_delta, 6)


def classify_kn5(
    kn5: Kn5File,
    ac_data: dict = None,
    overrides: dict = None,
    ground_y_offset: float | None = None,
    hud_overrides: dict | None = None,
) -> ClassificationPlan:
    """Classify every mesh node in `kn5` into AMS 2 roles and extract vehicle geometry."""
    from . import kn5_geometry as G, kn5_read as KR

    ac_data = ac_data or {}
    overrides = overrides or {}
    y_off = float(ground_y_offset) if ground_y_offset is not None else _estimate_ground_y_offset(kn5)
    kn5.apply_vertical_offset(y_off)
    gfx_off = tuple(float(x) for x in (ac_data.get("graphics_offset") or (0.0, 0.0, 0.0))[:3])
    ac_lights = ac_data.get("lights") or {}
    ac_gauges = ac_data.get("analog_gauges") or {}
    ov_nodes = {k.lower(): v for k, v in (overrides.get("nodes") or {}).items()}
    ov_mats = {k.lower(): v for k, v in (overrides.get("materials") or {}).items()}
    ov_lights = {k.lower(): v for k, v in (overrides.get("lights") or {}).items()}
    raw_hud_ov = hud_overrides if hud_overrides is not None else (overrides.get("hud_overrides") or {})
    ov_hud = {str(k).lower(): str(v).strip().upper() for k, v in (raw_hud_ov or {}).items() if v}

    csp_mat_ovs = KR.resolve_material_csp_overrides(kn5, ac_data) if hasattr(KR, "resolve_material_csp_overrides") else {}
    hide_driver_objs = set((ac_data.get("driver3d") or {}).get("hide_objects") or ())
    ini_mirror_names = set(ac_data.get("mirror_names") or ())
    csp_mirror_mats = set(ac_data.get("mirror_materials") or ())
    dig_data = ac_data.get("digital") or {}
    dig_parents = {p.lower() for p in (dig_data.get("display_parents") or [])}
    primary_disp_parent = (dig_data.get("primary_display_parent") or "").lower()
    csp_display_meshes = {m.lower() for d in ((ac_data.get("csp") or {}).get("displays") or []) for m in d.get("meshes", [])}
    csp_display_mats = {m.lower() for d in ((ac_data.get("csp") or {}).get("displays") or []) for m in d.get("materials", [])}

    warnings = []
    # 1. Discover wheel dummies & steering pivot from AC node tree
    wheel_centres_ac = {}
    wheel_quats_ams2 = {}
    for ac_name, corner in (("WHEEL_LF", "FL"), ("WHEEL_RF", "FR"), ("WHEEL_LR", "RL"), ("WHEEL_RR", "RR")):
        d = kn5.find_dummy(ac_name)
        if d is not None:
            wheel_centres_ac[corner] = tuple(float(x) for x in d.world_matrix[3, :3])
            _, wquat = G.ac_matrix_to_ams2_pose(d.world_matrix, graphics_offset=gfx_off)
            wheel_quats_ams2[corner] = wquat

    steer_dummy = kn5.find_dummy("STEER_HR", "STEER_LR", "STEERING_WHEEL", "STEERINGWHEEL", "STEER_WHEEL")
    steer_pivot_ac = steer_dummy.world_matrix.copy() if steer_dummy is not None else None
    has_cpit_hr = any(
        "COCKPIT_HR" in [a.name.upper() for a in kn5.ancestors(n)]
        for n in kn5.mesh_nodes(include_skinned=True)
        if n.active and n.is_visible and n.is_renderable
    )

    # 2. Walk every mesh node
    assignments = []
    by_role = {}
    tyre_pts = {}   # corner -> list of (V,3) AC world points
    rim_pts = {}    # corner -> list of (V,3) AC world points
    needle_pivots_ac = {}
    mat_role_votes = {}  # mat_id -> {ams2_shader: tri_count}
    hud_candidates = []

    for node in kn5.mesh_nodes(include_skinned=True):
        if not node.active or not node.is_visible or not node.is_renderable:
            continue
        mat = kn5.materials[node.mat_id] if 0 <= node.mat_id < len(kn5.materials) else kn5.materials[0]
        anc = kn5.ancestors(node)
        anc_names = [a.name for a in anc]
        anc_upper = [n.upper() for n in anc_names]
        all_upper = [node.name.upper()] + anc_upper
        wp = kn5.world_positions(node)
        centroid = tuple(float(x) for x in wp.mean(axis=0)) if len(wp) else (0.0, 0.0, 0.0)
        node_l = node.name.lower()
        mat_l = mat.name.lower()
        hud_ov = ov_hud.get(node_l, "")

        role = ""
        light_kind = ""
        corner = ""

        # Skip helper / collider / driver / inactive damage glass nodes
        if any(any(pat in nm for pat in SKIP_NODE_PATTERNS) for nm in all_upper) or node_l in hide_driver_objs:
            role = "SKIP"

        # User explicit node override
        if not role and node_l in ov_nodes:
            role = ov_nodes[node_l].upper()

        # Pre-check cockpit / steering / needle / display membership so AC's `lights.ini`
        # (which lists backlit cabin dials, needles, wheel LCDs & shift LEDs for night glow!)
        # NEVER steals interior displays, LEDs, dials, or analog needles into exterior `LIGHTS`!
        _node_u = node.name.upper()
        _in_cpit_hr = "COCKPIT_HR" in anc_upper
        _in_cpit_lr = "COCKPIT_LR" in anc_upper
        _in_steer_hr = "STEER_HR" in anc_upper or _node_u.startswith("STEER_HR")
        _in_steer_lr = "STEER_LR" in anc_upper or _node_u.startswith("STEER_LR")
        _pivot_needle_prefixes = (
            "ARROW_", "ARROWS_", "NEEDLE_", "NEEDLES_",
            "GAUGE_NEEDLE", "TACH_NEEDLE", "RPM_NEEDLE", "SPEED_NEEDLE", "BOOST_NEEDLE", "DIAL_NEEDLE",
        )
        _mesh_needle_prefixes = ("G_ARROW", "GEO_ARROW", "G_NEEDLE", "GEO_NEEDLE")
        # 1. Explicit `analog_instruments.ini` OBJECT_NAME match wins first (true pivot & gauge kind!)
        _arrow_anc = next((a for a in anc if a.name.lower() in ac_gauges), None)
        if _arrow_anc is None and node_l in ac_gauges:
            _arrow_anc = node
        # 2. Canonical AC pivot dummy (`ARROW_*`, `ARROWS_*`, `NEEDLE_*`)
        if _arrow_anc is None:
            _arrow_anc = next((a for a in anc if a.name.upper().startswith(_pivot_needle_prefixes)), None)
        # 3. Direct mesh or mesh-wrapper fallback (`GEO_ARROW_*`, `G_ARROW_*`, etc.)
        if _arrow_anc is None:
            _arrow_anc = next((a for a in anc if a.name.upper().startswith(_mesh_needle_prefixes)), None)
        if _arrow_anc is None and _node_u.startswith(_pivot_needle_prefixes + _mesh_needle_prefixes):
            _arrow_anc = node
        if _arrow_anc is not None and (_is_glass(node.name, mat) or "GLASS" in _node_u or node.num_tris > 600):
            _arrow_anc = None
        _steer_anc = next(
            (a for a in anc if a.name.upper() in ("STEER_HR", "STEER_LR", "STEERING_WHEEL", "STEERINGWHEEL", "STEERING", "STEER", "SW") or ("STEER" in a.name.upper() and "WHEEL" in a.name.upper()) or "VOLANTE" in a.name.upper()),
            None,
        )
        _in_steer_fallback = (_steer_anc is not None) or (
            _node_u in ("STEERING_WHEEL", "STEERINGWHEEL", "VOLANTE")
            or ("STEER" in _node_u and "WHEEL" in _node_u)
            or _node_u.startswith(("STEER_WHEEL", "STEERING_", "SW_WHEEL", "VOLANTE"))
        )
        _in_cabin_subtree = _in_cpit_hr or _in_cpit_lr or _in_steer_hr or _in_steer_lr or _in_steer_fallback or (_arrow_anc is not None)
        _is_ext_lamp_explicit = any(k in _node_u for k in (
            "EXT_", "HEADLIGHT", "TAILLIGHT", "REAR_LIGHT", "FRONT_LIGHT", "BRAKE_LIGHT", "RAIN_LIGHT", "REVERSE_LIGHT",
        ))
        _disp_kind_pre = "" if (_arrow_anc is not None or hud_ov == "STATIC" or hud_ov.startswith("MIRROR")) else classify_display_node(kn5, node, ac_data=ac_data)

        # Check lights FIRST if explicitly listed in user overrides or exterior lights.ini / CSP emissives
        if not role:
            if node_l in ov_lights:
                light_kind = ov_lights[node_l].upper()
                role = "LIGHTS"
            elif mat_l in ov_lights:
                light_kind = ov_lights[mat_l].upper()
                role = "LIGHTS"
            elif (
                (not _in_cabin_subtree or _is_ext_lamp_explicit)
                and not _disp_kind_pre
                and (not mat.name.upper().startswith("INT_") or _is_ext_lamp_explicit)
                and (node_l in ac_lights or any(n.lower() in ac_lights for n in anc_names) or mat_l in ac_lights)
            ):
                lk = _classify_light(node.name, anc_names, mat, centroid, ac_lights, ac_data=ac_data)
                if lk:
                    light_kind = lk
                    role = "LIGHTS"

        # Check wheel / disc / susp subtrees
        if not role:
            wheel_anc = next((a for a in all_upper if re.match(r"^WHEEL_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            disc_anc = next((a for a in all_upper if re.match(r"^DISC_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            susp_anc = next((a for a in all_upper if re.match(r"^(SUSP|HUB)_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            if wheel_anc:
                tok = wheel_anc.split("_")[-1]
                corner = CORNER_TOKENS.get(tok, tok)
                is_tyre, is_blur = _wheel_mesh_kind(node.name, anc_upper, mat, ac_data=ac_data)
                if is_blur:
                    # Strictly filter blurred_objects.ini / RIM_BLUR_* / TYRE_BLUR_* out of static wheels
                    role = f"WHEEL_BLUR_{corner}"
                elif is_tyre:
                    role = f"TYRE_{corner}"
                    tyre_pts.setdefault(corner, []).append(wp)
                else:
                    role = f"WHEEL_{corner}"
                    rim_pts.setdefault(corner, []).append(wp)
            elif disc_anc or mat.shader.lower() == "ksbrakedisc":
                tok = disc_anc.split("_")[-1] if disc_anc else ""
                corner = CORNER_TOKENS.get(tok, tok) if disc_anc else (
                    _detect_corner_from_names(all_upper) or _corner_from_pos_ac(centroid[0], centroid[2])
                )
                role = f"DISC_{corner}"
            elif susp_anc:
                tok = susp_anc.split("_")[-1]
                corner = CORNER_TOKENS.get(tok, tok)
                wc = wheel_centres_ac.get(corner)
                if wc is not None and math.dist(centroid, wc) > 0.42 and not any("CALIP" in n or "HUB" in n for n in all_upper):
                    role = "BODY"
                else:
                    role = f"CALIPER_{corner}"

        # Check steering wheel, needles, displays, cockpit HR/LR
        if not role:
            in_cpit_hr = _in_cpit_hr
            in_cpit_lr = _in_cpit_lr
            in_steer_hr = _in_steer_hr
            in_steer_lr = _in_steer_lr
            arrow_anc = _arrow_anc
            in_steer_fallback = _in_steer_fallback
            is_lr_only = has_cpit_hr and (in_cpit_lr or in_steer_lr) and not (in_cpit_hr or in_steer_hr)
            if hud_ov == "STATIC":
                _disp_kind = ""
            elif hud_ov == "MOTEC":
                _disp_kind = "LCD"
            elif hud_ov.startswith("MIRROR"):
                _disp_kind = ""
            else:
                _disp_kind = _disp_kind_pre
                if (
                    not _disp_kind
                    and arrow_anc is None
                    and (node_l in csp_display_meshes or mat_l in csp_display_mats)
                    and not any(
                        f in _node_u or f in mat.name.upper()
                        for f in ("DISPLAY_FLAG", "INT_FLAG", "_FLAGS", "FLAG_PANEL", "LUMIRANK", "SPOTTER", "RACE_NUM", "LED_NUM", "MIRROR", "GLASS")
                    )
                ):
                    _disp_kind = "LCD"

            is_display_mesh = bool(_disp_kind) and (_steer_anc is None) and (not in_steer_fallback) and (not is_lr_only)
            in_int_fallback = (not has_cpit_hr) and (
                mat.name.upper().startswith("INT_")
                or any(k in _node_u for k in ("COCKPIT", "CINTURE", "BANCO"))
                or any(any(pat in a for pat in ("BDL_FT_700", "CINTURE", "PDAIS")) for a in anc_upper)
                or mat.name.lower() in ("rollcage",)
            )
            if (in_cpit_hr or in_steer_hr or in_cpit_lr or in_steer_lr or in_int_fallback) and mat.name.upper() in _INVISIBLE_ANCHOR_MATS:
                role = "SKIP"
            elif is_display_mesh:
                role = "DISPLAY_CPIT"
            elif in_steer_hr:
                role = "STEERINGWHEEL_CPIT"
            elif in_steer_lr:
                role = "STEERINGWHEEL_LR" if has_cpit_hr else "STEERINGWHEEL_CPIT"
            elif in_steer_fallback and not is_lr_only:
                role = "STEERINGWHEEL_CPIT"
                if steer_pivot_ac is None and _steer_anc is not None:
                    steer_pivot_ac = _steer_anc.world_matrix.copy()
            elif arrow_anc is not None:
                _gk_anc = _gauge_kind([arrow_anc.name])
                gk = (
                    ac_gauges.get(arrow_anc.name.lower(), {}).get("kind")
                    or ac_gauges.get(node_l, {}).get("kind")
                    or (_gk_anc if _gk_anc != "AUX" else _gauge_kind([node.name]))
                )
                role = f"NEEDLE_{gk}_CPIT"
                needle_pivots_ac.setdefault(role, arrow_anc.world_matrix.copy())
            elif in_cpit_hr or in_int_fallback:
                role = "WINDOWS_CPIT" if _is_glass(node.name, mat) else "INTERIOR_CPIT"
            elif in_cpit_lr:
                role = "INTERIOR_LR" if has_cpit_hr else "INTERIOR_CPIT"

        # Check wipers
        if not role and any("WIPER" in n for n in all_upper):
            role = "WIPER"

        # Check lights (shader/name heuristics fallback)
        if not role:
            lk = _classify_light(node.name, anc_names, mat, centroid, ac_lights, ac_data=ac_data)
            if lk:
                light_kind = lk
                role = "LIGHTS"

        # Check glass / windows
        if not role and _is_glass(node.name, mat):
            role = "WINDOWS_LODA"

        # Check detachable exterior parts vs body
        if not role:
            joined = " ".join(all_upper)
            if any(k in joined for k in ("REARWING", "REAR_WING", "SPOILER", "RWING")) or (
                "WING" in joined and centroid[2] < -0.8 and centroid[1] > 0.45
            ):
                role = "REARWING"
            elif any(k in joined for k in ("BONNET", "MOTORHOOD", "HOOD_")):
                role = "BONNET"
            else:
                role = "BODY"

        # Determine AMS 2 shader for this material/mesh
        if mat_l in ov_mats:
            ams2_sh = ov_mats[mat_l]
        else:
            ams2_sh = _choose_ams2_shader(mat, role, light_kind, csp_ov=csp_mat_ovs.get(node.mat_id))

        a = MeshAssignment(
            node_idx=node.index, node_name=node.name, mat_id=node.mat_id,
            mat_name=mat.name, shader=mat.shader, role=role,
            light_kind=light_kind, corner=corner, ams2_shader=ams2_sh,
            verts=node.num_verts, tris=node.num_tris, centroid_ac=centroid,
        )
        assignments.append(a)
        by_role.setdefault(role, []).append(a)
        if role != "SKIP":
            v = mat_role_votes.setdefault(node.mat_id, {})
            v[ams2_sh] = v.get(ams2_sh, 0) + node.num_tris

    # 2b. Resolve coplanar overlapping screen stacks (e.g. Stock Car `dedostela` + `tela` + `fundotela`)
    # and dedicated interior rear-view camera screens (`MIRRORFT`, `CMIRROR`) so nothing occludes or Z-fights LCDs.
    display_bg_overrides = {}
    mirror_nodes = set()
    display_z_nudges = {}

    def _mat_bg_score(mid: int, is_lcd_cls: bool) -> int:
        if not (0 <= mid < len(kn5.materials)):
            return -100
        km = kn5.materials[mid]
        tx = ((km.tex("txDiffuse") or "") + " " + (km.tex("txEmissive") or "")).lower()
        mn = km.name.lower()
        sc = 10 if is_lcd_cls else 0
        if any(k in tx for k in ("ft700", "volante", "swdiplay", "swdisplay", "motec", "racelogic", "display", "lcd")):
            if "off" not in tx:
                sc += 60
        if any(k in tx for k in ("offft", "_off", "display_off", "black", "1.dds")) or tx.strip().startswith("off"):
            sc -= 35
        if any(k in mn for k in ("fundodatela", "fundotela")):
            sc -= 20
        return sc

    def _aabb_world(a_item: MeshAssignment):
        nd = kn5.nodes[a_item.node_idx]
        pts = kn5.world_positions(nd)
        if len(pts) == 0:
            return np.zeros(3), np.zeros(3)
        return pts.min(axis=0), pts.max(axis=0)

    def _reassign_role(a_item: MeshAssignment, new_role: str):
        old_r = a_item.role
        if old_r == new_role:
            return
        if old_r in by_role and a_item in by_role[old_r]:
            by_role[old_r].remove(a_item)
        a_item.role = new_role
        by_role.setdefault(new_role, []).append(a_item)

    # 2a-bis. Promote backing LCD meshes when digital_instruments.ini items are parented to empty dummy nodes
    # (e.g. McLaren MP4/10 `DISPLAY_GEAR`..`DISPLAY_FUEL` floating ~0.5 mm in front of `body_brazil_ncl1_1.002` / `MP46DASH`).
    promoted_lcd_nodes = set()
    raw_dig_items = (ac_data or {}).get("digital", {}).get("items") or []
    if raw_dig_items:
        dummy_by_low = {}
        for nd_d in kn5.nodes:
            if nd_d.node_class == 1 or nd_d.num_tris == 0:
                dummy_by_low.setdefault(nd_d.name.lower(), nd_d)
        dummy_item_pts = []
        for it in raw_dig_items:
            pname = (it.get("parent") or "").strip().lower()
            p_dum = dummy_by_low.get(pname)
            if p_dum is None:
                continue
            dx, dy, dz = it.get("position") or (0.0, 0.0, 0.0)
            W_d = np.asarray(p_dum.world_matrix, dtype=np.float64)
            pt_w = (np.array([dx, dy, dz, 1.0], dtype=np.float64) @ W_d)[:3]
            dummy_item_pts.append(pt_w)

        if dummy_item_pts:
            exist_lcd_boxes = []
            for r_chk in ("DISPLAY_CPIT", "STEERINGWHEEL_CPIT"):
                for a_chk in by_role.get(r_chk, []):
                    if classify_display_node(kn5, a_chk.node_idx, ac_data=ac_data) == "LCD" or ov_hud.get(a_chk.node_name.lower(), "") == "MOTEC":
                        wp_c = kn5.world_positions(kn5.nodes[a_chk.node_idx]).astype(np.float64)
                        wn_c = kn5.world_normals(kn5.nodes[a_chk.node_idx]).astype(np.float64)
                        if len(wp_c):
                            en_c = wn_c.mean(axis=0)
                            nl_c = float(np.linalg.norm(en_c))
                            en_c = en_c / nl_c if nl_c > 1e-6 else np.array([0.0, 0.0, -1.0])
                            exist_lcd_boxes.append((wp_c.mean(axis=0), en_c, wp_c.min(axis=0), wp_c.max(axis=0)))

            def _is_backed_by(pt, boxes, max_depth=0.030, margin=0.015):
                for cen, en_v, b_lo, b_hi in boxes:
                    if abs(float((pt - cen) @ en_v)) <= max_depth and np.all(pt >= (b_lo - margin)) and np.all(pt <= (b_hi + margin)):
                        return True
                return False

            uncovered_pts = [pt for pt in dummy_item_pts if not _is_backed_by(pt, exist_lcd_boxes)]
            if uncovered_pts:
                best_cand = None
                best_score = None
                for a_c in list(assignments):
                    if a_c.role in ("SKIP", "WINDOWS_LODA", "WINDOWS_CPIT", "LIGHTS"):
                        continue
                    if a_c.role.startswith(("WHEEL_", "TYRE_", "DISC_", "CALIPER_", "NEEDLE_")):
                        continue
                    if ov_hud.get(a_c.node_name.lower(), "") == "STATIC":
                        continue
                    if not (1 <= a_c.tris <= 128):
                        continue
                    dk_c = classify_display_node(kn5, a_c.node_idx, ac_data=ac_data)
                    if dk_c in ("RPM_LED", "WARN_LED", "LCD"):
                        continue
                    if not (0 <= a_c.mat_id < len(kn5.materials)):
                        continue
                    mat_c = kn5.materials[a_c.mat_id]
                    if mat_c.name.upper() in _INVISIBLE_ANCHOR_MATS or _is_glass(a_c.node_name, mat_c):
                        continue
                    nd_c = kn5.nodes[a_c.node_idx]
                    wp_c = kn5.world_positions(nd_c).astype(np.float64)
                    wn_c = kn5.world_normals(nd_c).astype(np.float64)
                    if len(wp_c) < 3:
                        continue
                    lo_c, hi_c = wp_c.min(axis=0), wp_c.max(axis=0)
                    ext_s = sorted(float(v) for v in (hi_c - lo_c))
                    if not (0.030 <= ext_s[2] <= 0.55 and ext_s[0] <= 0.085):
                        continue
                    en_c = wn_c.mean(axis=0)
                    nl_c = float(np.linalg.norm(en_c))
                    if nl_c < 1e-6:
                        continue
                    en_c /= nl_c
                    if abs(float(en_c[2])) <= 0.35:
                        continue
                    cen_c = wp_c.mean(axis=0)
                    depths = []
                    for pt in uncovered_pts:
                        d_p = abs(float((pt - cen_c) @ en_c))
                        if d_p <= 0.020 and np.all(pt >= (lo_c - 0.015)) and np.all(pt <= (hi_c + 0.015)):
                            depths.append(d_p)
                    if not depths:
                        continue
                    tx_c = (mat_c.tex("txDiffuse") or "").lower()
                    hint_s = f"{a_c.mat_name.lower()} {tx_c} {a_c.node_name.lower()}"
                    has_hint = 1 if any(k in hint_s for k in ("dash", "disp", "lcd", "motec", "screen", "tela", "gauge", "panel", "mfd", "cluster", "tag")) else 0
                    area_c = max(ext_s[1] * ext_s[2], 1e-6)
                    score = (len(depths), has_hint, -round(float(np.mean(depths)), 4), -round(area_c, 6))
                    if best_score is None or score > best_score:
                        best_score = score
                        best_cand = a_c
                if best_cand is not None:
                    promoted_lcd_nodes.add(best_cand.node_idx)
                    if best_cand.role != "STEERINGWHEEL_CPIT":
                        _reassign_role(best_cand, "DISPLAY_CPIT")
                    best_cand.ams2_shader = "display_lcd"
                    v_map = mat_role_votes.setdefault(best_cand.mat_id, {})
                    v_map["display_lcd"] = v_map.get("display_lcd", 0) + best_cand.tris
                    display_z_nudges[best_cand.node_idx] = max(display_z_nudges.get(best_cand.node_idx, 0.0), 0.0004)

    for grp_roles in (("STEERINGWHEEL_CPIT",), ("DISPLAY_CPIT", "INTERIOR_CPIT")):
        cands = [
            a for r in grp_roles for a in list(by_role.get(r, []))
            if a.tris <= 16 and not a.node_name.upper().startswith(("MIRROR", "CMIRROR", "LMIRROR", "RMIRROR"))
        ]
        lcd_cands = [a for a in cands if classify_display_node(kn5, a.node_idx, ac_data=ac_data) == "LCD"]
        used_idxs = set()
        aabbs = {a.node_idx: _aabb_world(a) for a in cands}
        for a_lcd in lcd_cands:
            if a_lcd.node_idx in used_idxs:
                continue
            lo1, hi1 = aabbs[a_lcd.node_idx]
            w1, h1 = max(float(hi1[0] - lo1[0]), 1e-5), max(float(hi1[1] - lo1[1]), 1e-5)
            area1 = w1 * h1
            cz1 = 0.5 * float(lo1[2] + hi1[2])
            cluster = [a_lcd]
            for a_other in cands:
                if a_other.node_idx == a_lcd.node_idx or a_other.node_idx in used_idxs:
                    continue
                dk_o = classify_display_node(kn5, a_other.node_idx, ac_data=ac_data)
                if dk_o in ("RPM_LED", "WARN_LED"):
                    continue
                lo2, hi2 = aabbs[a_other.node_idx]
                cz2 = 0.5 * float(lo2[2] + hi2[2])
                if abs(cz2 - cz1) > 0.008:
                    continue
                ix = max(0.0, min(float(hi1[0]), float(hi2[0])) - max(float(lo1[0]), float(lo2[0])))
                iy = max(0.0, min(float(hi1[1]), float(hi2[1])) - max(float(lo1[1]), float(lo2[1])))
                inter = ix * iy
                area2 = max(float(hi2[0] - lo2[0]), 1e-5) * max(float(hi2[1] - lo2[1]), 1e-5)
                if inter / max(area1, area2) >= 0.80:
                    cluster.append(a_other)
            if len(cluster) > 1:
                best_bg = max(
                    cluster,
                    key=lambda x: _mat_bg_score(x.mat_id, classify_display_node(kn5, x.node_idx, ac_data=ac_data) == "LCD"),
                )
                lcd_members = [x for x in cluster if classify_display_node(kn5, x.node_idx, ac_data=ac_data) == "LCD"]
                keep = sorted(
                    lcd_members or cluster,
                    key=lambda x: (
                        0 if x.node_name.upper() in ("TELA", "SWDISPLAY", "DISPLAY", "LCD", "TELAFT.002") else 1,
                        0.5 * float(aabbs[x.node_idx][0][2] + aabbs[x.node_idx][1][2]),
                    ),
                )[0]
                display_bg_overrides[keep.node_idx] = best_bg.mat_id
                min_cz = min(0.5 * float(aabbs[x.node_idx][0][2] + aabbs[x.node_idx][1][2]) for x in cluster)
                keep_cz = 0.5 * float(aabbs[keep.node_idx][0][2] + aabbs[keep.node_idx][1][2])
                if keep_cz > min_cz - 1e-4:
                    display_z_nudges[keep.node_idx] = float(keep_cz - min_cz) + 0.0004
                for x in cluster:
                    used_idxs.add(x.node_idx)
                    if x.node_idx != keep.node_idx:
                        _reassign_role(x, "SKIP")

    # Detect dedicated interior/exterior mirror & rear-camera quads via mirrors.ini / CSP mirror / hud_overrides
    mirror_slots = {}
    primary_display_nodes = set()
    secondary_display_nodes = set()
    strict_mirror_mode = bool(ini_mirror_names or csp_mirror_mats)
    dash_lcd_boxes = [_aabb_world(a) for a in by_role.get("DISPLAY_CPIT", []) if classify_display_node(kn5, a.node_idx, ac_data=ac_data) == "LCD"]
    for a in assignments:
        if a.role == "SKIP":
            continue
        nl = a.node_name.lower()
        ml = a.mat_name.lower()
        nu = a.node_name.upper()
        hov = ov_hud.get(nl, "")
        if hov == "STATIC":
            continue
        is_mirror = False
        forced_slot = ""
        if hov in ("MIRROR_L", "MIRROR_C", "MIRROR_R"):
            is_mirror = True
            forced_slot = hov
        elif strict_mirror_mode:
            is_mirror = (nl in ini_mirror_names) or (ml in csp_mirror_mats) or (a.shader.lower() == "ksmirror")
        else:
            is_mirror = (
                a.tris <= 96
                and nu.startswith(("MIRROR", "CMIRROR", "LMIRROR", "RMIRROR", "REARCAM", "REAR_CAM"))
                and nl not in dig_parents
            )
        if is_mirror:
            mirror_nodes.add(a.node_idx)
            a.ams2_shader = "mirror"
            if forced_slot:
                mirror_slots[a.node_idx] = forced_slot
            else:
                cx_ams = float(a.centroid_ac[0]) + gfx_off[0]
                mirror_slots[a.node_idx] = "MIRROR_L" if cx_ams > 0.35 else ("MIRROR_R" if cx_ams < -0.35 else "MIRROR_C")
            if a.role in ("INTERIOR_CPIT", "INTERIOR_LODA", "INTERIOR_LR") and dash_lcd_boxes:
                mlo, mhi = _aabb_world(a)
                mcz = 0.5 * float(mlo[2] + mhi[2])
                for dlo, dhi in dash_lcd_boxes:
                    dcz = 0.5 * float(dlo[2] + dhi[2])
                    ix = max(0.0, min(float(mhi[0]), float(dhi[0])) - max(float(mlo[0]), float(dlo[0])))
                    iy = max(0.0, min(float(mhi[1]), float(dhi[1])) - max(float(mlo[1]), float(dlo[1])))
                    if ix * iy > 1e-4 and abs(mcz - dcz) < 0.025:
                        display_z_nudges[a.node_idx] = max(display_z_nudges.get(a.node_idx, 0.0), 0.0018)

    # Identify primary vs secondary LCD display panels ONLY (never pollute with RPM_LED / WARN_LED!)
    disp_cands = [
        a for a in by_role.get("DISPLAY_CPIT", [])
        if classify_display_node(kn5, a.node_idx, ac_data=ac_data) == "LCD"
        or ov_hud.get(a.node_name.lower(), "") == "MOTEC"
        or a.node_idx in promoted_lcd_nodes
    ] + [
        a for a in by_role.get("STEERINGWHEEL_CPIT", [])
        if classify_display_node(kn5, a.node_idx, ac_data=ac_data) == "LCD"
        or ov_hud.get(a.node_name.lower(), "") == "MOTEC"
        or a.node_idx in promoted_lcd_nodes
    ]
    if disp_cands:
        def _primary_score(a_item: MeshAssignment):
            nl = a_item.node_name.lower()
            hov = ov_hud.get(nl, "")
            nd = kn5.nodes[a_item.node_idx]
            ancs_l = {x.name.lower() for x in kn5.ancestors(nd)[:3]}
            is_forced = 1 if (hov == "MOTEC" or a_item.node_idx in promoted_lcd_nodes) else 0
            is_dig_primary = 1 if (primary_disp_parent and (nl == primary_disp_parent or primary_disp_parent in ancs_l)) else 0
            is_steer = 1 if a_item.role == "STEERINGWHEEL_CPIT" else 0
            is_dig_par = 1 if (nl in dig_parents or bool(ancs_l & dig_parents)) else 0
            return (is_forced, is_dig_primary, is_steer, is_dig_par, -a_item.tris)

        disp_sorted = sorted(disp_cands, key=_primary_score, reverse=True)
        seen_zones = set()
        for idx_d, a_d in enumerate(disp_sorted):
            hov = ov_hud.get(a_d.node_name.lower(), "")
            nd_d = kn5.nodes[a_d.node_idx]
            ancs_d = {x.name.lower() for x in kn5.ancestors(nd_d)[:3]}
            zone = "SW" if a_d.role == "STEERINGWHEEL_CPIT" else "DASH"
            if (
                idx_d == 0
                or zone not in seen_zones
                or hov == "MOTEC"
                or a_d.node_idx in promoted_lcd_nodes
                or a_d.node_name.lower() in dig_parents
                or bool(ancs_d & dig_parents)
            ):
                primary_display_nodes.add(a_d.node_idx)
                seen_zones.add(zone)
            else:
                secondary_display_nodes.add(a_d.node_idx)

    # Coplanar LED-over-LCD Z-fighting guard: keep physical shift/warn LEDs >= 1.2 mm in front of backing LCDs
    if primary_display_nodes:
        led_pool = by_role.get("DISPLAY_CPIT", []) + by_role.get("STEERINGWHEEL_CPIT", [])
        lcd_boxes_p = []
        for l_idx in sorted(primary_display_nodes):
            a_lcd_p = next((x for x in led_pool if x.node_idx == l_idx), None)
            if a_lcd_p is not None:
                lo_l, hi_l = _aabb_world(a_lcd_p)
                lcd_boxes_p.append((l_idx, lo_l, hi_l, 0.5 * float(lo_l[2] + hi_l[2]), float(display_z_nudges.get(l_idx, 0.0))))
        for a_led in led_pool:
            if a_led.node_idx in primary_display_nodes:
                continue
            if classify_display_node(kn5, a_led.node_idx, ac_data=ac_data) not in ("RPM_LED", "WARN_LED"):
                continue
            lo_e, hi_e = _aabb_world(a_led)
            cz_e = 0.5 * float(lo_e[2] + hi_e[2])
            for _lidx, lo_l, hi_l, cz_l, lcd_nudge in lcd_boxes_p:
                if (
                    hi_e[0] >= lo_l[0] - 0.005 and lo_e[0] <= hi_l[0] + 0.005
                    and hi_e[1] >= lo_l[1] - 0.005 and lo_e[1] <= hi_l[1] + 0.005
                    and abs(cz_e - cz_l) <= 0.004
                ):
                    orig_front_gap = cz_l - cz_e
                    req_nudge = max(0.0, 0.0012 - (orig_front_gap - lcd_nudge))
                    if req_nudge > 0.0:
                        display_z_nudges[a_led.node_idx] = max(
                            display_z_nudges.get(a_led.node_idx, 0.0), round(req_nudge, 5),
                        )

    seen_hud_idx = set()
    for a in assignments:
        if a.role == "SKIP":
            continue
        nl = a.node_name.lower()
        nu = a.node_name.upper()
        det = ""
        if a.node_idx in mirror_nodes:
            det = mirror_slots.get(a.node_idx, "MIRROR_C")
        elif a.node_idx in primary_display_nodes:
            det = "MOTEC"
        elif a.node_idx in secondary_display_nodes:
            det = "SECONDARY"
        elif a.role in ("INTERIOR_CPIT", "STEERINGWHEEL_CPIT", "DISPLAY_CPIT") and (
            nl in ov_hud
            or (
                a.tris <= 400
                and not nu.startswith(("LED_", "RPM_", "ENER_", "CHAR_", "TAG_", "STEP", "L_"))
                and classify_display_node(kn5, a.node_idx, ac_data=ac_data) not in ("RPM_LED", "WARN_LED")
                and any(k in nl or k in a.mat_name.lower() for k in ("display", "dispaly", "lcd", "motec", "screen", "tela", "mirror"))
            )
        ):
            det = ov_hud.get(nl, "STATIC")
        if det and a.node_idx not in seen_hud_idx:
            seen_hud_idx.add(a.node_idx)
            hud_candidates.append({
                "node_idx": a.node_idx,
                "node_name": a.node_name,
                "mat_name": a.mat_name,
                "role": a.role,
                "detected": det,
                "override": ov_hud.get(nl, ""),
                "tris": a.tris,
                "centroid_ams2": [round(x, 3) for x in G.ac_to_ams2_transform(a.centroid_ac, graphics_offset=gfx_off)],
            })
    _det_order = {"MOTEC": 0, "SECONDARY": 1, "MIRROR_C": 2, "MIRROR_L": 2, "MIRROR_R": 2, "STATIC": 3}
    hud_candidates.sort(key=lambda c: (_det_order.get(c["detected"], 9), c["tris"], c["node_name"].lower()))

    # Pick winning AMS 2 shader per material id (prefer specialized shaders like mirror/lights/glass/wheels/bodywork2)
    priority = {
        "mirror": 10, "display_lcd": 10, "hud_solid": 10, "leds_emissive": 10, "leds_steeringwheel": 10,
        "vehicles_basic_lights": 9, "wheels_disc": 8, "wheels_translucent": 8,
        "tyres": 8, "wheels_rim": 7, "wheels": 7, "glass": 7, "dashboard_glass": 7,
        "gauges_glass": 7, "light_lens_glassy": 7, "gauges_backlit": 7,
        "bodywork2": 6, "bodywork_chrome": 6, "bodywork_carbon": 5, "bodywork_carbon_cpit": 5,
        "dash_carbon": 5, "bodywork_plastic": 5, "grille_radiator": 5, "grille_mesh_translucent": 5,
        "dash_plastic": 4, "openwheel_cockpit": 4, "openwheel_cockpit_metal": 4,
        "mechanical_exhaust": 4, "mechanical_metal": 3, "leather_interior": 3,
        "vehicles_basic_alphatest": 4, "vehicles_basic_translucent": 4, "vehicles_basic": 1,
    }
    material_shaders = {}
    shared_light_mats = set()
    for mid, votes in mat_role_votes.items():
        material_shaders[mid] = max(votes.items(), key=lambda kv: (priority.get(kv[0], 0), kv[1]))[0]
        if "vehicles_basic_lights" in votes and any(sh != "vehicles_basic_lights" for sh in votes):
            shared_light_mats.add(mid)

    # Identify light materials that need a dedicated RED-glowing variant for rear BRAKE/TAIL/RAIN lamps
    # (e.g. MAT[30] GREY using WHITE.dds shared between front DRL/headlights and rear BRAKE_LIGHTS/RAIN_LIGHTS!)
    red_light_mats = set()
    for a in by_role.get("LIGHTS", []):
        if a.light_kind.startswith(("BRAKE", "TAIL", "RAIN")) and 0 <= a.mat_id < len(kn5.materials):
            km = kn5.materials[a.mat_id]
            mn = km.name.lower()
            td = (km.tex("txDiffuse") or "").lower()
            em = km.prop3("ksEmissive", (0.0, 0.0, 0.0))
            already_red = ("red" in mn or "red" in td or (em[0] > 0.2 and em[0] > em[1] * 2.0))
            if not already_red:
                red_light_mats.add(a.mat_id)

    # Fallback wheel centres from tyre or rim geometry if dummies were missing
    for corner in ("FL", "FR", "RL", "RR"):
        if corner not in wheel_centres_ac:
            pts_list = tyre_pts.get(corner) or rim_pts.get(corner)
            if pts_list:
                p_all = np.concatenate(pts_list, axis=0)
                c = 0.5 * (p_all.min(axis=0) + p_all.max(axis=0))
                wheel_centres_ac[corner] = tuple(float(x) for x in c)

    # Convert wheel centres AC (x, y, z) -> AMS 2 via centralized ac_to_ams2_transform
    wheel_centres_ams2 = {
        c: G.ac_to_ams2_transform(p, graphics_offset=gfx_off)
        for c, p in wheel_centres_ac.items()
    }

    # Measure tyre dimensions per corner
    tyre_dims = {}
    for corner in ("FL", "FR", "RL", "RR"):
        t_list = tyre_pts.get(corner)
        r_list = rim_pts.get(corner)
        if t_list:
            tp = np.concatenate(t_list, axis=0)
            ext = tp.max(axis=0) - tp.min(axis=0)
            w_m = float(ext[0])
            diam_m = float(max(ext[1], ext[2]))
            if r_list:
                rp = np.concatenate(r_list, axis=0)
                rext = rp.max(axis=0) - rp.min(axis=0)
                rim_diam_m = float(max(rext[1], rext[2]))
                rim_in = int(round(rim_diam_m / 0.0254))
            else:
                rim_diam_m = diam_m * 0.72
                rim_in = int(round(rim_diam_m / 0.0254))
            tyre_dims[corner] = {
                "width_m": round(w_m, 4),
                "diameter_m": round(diam_m, 4),
                "rim_diameter_in": rim_in,
                "rim_radius_m": round(rim_diam_m * 0.5, 4),
                "size_str": _tyre_size_str(w_m, diam_m, rim_in),
            }

    # Drive side (LHD / RHD / CENTER) & estimated cockpit eye / driver position in AMS 2 space
    drive_side = "LHD"
    eye_ams2 = G.ac_to_ams2_transform((0.34, 1.02, -0.05), graphics_offset=gfx_off)
    ac_specs = dict(ac_data.get("specs") or {})
    if steer_pivot_ac is not None:
        sx, sy, sz = (float(v) for v in steer_pivot_ac[3, :3])
        if sx > 0.12:
            drive_side = "LHD"
        elif sx < -0.12:
            drive_side = "RHD"
        else:
            drive_side = "CENTER"
        eye_ams2 = tuple(round(v, 3) for v in G.ac_to_ams2_transform((sx, sy + 0.26, sz - 0.48), graphics_offset=gfx_off))
    if "eye_ac" in ac_specs:
        ex, ey, ez = (float(v) for v in ac_specs["eye_ac"][:3])
        if steer_pivot_ac is not None:
            sx = float(steer_pivot_ac[3, 0])
            raw_knh = ac_data.get("driver_knh") or {}
            knh_head = raw_knh.get("head_ac")
            knh_head_x = float(knh_head[0]) if knh_head else None
            if abs(sx) > 0.12 and abs(ex - sx) > 0.25 and abs(-ex - sx) < 0.12:
                if knh_head_x is None or abs(knh_head_x - sx) < 0.18:
                    ex = -ex
                    warnings.append("car.ini DRIVEREYES.x tenía signo opuesto al volante (STEER_HR); corregido al lado del conductor.")
        eye_ams2 = tuple(round(v, 4) for v in G.ac_to_ams2_transform((ex, ey, ez), graphics_offset=gfx_off, y_offset=kn5.y_offset_applied))

    driver_pos_ams2 = None
    drv_pos_ac = (ac_data.get("driver3d") or {}).get("position")
    drv_fine_off_ac = (0.0, 0.0, 0.0)
    if drv_pos_ac is not None and len(drv_pos_ac) >= 3:
        dx_0, dy_0, dz_0 = float(drv_pos_ac[0]), float(drv_pos_ac[1]), float(drv_pos_ac[2])
        is_garbage = (abs(dx_0 - 1.0) < 1e-3 and abs(dy_0 - 1.0) < 1e-3 and abs(dz_0 - 1.0) < 1e-3)
        if not is_garbage and math.sqrt(dx_0 * dx_0 + dy_0 * dy_0 + dz_0 * dz_0) <= 0.25:
            drv_fine_off_ac = (dx_0, dy_0, dz_0)

    driver_knh_ams2: dict[str, tuple[float, float, float]] = {}
    raw_knh = ac_data.get("driver_knh") or {}
    for src_k, dst_k in (
        ("head_ac", "head"),
        ("hips_ac", "hips"),
        ("hand_l_ac", "hand_l"),
        ("hand_r_ac", "hand_r"),
        ("hands_mid_ac", "hands_mid"),
        ("foot_l_ac", "foot_l"),
        ("foot_r_ac", "foot_r"),
    ):
        pt = raw_knh.get(src_k)
        if pt and len(pt) >= 3:
            pt_adj = (float(pt[0]) + drv_fine_off_ac[0], float(pt[1]) + drv_fine_off_ac[1], float(pt[2]) + drv_fine_off_ac[2])
            driver_knh_ams2[dst_k] = tuple(
                round(float(v), 4)
                for v in G.ac_to_ams2_transform(pt_adj, graphics_offset=gfx_off, y_offset=kn5.y_offset_applied)
            )
    base_drv_ams2 = None
    if eye_ams2 is not None:
        # Derive seat/hips anchor consistently from AC DRIVEREYES (eye_ams2) so eye-to-eye shift matches AMS 2
        base_drv_ams2 = (float(eye_ams2[0]), float(eye_ams2[1]) - 0.44, float(eye_ams2[2]) + 0.03)
    elif steer_pivot_ac is not None:
        sx, sy, sz = (float(v) for v in steer_pivot_ac[3, :3])
        base_drv_ams2 = G.ac_to_ams2_transform((sx, sy - 0.18, sz - 0.45), graphics_offset=gfx_off)

    if drv_pos_ac is not None and len(drv_pos_ac) >= 3:
        dx_a, dy_a, dz_a = float(drv_pos_ac[0]), float(drv_pos_ac[1]), float(drv_pos_ac[2])
        is_garbage_ones = (abs(dx_a - 1.0) < 1e-3 and abs(dy_a - 1.0) < 1e-3 and abs(dz_a - 1.0) < 1e-3)
        norm_a = math.sqrt(dx_a * dx_a + dy_a * dy_a + dz_a * dz_a)
        if not is_garbage_ones and norm_a <= 0.15 and base_drv_ams2 is not None:
            # Fine offset in driver3d.ini [MODEL] POSITION (e.g. 0, 0.01, -0.03) relative to seat anchor
            off_ams = G.ac_to_ams2_transform((dx_a, dy_a, dz_a), is_vector=True)
            driver_pos_ams2 = tuple(round(float(base_drv_ams2[i]) + float(off_ams[i]), 4) for i in range(3))
        elif not is_garbage_ones and abs(dx_a) <= 0.65 and -0.15 <= dy_a <= 1.10 and abs(dz_a) <= 1.40:
            # Explicit world/car-space driver3d.ini [MODEL] POSITION + GRAPHICS_OFFSET (must sit near eye_ams2)
            cand = G.ac_to_ams2_transform((dx_a, dy_a, dz_a), graphics_offset=gfx_off, y_offset=kn5.y_offset_applied)
            if base_drv_ams2 is None or (abs(cand[0] - base_drv_ams2[0]) <= 0.35 and abs(cand[2] - base_drv_ams2[2]) <= 0.55):
                driver_pos_ams2 = tuple(round(float(v), 4) for v in cand)
    if driver_pos_ams2 is None and base_drv_ams2 is not None:
        driver_pos_ams2 = tuple(round(float(v), 4) for v in base_drv_ams2)

    # Extract 3D steering wheel L/R grip positions in AMS 2 space (world_positions already includes ground_y_offset)
    steer_grips_ams2 = None
    sw_grip_items = by_role.get("STEERINGWHEEL_CPIT") or by_role.get("STEERINGWHEEL_LODA") or []
    if sw_grip_items:
        sw_pts = []
        for a in sw_grip_items:
            wp = kn5.world_positions(kn5.nodes[a.node_idx])
            if len(wp):
                sw_pts.append(G.ac_to_ams2_transform(wp, graphics_offset=gfx_off))
        if sw_pts:
            all_sw = np.concatenate(sw_pts, axis=0)
            x_min, x_max = float(all_sw[:, 0].min()), float(all_sw[:, 0].max())
            x_mid = 0.5 * (x_min + x_max)
            half_w = 0.5 * (x_max - x_min)
            if half_w >= 0.08:
                l_pts = all_sw[all_sw[:, 0] >= x_mid + 0.72 * half_w]
                r_pts = all_sw[all_sw[:, 0] <= x_mid - 0.72 * half_w]
                if len(l_pts) and len(r_pts):
                    gl = (
                        round(x_mid + 0.96 * half_w, 4),
                        round(float(np.median(l_pts[:, 1])), 4),
                        round(float(np.median(l_pts[:, 2])), 4),
                    )
                    gr = (
                        round(x_mid - 0.96 * half_w, 4),
                        round(float(np.median(r_pts[:, 1])), 4),
                        round(float(np.median(r_pts[:, 2])), 4),
                    )
                    steer_grips_ams2 = {
                        "left": gl,
                        "right": gr,
                        "mid": tuple(round(0.5 * (gl[i] + gr[i]), 4) for i in range(3)),
                        "width": round(float(x_max - x_min), 4),
                    }

    # Dimensions (wheelbase, tracks, overall W x H x L)
    lo, hi = kn5.global_aabb()
    dims = {
        "width_m": round(hi[0] - lo[0], 3),
        "height_m": round(hi[1] - lo[1], 3),
        "length_m": round(hi[2] - lo[2], 3),
    }
    if all(c in wheel_centres_ams2 for c in ("FL", "FR", "RL", "RR")):
        fl, fr, rl, rr = (wheel_centres_ams2[c] for c in ("FL", "FR", "RL", "RR"))
        dims["wheelbase_m"] = round(0.5 * ((rl[2] + rr[2]) - (fl[2] + fr[2])), 4)
        dims["track_front_m"] = round(abs(fl[0] - fr[0]), 4)
        dims["track_rear_m"] = round(abs(rl[0] - rr[0]), 4)
    if "FL" in tyre_dims:
        dims["tyre_size_front"] = tyre_dims["FL"]["size_str"]
    if "RL" in tyre_dims:
        dims["tyre_size_rear"] = tyre_dims["RL"]["size_str"]

    if drive_side == "RHD":
        warnings.append("Right-hand drive (RHD) vehicle detected: pick an RHD donor or update steering/cockpit camera.")
    if not by_role.get("LIGHTS"):
        warnings.append("No light meshes auto-detected; assign lamp materials manually or supply AC data/lights.ini.")

    return ClassificationPlan(
        assignments=assignments,
        by_role=by_role,
        material_shaders=material_shaders,
        wheel_centres_ac=wheel_centres_ac,
        wheel_centres_ams2=wheel_centres_ams2,
        wheel_quats_ams2=wheel_quats_ams2,
        tyre_dims=tyre_dims,
        steer_pivot_ac=steer_pivot_ac,
        needle_pivots_ac=needle_pivots_ac,
        drive_side=drive_side,
        eye_ams2=eye_ams2,
        dimensions=dims,
        ac_specs=ac_specs,
        ground_y_offset=kn5.y_offset_applied,
        shared_light_mats=shared_light_mats,
        red_light_mats=red_light_mats,
        display_bg_overrides=display_bg_overrides,
        mirror_nodes=mirror_nodes,
        mirror_slots=mirror_slots,
        primary_display_nodes=primary_display_nodes,
        secondary_display_nodes=secondary_display_nodes,
        hud_candidates=hud_candidates,
        graphics_offset=gfx_off,
        driver_pos_ams2=driver_pos_ams2,
        driver_knh_ams2=driver_knh_ams2,
        steer_grips_ams2=steer_grips_ams2,
        display_z_nudges=display_z_nudges,
        warnings=warnings,
    )
