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
            "roles": role_stats,
            "lights": lights,
            "materials": mat_list,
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


def _classify_light(node_name: str, anc_names: list, mat: Kn5Material, centroid_ac: tuple, ac_lights: dict):
    """Return light_kind string or '' if not a light."""
    cx, cy, cz = centroid_ac
    all_names = [node_name] + anc_names
    lower_names = [n.lower() for n in all_names]

    # 1. Exact lights.ini lookup
    ini_role = ""
    for ln in lower_names:
        if ln in ac_lights:
            ini_role = ac_lights[ln]
            break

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

    # Skip outer transparent lens glass (handle in glass/lightglass instead of glowing housing)
    if _is_glass(node_name, mat) and not ini_role and not ("EMISSIVE" in joined or "LED" in joined or "DRL" in joined):
        return ""

    if not ini_role and not has_em and not is_light_named:
        return ""

    # Determine specific lamp function
    side = "L" if cx >= 0 else "R"
    if ini_role == "BRAKE" or "BRAKE" in joined or "STOP" in joined:
        if abs(cx) < 0.28 and ("CENT" in joined or "THIRD" in joined or "3RD" in joined or cy > 0.85):
            return "BRAKE_C"
        return f"BRAKE_{side}"
    if ini_role == "REVERSE" or "REVERSE" in joined or "REV_LIGHT" in joined or "BACKUP" in joined:
        return f"REVERSE_{side}"
    if ini_role == "RAIN" or "RAIN_LIGHT" in joined or "RAINLIGHT" in joined or "REAR_RAIN" in joined or "FOG_R" in joined:
        return "RAIN"
    if "INDICATOR" in joined or "BLINKER" in joined or "TURN_" in joined:
        return f"INDICATOR_{side}"
    if "DRL" in joined or "LIGHTS_DAY" in joined or "DAYLIGHT" in joined or "POSITION" in joined:
        return f"DRL_{side}" if cz >= 0 else f"TAIL_{side}"
    if ini_role == "TAIL":
        return f"TAIL_{side}"
    if ini_role == "HEADLIGHT":
        return f"HEADLIGHT_{side}"

    # Fallback by Z position (AC +Z = front, -Z = rear)
    if cz > 0.45:
        return f"HEADLIGHT_{side}"
    if cz < -0.45:
        # Check if red-ish emissive or rear name
        if abs(cx) < 0.22 and cy < 0.60:
            return "RAIN"
        return f"TAIL_{side}"
    return ""


def _gauge_kind(names) -> str:
    u = " ".join(names).upper()
    if any(k in u for k in ("RPM", "TACH", "REV")):
        return "TACH"
    if "SPEED" in u or "KMH" in u or "MPH" in u:
        return "SPEED"
    if "BOOST" in u or "TURBO" in u:
        return "BOOST"
    if "FUELP" in u or "FUEL_P" in u or "FUEL_PRESS" in u:
        return "FUELP"
    if "FUEL" in u:
        return "FUEL"
    if "WATER" in u or "COOLANT" in u or "TEMP" in u:
        return "WATER"
    if "OILP" in u or "OIL_P" in u or "OIL_PRESS" in u:
        return "OILP"
    if "OIL" in u:
        return "OILT"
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
    # Direct dummy parent ONLY (avoid pulling entire interior hierarchies via a high ancestor!)
    par = kn5.nodes[node.parent] if (node.parent is not None and 0 <= node.parent < len(kn5.nodes)) else None
    par_up = par.name.upper() if (par is not None and par.num_tris == 0 and len(par.children) <= 3) else ""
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

    # Reject exterior lamp/body parts & mirrors/glass/non-display structural materials immediately
    if any(b in node_up or b in mat_up for b in (
        "EXT_", "HEADLIGHT", "TAILLIGHT", "REAR_LIGHT", "FRONT_LIGHT", "BRAKE_LIGHT", "REVERSE_LIGHT",
        "RAIN_LIGHT", "DRL", "BLINKER", "POS_LED", "MIRROR", "GLASS", "WINDOW", "WINDSCREEN", "WINDSHIELD",
        "CARBON", "ALCANTARA", "LEATHER", "SUEDE", "BELT", "SEAT", "CAGE", "DOOR", "FLOOR", "ROOF",
        "OVERLAY", "FUNDODATELA", "FUNDOTELA",
    )):
        if not any(ok in node_up for ok in ("RPM_LED", "RPMLED", "SHIFT_LED", "SHIFTLED", "LED_SLIP", "LED_LIMIT", "LRPM")):
            return ""
    has_explicit_lcd_tex = any(k in tx_d or k in tx_e for k in ("FT700", "SWDIPLAY", "SWDISPLAY", "MOTEC", "LCD"))
    if ("GLASS" in mat_up or "MIRROR" in mat_up or "OVERLAY" in mat_up or (
        sh_lw in ("kswindscreen", "ksperpixelat") and "LCD" not in mat_up and "DISPLAY" not in mat_up and not has_explicit_lcd_tex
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
    max_ext = float(ext.max())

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

    if name_l in warn_names or par_l in warn_names:
        return "WARN_LED"
    if name_l in rpm_led_names or par_l in rpm_led_names or name_l in rpm_serie_names or par_l in rpm_serie_names:
        if node.num_tris <= 220 and max_ext < 0.30:
            return "RPM_LED"
    if name_l in graph_pars or par_l in graph_pars:
        return "RPM_LED"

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

    # 4. Digital LCD Screen mesh (NOT housing/bezel!)
    in_disp_pars = (name_l in disp_pars or par_l in disp_pars) and max_ext >= 0.035
    lcd_name_hit = (
        any(k in node_up for k in (
            "GEO_DISPLAY", "DISPLAY_DATA", "DASH_DISPLAY", "DASH_LCD", "LCD_SCREEN",
            "STEER_DISPLAY", "STEER_LCD", "SWDISPLAY", "SW_DISPLAY", "WHEEL_DISPLAY", "MOTEC",
        ))
        or node_up in ("DISPLAY", "DASH", "SCREEN", "LCD", "TELA", "G_LCD", "RACELOGIC")
        or node_up.startswith(("TELAFT", "LCD_", "DISPLAY_", "SWDISPLAY"))
        or (node_up == "DEDOSTELA" and has_explicit_lcd_tex)
        or in_disp_pars
    )
    lcd_mat_hit = (
        any(k in mat_up for k in ("MOTEC", "LCD_SCREEN", "DASH_DISPLAY", "DISPLAY_DATA", "BDL_FT700", "INT_LCD"))
        or ("DISPLAY_RACELOGIC" in mat_up and (node_up.startswith("SWDISPLAY") or in_disp_pars or node_up == "RACELOGIC"))
    )
    if (lcd_name_hit or lcd_mat_hit) and not node_up.startswith(("ARROW_", "NEEDLE_")):
        # Reject structural 3D housing/bezel/mount meshes (e.g. `telaft.001` 371 tris `ksPerPixelReflection` `1.dds`)
        if any(b in node_up or b in mat_up for b in ("HOUSING", "BEZEL", "FRAME", "CASE", "BODY", "MOUNT", "PLASTIC", "RUBBER", "KNOB", "BUTTON", "SWITCH")):
            return ""
        has_lcd_mat = (
            "emissive" in sh_lw
            or bool(tx_e)
            or has_explicit_lcd_tex
            or any(k in mat_up + tx_d for k in ("LCD", "MOTEC", "FT700", "DISPLAY", "DASH"))
        )
        # Bezel heuristic: high-poly (>32 tris) non-emissive mesh with non-LCD name (`telaft.001` vs `telaft.002`)
        if node.num_tris > 32 and not ("emissive" in sh_lw or bool(tx_e) or has_explicit_lcd_tex or any(k in mat_up + tx_d for k in ("LCD", "MOTEC", "FT700", "DISPLAY"))):
            return ""
        # Non-tiny flat/curved screen check: reject >1.0m panels or >400 tris meshes (cockpit dashboards!)
        if max_ext < 0.65 and (node.num_tris <= 128 or (node_up in ("DISPLAY", "DASH", "LCD", "G_LCD") and has_lcd_mat)):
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


def _choose_ams2_shader(mat: Kn5Material, role: str, light_kind: str) -> str:
    sh = mat.shader.lower()
    if role == "DISPLAY_CPIT":
        return "hud_solid"
    if _is_mirror_glass(mat):
        return "mirror"
    if role == "LIGHTS" and light_kind:
        return "vehicles_basic_lights"
    if role.startswith("WHEEL_BLUR_"):
        return "wheels_translucent" if (mat.blend_mode == 1 or mat.alpha_tested) else "wheels"
    if role.startswith("WHEEL_") or role.startswith("TYRE_"):
        return "wheels"
    if role.startswith("DISC_"):
        return "wheels_disc"
    if sh in ("kswindscreen", "ksbrokenglass") or role in ("WINDOWS_LODA", "WINDOWS_CPIT") or _is_glass(mat.name, mat):
        return "glass"
    if role == "WIPER" and any(k in mat.name.lower() for k in ("wiper", "black", "plastic", "rubber")):
        return "bodywork_plastic"
    if role in ("BODY", "BONNET", "REARWING") and _is_paint(mat.name, mat):
        return "bodywork2"
    if _is_carbon(mat.name, mat):
        return "bodywork_carbon_cpit" if "CPIT" in role else "bodywork_carbon"
    if role in ("BODY", "BONNET", "REARWING") and _is_ext_plastic(mat):
        return "bodywork_plastic"
    if _is_alcantara(mat):
        return "vehicles_basic_alcantara"
    if _is_chrome(mat):
        return "vehicles_basic_chrome"
    if _is_int_plastic(mat, role):
        return "vehicles_basic_plastic"
    if mat.alpha_tested or sh.endswith("_at") or "_at_" in sh or sh == "ksperpixelat":
        return "vehicles_basic_alphatest"
    if mat.blend_mode == 1 or sh == "ksperpixelalpha":
        return "vehicles_basic_translucent"
    return "vehicles_basic"


def _wheel_mesh_kind(node_name: str, anc_upper: list, mat: Kn5Material) -> tuple[bool, bool]:
    """Return `(is_tyre, is_blur)` for a mesh inside a `WHEEL_*` subtree."""
    sh_l = mat.shader.lower()
    tex_names_u = " ".join(str(tn).upper() for _, _, tn in (mat.tex_maps or []))
    is_tyre = (sh_l == "kstyres") or (
        any(k in (node_name + " " + mat.name).upper() for k in ("TYRE", "TIRE"))
        and "RIM" not in (node_name + " " + mat.name).upper()
    )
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


def classify_kn5(kn5: Kn5File, ac_data: dict = None, overrides: dict = None, ground_y_offset: float | None = None) -> ClassificationPlan:
    """Classify every mesh node in `kn5` into AMS 2 roles and extract vehicle geometry."""
    ac_data = ac_data or {}
    overrides = overrides or {}
    y_off = float(ground_y_offset) if ground_y_offset is not None else _estimate_ground_y_offset(kn5)
    kn5.apply_vertical_offset(y_off)
    ac_lights = ac_data.get("lights") or {}
    ac_gauges = ac_data.get("analog_gauges") or {}
    ov_nodes = {k.lower(): v for k, v in (overrides.get("nodes") or {}).items()}
    ov_mats = {k.lower(): v for k, v in (overrides.get("materials") or {}).items()}
    ov_lights = {k.lower(): v for k, v in (overrides.get("lights") or {}).items()}

    warnings = []
    # 1. Discover wheel dummies & steering pivot from AC node tree
    wheel_centres_ac = {}
    for ac_name, corner in (("WHEEL_LF", "FL"), ("WHEEL_RF", "FR"), ("WHEEL_LR", "RL"), ("WHEEL_RR", "RR")):
        d = kn5.find_dummy(ac_name)
        if d is not None:
            wheel_centres_ac[corner] = tuple(float(x) for x in d.world_matrix[3, :3])

    steer_dummy = kn5.find_dummy("STEER_HR", "STEER_LR")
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

        role = ""
        light_kind = ""
        corner = ""

        # Skip helper / collider / driver / inactive damage glass nodes
        if any(any(pat in nm for pat in SKIP_NODE_PATTERNS) for nm in all_upper):
            role = "SKIP"

        # User explicit node override
        if not role and node.name.lower() in ov_nodes:
            role = ov_nodes[node.name.lower()].upper()

        # Check wheel / disc / susp subtrees first
        if not role:
            wheel_anc = next((a for a in all_upper if re.match(r"^WHEEL_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            disc_anc = next((a for a in all_upper if re.match(r"^DISC_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            susp_anc = next((a for a in all_upper if re.match(r"^(SUSP|HUB)_(LF|RF|LR|RR|FL|FR|RL|RR)$", a)), None)
            if wheel_anc:
                tok = wheel_anc.split("_")[-1]
                corner = CORNER_TOKENS.get(tok, tok)
                is_tyre, is_blur = _wheel_mesh_kind(node.name, anc_upper, mat)
                if is_tyre:
                    role = f"TYRE_{corner}"
                    tyre_pts.setdefault(corner, []).append(wp)
                elif is_blur:
                    role = f"WHEEL_BLUR_{corner}"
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
                # Calipers / wheel hubs stay in CALIPER_<corner>; wide open-wheel wishbones stay in BODY
                wc = wheel_centres_ac.get(corner)
                if wc is not None and math.dist(centroid, wc) > 0.42 and not any("CALIP" in n or "HUB" in n for n in all_upper):
                    role = "BODY"
                else:
                    role = f"CALIPER_{corner}"

        # Check steering wheel, needles, displays, cockpit HR/LR
        if not role:
            in_cpit_hr = "COCKPIT_HR" in anc_upper
            in_cpit_lr = "COCKPIT_LR" in anc_upper
            in_steer_hr = "STEER_HR" in anc_upper or node.name.upper().startswith("STEER_HR")
            in_steer_lr = "STEER_LR" in anc_upper or node.name.upper().startswith("STEER_LR")
            arrow_anc = next(
                (
                    a for a in anc
                    if a.name.upper().startswith((
                        "ARROW_", "NEEDLE_", "GAUGE_NEEDLE", "TACH_NEEDLE",
                        "RPM_NEEDLE", "SPEED_NEEDLE", "BOOST_NEEDLE",
                    )) or a.name.lower() in ac_gauges
                ),
                None,
            )
            if arrow_anc is not None and (_is_glass(node.name, mat) or "GLASS" in node.name.upper()):
                arrow_anc = None
            _steer_anc = next(
                (a for a in anc if a.name.upper() in ("STEER_HR", "STEER_LR", "STEERING_WHEEL", "STEERINGWHEEL", "STEERING", "STEER", "SW") or ("STEER" in a.name.upper() and "WHEEL" in a.name.upper()) or "VOLANTE" in a.name.upper()),
                None,
            )
            # Analog needles ALWAYS take priority over display heuristics (`INT_DISPLAY_SelfIllum`!)
            _disp_kind = "" if arrow_anc is not None else classify_display_node(kn5, node, ac_data=ac_data)
            # Never pull low-poly exterior LODA cockpit nodes (`COCKPIT_LR` / `STEER_LR`) into `DISPLAY_CPIT` when HR exists
            is_lr_only = has_cpit_hr and (in_cpit_lr or in_steer_lr) and not (in_cpit_hr or in_steer_hr)
            # Steering-wheel-mounted displays/LEDs stay inside STEERINGWHEEL_CPIT so they rotate with the wheel
            is_display_mesh = bool(_disp_kind) and (_steer_anc is None) and (not is_lr_only)
            in_int_fallback = (not has_cpit_hr) and (
                mat.name.upper().startswith("INT_")
                or any(k in node.name.upper() for k in ("COCKPIT", "CINTURE", "BANCO"))
                or any(any(pat in a for pat in ("BDL_FT_700", "CINTURE", "PDAIS")) for a in anc_upper)
                or mat.name.lower() in ("rollcage",)
            )
            if (in_cpit_hr or in_steer_hr or in_cpit_lr or in_steer_lr or in_int_fallback) and mat.name.upper() in _INVISIBLE_ANCHOR_MATS:
                # Invisible AC `digital_instruments.ini` text-anchor quads (`TRANSPARENTE`, e.g. Ginetta `GEAR`..`PRR`)
                role = "SKIP"
            elif is_display_mesh:
                role = "DISPLAY_CPIT"
            elif in_steer_hr:
                role = "STEERINGWHEEL_CPIT"
            elif in_steer_lr:
                role = "STEERINGWHEEL_LODA"
            elif arrow_anc is not None:
                _gk_anc = _gauge_kind([arrow_anc.name])
                gk = ac_gauges.get(arrow_anc.name.lower(), {}).get("kind") or (_gk_anc if _gk_anc != "AUX" else _gauge_kind([node.name]))
                role = f"NEEDLE_{gk}_CPIT"
                needle_pivots_ac.setdefault(role, arrow_anc.world_matrix.copy())
            elif in_cpit_hr or in_int_fallback:
                role = "WINDOWS_CPIT" if _is_glass(node.name, mat) else "INTERIOR_CPIT"
            elif in_cpit_lr:
                role = "INTERIOR_LODA"

        # Check wipers
        if not role and any("WIPER" in n for n in all_upper):
            role = "WIPER"

        # Check lights (explicit override -> lights.ini -> shader/name heuristics)
        if not role:
            if node.name.lower() in ov_lights:
                light_kind = ov_lights[node.name.lower()].upper()
                role = "LIGHTS"
            elif mat.name.lower() in ov_lights:
                light_kind = ov_lights[mat.name.lower()].upper()
                role = "LIGHTS"
            else:
                lk = _classify_light(node.name, anc_names, mat, centroid, ac_lights)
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
        if mat.name.lower() in ov_mats:
            ams2_sh = ov_mats[mat.name.lower()]
        else:
            ams2_sh = _choose_ams2_shader(mat, role, light_kind)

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

    # Detect dedicated interior/exterior mirror & rear-camera quads (`MIRRORFT`, `CMIRROR`)
    dash_lcd_boxes = [_aabb_world(a) for a in by_role.get("DISPLAY_CPIT", []) if classify_display_node(kn5, a.node_idx, ac_data=ac_data) == "LCD"]
    for a in assignments:
        if a.role == "SKIP":
            continue
        nu = a.node_name.upper()
        if a.tris <= 96 and nu.startswith(("MIRROR", "CMIRROR", "LMIRROR", "RMIRROR", "REARCAM", "REAR_CAM")):
            mirror_nodes.add(a.node_idx)
            a.ams2_shader = "mirror"
            if a.role in ("INTERIOR_CPIT", "INTERIOR_LODA") and dash_lcd_boxes:
                mlo, mhi = _aabb_world(a)
                mcz = 0.5 * float(mlo[2] + mhi[2])
                for dlo, dhi in dash_lcd_boxes:
                    dcz = 0.5 * float(dlo[2] + dhi[2])
                    ix = max(0.0, min(float(mhi[0]), float(dhi[0])) - max(float(mlo[0]), float(dlo[0])))
                    iy = max(0.0, min(float(mhi[1]), float(dhi[1])) - max(float(mlo[1]), float(dlo[1])))
                    if ix * iy > 1e-4 and abs(mcz - dcz) < 0.025:
                        display_z_nudges[a.node_idx] = max(display_z_nudges.get(a.node_idx, 0.0), 0.0018)

    # Pick winning AMS 2 shader per material id (prefer specialized shaders like mirror/lights/glass/wheels/bodywork2)
    priority = {
        "mirror": 10, "hud_solid": 10, "vehicles_basic_lights": 9, "wheels_disc": 8, "wheels_translucent": 8,
        "wheels": 7, "glass": 7, "bodywork2": 6, "bodywork_carbon": 5, "bodywork_carbon_cpit": 5,
        "bodywork_plastic": 5, "vehicles_basic_alphatest": 4, "vehicles_basic_translucent": 4, "vehicles_basic": 1,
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

    # Convert wheel centres AC (x, y, z) -> AMS 2 (x, y, -z)
    wheel_centres_ams2 = {c: (p[0], p[1], -p[2]) for c, p in wheel_centres_ac.items()}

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

    # Drive side (LHD / RHD / CENTER) & estimated cockpit eye position in AMS 2 space
    drive_side = "LHD"
    eye_ams2 = (0.34, 1.02, 0.05)
    ac_specs = dict(ac_data.get("specs") or {})
    if steer_pivot_ac is not None:
        sx, sy, sz = (float(v) for v in steer_pivot_ac[3, :3])
        if sx > 0.12:
            drive_side = "LHD"
        elif sx < -0.12:
            drive_side = "RHD"
        else:
            drive_side = "CENTER"
        # In AMS 2: steer is at (sx, sy, -sz); driver eye is ~0.26m above and ~0.48m behind (+Z) the wheel
        eye_ams2 = (round(sx, 3), round(sy + 0.26, 3), round(-sz + 0.48, 3))
    if "eye_ac" in ac_specs:
        ex, ey, ez = ac_specs["eye_ac"]
        eye_ams2 = (round(ex, 3), round(ey + kn5.y_offset_applied, 3), round(-ez, 3))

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
        display_z_nudges=display_z_nudges,
        warnings=warnings,
    )
