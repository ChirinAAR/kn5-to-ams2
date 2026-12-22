"""Optional reader for Assetto Corsa car `data/` and `data.acd` configuration files.

When an AC car folder (containing `data.acd` or `data/*.ini`) sits alongside the `.kn5` or is passed
explicitly via `--ac-dir`, this module extracts:
  - `lights.ini`            -> exact mesh-name -> light role (HEADLIGHT, BRAKE, TAIL, REVERSE, RAIN)
  - `lods.ini`              -> LOD 0..3 `.kn5` filenames and distance cutoffs
  - `car.ini`               -> total mass, CG, screen name, cockpit eye/graphics offset
  - `driver3d.ini`          -> driver model position, steer/shift animations, hidden driver objects
  - `mirrors.ini`           -> exact mirror mesh names
  - `blurred_objects.ini`   -> static vs blurred wheel mesh names and speed thresholds
  - `suspensions.ini`       -> wheelbase, front/rear track, basey
  - `tyres.ini`             -> front/rear tyre width, radius, rim radius (for AMS 2 `tyre_size`)
  - `engine.ini` / `power.lut` -> rev limit and torque curve (for ams2kit Specs)
  - `drivetrain.ini`        -> drive type (RWD/FWD/AWD), gear ratios, final drive
  - `analog_instruments.ini` -> gauge needle names (`ARROW_*`) and min/max angles
  - `digital_instruments.ini` -> digital displays, LEDs, RPM series
  - `extension/ext_config.ini` -> CSP model/shader/material/emissive/display/mirror overrides
"""
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path


def _clean_ini_text(text: str) -> str:
    if not text:
        return ""
    return text.lstrip("\ufeff").replace("\x00", "")


def _parse_ini_text(text: str) -> list:
    """Parse AC INI text preserving repeated section names as [(section, {key: val}), ...]."""
    sections = []
    cur_sec = None
    cur_map = {}
    for raw in _clean_ini_text(text).splitlines():
        # Strip inline `;` or `//` comments
        line = re.split(r";|//", raw, maxsplit=1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and "]" in line:
            if cur_sec is not None:
                sections.append((cur_sec, cur_map))
            cur_sec = line[1:line.index("]")].strip().upper()
            cur_map = {}
        elif "=" in line and cur_sec is not None:
            k, v = line.split("=", 1)
            cur_map[k.strip().upper()] = v.strip()
    if cur_sec is not None:
        sections.append((cur_sec, cur_map))
    return sections


def _parse_csp_ini_text(text: str) -> list:
    """Parse CSP `ext_config.ini` preserving repeated sections AND repeated keys as [(section, [(key, val), ...]), ...]."""
    sections = []
    cur_sec = None
    cur_items = []
    for raw in _clean_ini_text(text).splitlines():
        line = re.split(r";|//", raw, maxsplit=1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and "]" in line:
            if cur_sec is not None:
                sections.append((cur_sec, cur_items))
            cur_sec = line[1:line.index("]")].strip().upper()
            cur_items = []
        elif "=" in line and cur_sec is not None:
            k, v = line.split("=", 1)
            cur_items.append((k.strip().upper(), v.strip()))
    if cur_sec is not None:
        sections.append((cur_sec, cur_items))
    return sections


def _parse_ini(path: Path) -> list:
    """Parse AC INI file preserving repeated section names as [(section, {key: val}), ...]."""
    return _parse_ini_text(path.read_text(encoding="utf-8", errors="replace"))


def _floats(s: str):
    return [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", s or "")]


def _parse_lut_text(text: str) -> list:
    rows = []
    for raw in (text or "").splitlines():
        line = raw.split(";")[0].strip()
        if "|" in line:
            a, b = line.split("|", 1)
            try:
                rows.append([float(a.strip()), float(b.strip())])
            except ValueError:
                pass
    return rows


def _parse_lut(path: Path) -> list:
    return _parse_lut_text(path.read_text(encoding="utf-8", errors="replace"))


def _derive_acd_key(folder_name: str) -> bytes:
    """Derive standard Assetto Corsa 8-part `data.acd` key from lowercase car folder name."""
    chars = [ord(c) for c in (folder_name or "").lower()]
    if not chars:
        return b"0-0-0-0-0-0-0-0"

    def s32(x: int) -> int:
        x &= 0xFFFFFFFF
        return x - 0x100000000 if (x & 0x80000000) else x

    def cdiv(a: int, b: int) -> int:
        return int(a / b) if b else 0

    def cmod(a: int, b: int) -> int:
        return a - cdiv(a, b) * b if b else 0

    p1 = sum(chars) & 0xFF
    p2 = 0
    for i in range(0, len(chars) - 1, 2):
        p2 = s32(p2 * chars[i]) - chars[i + 1]
    p2 &= 0xFF
    p3 = 0
    for i in range(1, len(chars) - 3, 3):
        p3 = cdiv(s32(p3 * chars[i]), chars[i + 1] + 0x1B) - 0x1B - chars[i - 1]
    p3 &= 0xFF
    p4 = (0x1683 - sum(chars[1:])) & 0xFF
    p5 = 0x42
    for i in range(1, len(chars) - 4, 4):
        p5 = s32(s32((chars[i] + 0xF) * p5) * (chars[i - 1] + 0xF)) + 0x16
    p5 &= 0xFF
    p6 = (0x65 - sum(chars[0:max(len(chars) - 2, 0):2])) & 0xFF
    p7 = 0xAB
    for i in range(0, len(chars) - 2, 2):
        p7 = cmod(p7, chars[i])
    p7 &= 0xFF
    p8 = 0xAB
    for i in range(0, len(chars) - 1):
        p8 = cdiv(p8, chars[i]) + chars[i + 1]
    p8 &= 0xFF
    return f"{p1}-{p2}-{p3}-{p4}-{p5}-{p6}-{p7}-{p8}".encode("ascii")


def _acd_tool_path() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    cand = root / "tools" / "acd_file" / "acd_file.exe"
    return cand if cand.is_file() else None


def _decode_ini_bytes(raw_bytes: bytes) -> str:
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return _clean_ini_text(raw_bytes.decode("utf-16", errors="replace"))
    return _clean_ini_text(raw_bytes.decode("utf-8-sig", errors="replace"))


def unpack_acd_with_tool(acd_path: Path, folder_hint: str = None) -> dict:
    """Fallback `data.acd` extractor invoking bundled `tools/acd_file/acd_file.exe` inside an isolated temp folder."""
    ap = Path(acd_path)
    tool = _acd_tool_path()
    if not ap.is_file() or tool is None:
        return {}
    car_folder = (folder_hint or ap.parent.name or "car").strip() or "car"
    try:
        with tempfile.TemporaryDirectory(prefix="acd_unpack_") as tmp:
            work_dir = Path(tmp) / car_folder
            work_dir.mkdir(parents=True, exist_ok=True)
            tmp_acd = work_dir / "data.acd"
            shutil.copy2(ap, tmp_acd)
            subprocess.run(
                [str(tool), str(tmp_acd)],
                cwd=str(work_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            out_dir = work_dir / "data"
            if not out_dir.is_dir():
                return {}
            files = {}
            for fp in sorted(out_dir.iterdir()):
                if fp.is_file():
                    files[fp.name.lower()] = _decode_ini_bytes(fp.read_bytes())
            return files
    except Exception:
        return {}


def unpack_acd(acd_path: Path, folder_hint: str = None) -> dict:
    """Decrypt an Assetto Corsa `data.acd` archive in memory into `{filename_lower: text_str}`."""
    ap = Path(acd_path)
    if not ap.is_file():
        return {}
    raw = ap.read_bytes()
    if len(raw) < 16:
        return {}

    candidates = []
    if folder_hint:
        candidates.append(folder_hint)
    if ap.parent.name not in candidates:
        candidates.append(ap.parent.name)
    for kp in ap.parent.glob("*.kn5"):
        if kp.stem not in candidates:
            candidates.append(kp.stem)

    for cand in candidates:
        key = _derive_acd_key(cand)
        if not key:
            continue
        off = 8 if (len(raw) >= 8 and struct.unpack_from("<i", raw, 0)[0] < 0) else 0
        files = {}
        ok = True
        while off + 4 <= len(raw):
            nlen, = struct.unpack_from("<I", raw, off)
            off += 4
            if nlen == 0 or nlen > 256 or off + nlen + 4 > len(raw):
                ok = False
                break
            try:
                fname = raw[off:off + nlen].decode("latin-1")
            except Exception:
                ok = False
                break
            off += nlen
            flen, = struct.unpack_from("<I", raw, off)
            off += 4
            if off + flen * 4 > len(raw):
                ok = False
                break
            ints = struct.unpack_from(f"<{flen}I", raw, off)
            off += flen * 4
            kl = len(key)
            dec = bytes(((b - key[i % kl]) & 0xFF) for i, b in enumerate(ints))
            files[fname.lower()] = _decode_ini_bytes(dec)
        if ok and files:
            sample_txt = files.get("car.ini") or files.get("engine.ini") or next(iter(files.values()), "")
            if "[" in sample_txt and "=" in sample_txt:
                return files

    for cand in candidates:
        tool_files = unpack_acd_with_tool(ap, folder_hint=cand)
        if tool_files:
            sample_txt = tool_files.get("car.ini") or tool_files.get("engine.ini") or next(iter(tool_files.values()), "")
            if "[" in sample_txt and "=" in sample_txt:
                return tool_files
    return {}


def _norm_rgb(vals, default=(255, 255, 255), brighten=False) -> tuple:
    if not vals or len(vals) < 3:
        return default
    r, g, b = float(vals[0]), float(vals[1]), float(vals[2])
    mx = max(r, g, b)
    if 0.0 < mx <= 1.0:
        r, g, b = r * 255.0, g * 255.0, b * 255.0
        mx = max(r, g, b)
    if brighten and 0.0 < mx < 210.0:
        scale = 255.0 / mx
        r, g, b = r * scale, g * scale, b * scale
    return (
        int(min(max(round(r), 0), 255)),
        int(min(max(round(g), 0), 255)),
        int(min(max(round(b), 0), 255)),
    )


def _split_csv(val: str) -> list[str]:
    return [p.strip() for p in (val or "").split(",") if p.strip()]


def _parse_bool(val: str, default=None):
    s = (val or "").strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def parse_lods_ini(text: str, base_dir=None) -> dict:
    """Parse AC `lods.ini` into `{lods: [...], lod_0: dict|None, cockpit_hr_distance: float|None}`."""
    base = Path(base_dir) if base_dir else None
    lods = []
    cockpit_hr_dist = None
    for sec, kv in _parse_ini_text(text):
        if sec == "COCKPIT_HR" and "DISTANCE_SWITCH" in kv:
            v = _floats(kv["DISTANCE_SWITCH"])
            if v:
                cockpit_hr_dist = float(v[0])
        elif sec.startswith("LOD_") and kv.get("FILE"):
            fname = kv["FILE"].strip()
            try:
                idx = int(sec.split("_", 1)[1])
            except Exception:
                idx = len(lods)
            fp = (base / fname) if base else Path(fname)
            in_v = _floats(kv.get("IN", "0"))
            out_v = _floats(kv.get("OUT", "0"))
            lods.append({
                "index": idx,
                "section": sec,
                "filename": fname,
                "file": str(fp),
                "in": float(in_v[0]) if in_v else 0.0,
                "out": float(out_v[0]) if out_v else 0.0,
                "is_collider": "collider" in fname.lower(),
            })
    lods.sort(key=lambda e: e["index"])
    lod_0 = next((e for e in lods if e["index"] == 0 and not e["is_collider"]), None)
    if lod_0 is None:
        lod_0 = next((e for e in lods if not e["is_collider"]), None)
    return {"lods": lods, "lod_0": lod_0, "cockpit_hr_distance": cockpit_hr_dist}


def parse_car_ini(text: str) -> dict:
    """Parse AC `car.ini` extracting mass, screen name, eye position, graphics offset, and steer lock."""
    specs = {"graphics_offset": [0.0, 0.0, 0.0], "graphics_pitch_deg": 0.0}
    eye_fallback = None
    for sec, kv in _parse_ini_text(text):
        if sec == "BASIC" and "TOTALMASS" in kv:
            v = _floats(kv["TOTALMASS"])
            if v:
                specs["mass_kg"] = float(v[0])
        elif sec == "INFO" and "SCREEN_NAME" in kv:
            specs["display_name"] = kv["SCREEN_NAME"]
        elif sec == "GRAPHICS":
            if "DRIVEREYES" in kv:
                v = _floats(kv["DRIVEREYES"])
                if len(v) >= 3:
                    specs["eye_ac"] = [float(v[0]), float(v[1]), float(v[2])]
            if "BONNET_CAMERA_POS" in kv:
                v = _floats(kv["BONNET_CAMERA_POS"])
                if len(v) >= 3:
                    specs["bonnet_cam_ac"] = [float(v[0]), float(v[1]), float(v[2])]
            if "BUMPER_CAMERA_POS" in kv:
                v = _floats(kv["BUMPER_CAMERA_POS"])
                if len(v) >= 3:
                    specs["bumper_cam_ac"] = [float(v[0]), float(v[1]), float(v[2])]
            if "ON_BOARD_PITCH_ANGLE" in kv:
                v = _floats(kv["ON_BOARD_PITCH_ANGLE"])
                if v:
                    specs["onboard_pitch_deg"] = float(v[0])
            if "EYE_POSITION" in kv:
                v = _floats(kv["EYE_POSITION"])
                if len(v) >= 3:
                    eye_fallback = [float(v[0]), float(v[1]), float(v[2])]
            if "GRAPHICS_OFFSET" in kv:
                v = _floats(kv["GRAPHICS_OFFSET"])
                if len(v) >= 3:
                    specs["graphics_offset"] = [float(v[0]), float(v[1]), float(v[2])]
            if "GRAPHICS_PITCH_ROTATION" in kv:
                v = _floats(kv["GRAPHICS_PITCH_ROTATION"])
                if v:
                    specs["graphics_pitch_deg"] = float(v[0])
            if "STEER_LOCK" in kv:
                v = _floats(kv["STEER_LOCK"])
                if v:
                    specs["steer_lock_deg"] = float(v[0])
        elif sec == "CAMERA" and "EYE_POSITION" in kv and eye_fallback is None:
            v = _floats(kv["EYE_POSITION"])
            if len(v) >= 3:
                eye_fallback = [float(v[0]), float(v[1]), float(v[2])]
    if "eye_ac" not in specs and eye_fallback is not None:
        specs["eye_ac"] = eye_fallback
    return specs


def parse_driver_knh(data: bytes) -> dict:
    """Parse AC binary `driver_base_pos.knh` and extract world-space rig bone coordinates.

    Returns a dict with available keys among `head_ac`, `hips_ac`, `hand_l_ac`, `hand_r_ac`,
    `hands_mid_ac`, `foot_l_ac`, and `foot_r_ac` in AC KN5 coordinates `(+X left, +Y up, +Z front)`.
    """
    if not data or len(data) < 72:
        return {}
    import numpy as np

    bones: dict[str, list[float]] = {}
    pos = 0
    end = len(data)

    def _walk(parent_m, depth: int = 0) -> None:
        nonlocal pos
        if depth > 128 or pos + 4 > end:
            raise ValueError("knh truncated")
        nlen, = struct.unpack_from("<I", data, pos)
        pos += 4
        if nlen == 0 or nlen > 256 or pos + nlen + 68 > end:
            raise ValueError("knh bad node length")
        name = data[pos:pos + nlen].decode("utf-8", errors="replace")
        pos += nlen
        mat = np.array(struct.unpack_from("<16f", data, pos), dtype=np.float64).reshape(4, 4)
        pos += 64
        world_m = mat @ parent_m
        bones[name] = [float(world_m[3, 0]), float(world_m[3, 1]), float(world_m[3, 2])]
        nchild, = struct.unpack_from("<I", data, pos)
        pos += 4
        if nchild > 1024:
            raise ValueError("knh bad child count")
        for _ in range(nchild):
            _walk(world_m, depth + 1)

    try:
        _walk(np.eye(4, dtype=np.float64))
    except Exception:
        if not bones:
            return {}

    low_map = {k.lower(): v for k, v in bones.items()}

    def _pick(*targets: str):
        for t in targets:
            tl = t.lower()
            if tl in low_map:
                return low_map[tl]
        for t in targets:
            suf = t.lower().split(":")[-1]
            for kl, v in low_map.items():
                if kl.endswith(":" + suf) or kl == suf or kl.endswith("_" + suf):
                    return v
        return None

    out: dict = {}
    head = _pick("DRIVER:RIG_Head", "RIG_Head")
    hips = _pick("DRIVER:RIG_Pelvis", "RIG_Pelvis", "RIG_Hips")
    hand_l = _pick("DRIVER:RIG_HAND_L", "RIG_HAND_L")
    hand_r = _pick("DRIVER:RIG_HAND_R", "RIG_HAND_R")
    foot_l = _pick("DRIVER:RIG_FOOT_L", "RIG_FOOT_L")
    foot_r = _pick("DRIVER:RIG_FOOT_R", "RIG_FOOT_R")
    if head is not None:
        out["head_ac"] = list(head)
    if hips is not None:
        out["hips_ac"] = list(hips)
    if hand_l is not None:
        out["hand_l_ac"] = list(hand_l)
    if hand_r is not None:
        out["hand_r_ac"] = list(hand_r)
    if hand_l is not None and hand_r is not None:
        out["hands_mid_ac"] = [
            0.5 * (hand_l[0] + hand_r[0]),
            0.5 * (hand_l[1] + hand_r[1]),
            0.5 * (hand_l[2] + hand_r[2]),
        ]
    if foot_l is not None:
        out["foot_l_ac"] = list(foot_l)
    if foot_r is not None:
        out["foot_r_ac"] = list(foot_r)
    return out


def parse_driver3d_ini(text: str) -> dict:
    """Parse AC `driver3d.ini` for driver model, world offset position, animations, and hidden objects."""
    out = {
        "model": "",
        "position": None,
        "steer_animation": "",
        "steer_lock": None,
        "shift_animation": "",
        "hide_objects": [],
    }
    for sec, kv in _parse_ini_text(text):
        if sec == "MODEL":
            if kv.get("NAME"):
                out["model"] = kv["NAME"].strip()
            if kv.get("POSITION"):
                v = _floats(kv["POSITION"])
                if len(v) >= 3:
                    out["position"] = [float(v[0]), float(v[1]), float(v[2])]
        elif sec == "STEER_ANIMATION":
            if kv.get("NAME"):
                out["steer_animation"] = kv["NAME"].strip()
            if kv.get("LOCK"):
                v = _floats(kv["LOCK"])
                if v:
                    out["steer_lock"] = float(v[0])
        elif sec == "SHIFT_ANIMATION":
            if kv.get("NAME"):
                out["shift_animation"] = kv["NAME"].strip()
        elif sec.startswith("HIDE_OBJECT") and kv.get("NAME"):
            out["hide_objects"].append(kv["NAME"].strip().lower())
    return out


def parse_lights_ini(text: str) -> dict:
    """Parse AC `lights.ini` preserving `[LIGHT_*]` vs `[BRAKE_*]` entries and combined brake/tail sets."""
    lights = {}
    entries = []
    seen_flags = {}  # name_lower -> {'light': bool, 'brake': bool, 'reverse': bool, 'rain': bool}
    for sec, kv in _parse_ini_text(text):
        name = kv.get("NAME", "").strip()
        if not name:
            continue
        nl = name.lower()
        color = _floats(kv.get("COLOR", ""))
        fl = seen_flags.setdefault(nl, {"light": False, "brake": False, "reverse": False, "rain": False})
        is_light = False
        is_brake = False
        if sec.startswith("BRAKE"):
            role = "BRAKE"
            is_brake = True
            fl["brake"] = True
        elif "REVERSE" in sec or "REV" in name.upper():
            role = "REVERSE"
            fl["reverse"] = True
        elif "RAIN" in sec or "RAIN" in name.upper():
            role = "RAIN"
            fl["rain"] = True
        elif sec.startswith("LIGHT"):
            is_light = True
            fl["light"] = True
            if len(color) >= 3 and color[0] > max(color[1], color[2]) * 2.2:
                role = "TAIL"
            else:
                role = "HEADLIGHT"
        else:
            continue
        entries.append({
            "section": sec,
            "name": name,
            "name_lower": nl,
            "role": role,
            "color": color[:4],
            "is_light": is_light,
            "is_brake": is_brake,
            "source": "lights.ini",
        })
        # Combined LIGHT+BRAKE keeps BRAKE priority in flat `lights` map while preserving `is_light` in `light_entries`
        if nl not in lights or role == "BRAKE":
            lights[nl] = role
    combined = {nl for nl, fl in seen_flags.items() if fl["light"] and fl["brake"]}
    return {"lights": lights, "entries": entries, "combined_brake_lights": combined}


def parse_mirrors_ini(text: str) -> dict:
    """Parse AC `mirrors.ini` into mirror entries and lowercase mesh name set."""
    mirrors = []
    names = set()
    for sec, kv in _parse_ini_text(text):
        if sec.startswith("MIRROR") and kv.get("NAME"):
            nm = kv["NAME"].strip()
            mirrors.append({"section": sec, "name": nm, "name_lower": nm.lower(), "flip": kv.get("FLIP", "")})
            names.add(nm.lower())
    return {"mirrors": mirrors, "mirror_names": names}


def parse_blurred_objects_ini(text: str) -> dict:
    """Parse AC `blurred_objects.ini` separating moving blur meshes from static low-speed meshes."""
    objs = []
    blurred = set()
    static_wheels = set()
    for sec, kv in _parse_ini_text(text):
        if sec.startswith("OBJECT") and kv.get("NAME"):
            nm = kv["NAME"].strip()
            nl = nm.lower()
            min_sp = _floats(kv.get("MIN_SPEED", "0"))
            max_sp = _floats(kv.get("MAX_SPEED", "0"))
            w_idx = _floats(kv.get("WHEEL_INDEX", "-1"))
            mn = float(min_sp[0]) if min_sp else 0.0
            mx = float(max_sp[0]) if max_sp else 0.0
            wi = int(w_idx[0]) if w_idx else -1
            objs.append({
                "section": sec,
                "name": nm,
                "name_lower": nl,
                "min_speed": mn,
                "max_speed": mx,
                "wheel_index": wi,
            })
            if mn > 0.0:
                blurred.add(nl)
            elif mx > 0.0:
                static_wheels.add(nl)
    return {"objects": objs, "blurred_names": blurred, "static_wheel_names": static_wheels}


def _classify_ac_warn_led_kind(obj_name: str, led_type: str = "") -> str:
    """Classify an AC warning/status LED into `'pit'|'tc'|'abs'|'drs'|'lock'|'warn'`."""
    joined = f"{obj_name or ''} {led_type or ''}".lower()
    if any(k in joined for k in ("pit", "limit")):
        return "pit"
    if any(k in joined for k in ("drs", "flap")):
        return "drs"
    if "abs" in joined:
        return "abs"
    if any(k in joined for k in ("lock", "slip")):
        return "lock"
    if any(k in joined for k in ("tc", "traction")):
        return "tc"
    return "warn"


def parse_digital_instruments_ini(text: str) -> dict:
    """Parse AC `digital_instruments.ini` into items, parents, RPM LEDs/series, and primary display parent."""
    dig = {
        "items": [],
        "display_parents": [],
        "rpm_graph_parents": [],
        "rpm_leds": [],
        "rpm_series": [],
        "kers_leds": [],
        "warn_leds": [],
        "warn_led_kinds": {},
        "rpm_min": 0.0,
        "rpm_max": 0.0,
        "primary_display_parent": "",
    }
    di_secs = _parse_ini_text(text)
    if not di_secs:
        return dig

    disp_seen = set()
    graph_seen = set()
    parent_counts = {}
    rpm_leds_raw = []
    kers_seen = set()
    warn_seen = set()
    rpm_lo_cands, rpm_hi_cands = [], []
    for idx_s, (sec, kv) in enumerate(di_secs):
        su = sec.upper()
        if su.startswith("ITEM_"):
            parent = kv.get("PARENT", "").strip()
            typ = (kv.get("TYPE") or kv.get("TYPE_EXT") or "").strip().upper()
            text_val = kv.get("TEXT", "").strip()
            if not typ:
                pu = parent.upper()
                if text_val:
                    typ = "PLACE_HOLDER"
                elif "OILT" in pu or "OIL_TEMP" in pu:
                    typ = "OIL_TEMPERATURE"
                elif "OILP" in pu or "OIL_PRESS" in pu:
                    typ = "OIL_PRESS"
                elif "WATER" in pu or "ENG_TEMP" in pu:
                    typ = "WATER_TEMP"
                elif "FUEL" in pu:
                    typ = "FUEL"
                elif "GEAR" in pu:
                    typ = "GEAR"
                elif "SPEED" in pu:
                    typ = "SPEED"
                elif "RPM" in pu:
                    typ = "RPM"
                elif "LAP" in pu:
                    typ = "LAPTIME"
                elif "TURBO" in pu or "BOOST" in pu:
                    typ = "TURBO"
                elif "KERS" in pu or "ERS" in pu:
                    typ = "KERS"
                elif "BIAS" in pu or "BBAL" in pu:
                    typ = "BRAKE_BIAS"
                elif "DELTA" in pu or "DIFF" in pu:
                    typ = "PERF"
                elif "POS" in pu:
                    typ = "POSITION"
            if parent:
                pl = parent.lower()
                if "GRAPH" in typ or typ == "RPM_BAR":
                    if pl not in graph_seen:
                        graph_seen.add(pl)
                        dig["rpm_graph_parents"].append(parent)
                else:
                    if pl not in disp_seen:
                        disp_seen.add(pl)
                        dig["display_parents"].append(parent)
                    parent_counts[parent] = parent_counts.get(parent, 0) + 1
            pos_f = _floats(kv.get("POSITION", ""))
            pos_xyz = (
                float(pos_f[0]) if len(pos_f) >= 1 else 0.0,
                float(pos_f[1]) if len(pos_f) >= 2 else 0.0,
                float(pos_f[2]) if len(pos_f) >= 3 else 0.0,
            )
            sz_f = _floats(kv.get("SIZE", ""))
            w_f = _floats(kv.get("WIDTH", ""))
            h_f = _floats(kv.get("HEIGHT", ""))
            col_rgb = _norm_rgb(_floats(kv.get("COLOR", "")), default=(255, 255, 255))
            tyre_f = _floats(kv.get("TYRE_NUMBER", ""))
            r_min = float(_floats(kv["RPM_MIN"])[0]) if _floats(kv.get("RPM_MIN", "")) else 0.0
            r_max = float(_floats(kv["RPM_MAX"])[0]) if _floats(kv.get("RPM_MAX", "")) else 0.0
            if r_min > 0:
                rpm_lo_cands.append(r_min)
            if r_max > 0:
                rpm_hi_cands.append(r_max)
            dig["items"].append({
                "section": su,
                "parent": parent,
                "type": typ,
                "position": pos_xyz,
                "size": float(sz_f[0]) if sz_f else 0.014,
                "width": float(w_f[0]) if w_f else 0.0,
                "height": float(h_f[0]) if h_f else 0.0,
                "color": col_rgb,
                "align": (kv.get("ALIGN") or "CENTER").strip().upper(),
                "tyre_number": int(tyre_f[0]) if tyre_f else None,
                "text": text_val,
                "prefix": kv.get("PREFIX", ""),
                "postfix": kv.get("POSTFIX", ""),
                "units": (kv.get("UNITS") or "").strip().upper(),
                "font": (kv.get("FONT") or "").strip().lower(),
                "rpm_min": r_min,
                "rpm_max": r_max,
            })
        elif su.startswith("LED_"):
            obj = kv.get("OBJECT_NAME", "").strip()
            if not obj:
                continue
            ol = obj.lower()
            rpm_sw = float(_floats(kv["RPM_SWITCH"])[0]) if _floats(kv.get("RPM_SWITCH", "")) else None
            blink_sw = float(_floats(kv["BLINK_SWITCH"])[0]) if _floats(kv.get("BLINK_SWITCH", "")) else None
            led_col = _norm_rgb(_floats(kv.get("EMISSIVE") or kv.get("COLOR") or ""), default=(0, 230, 0), brighten=True)
            typ = (kv.get("TYPE") or "").strip().upper()
            is_warn = any(k in ol or k in typ.lower() for k in (
                "limit", "pit", "slip", "lock", "fuel", "water", "temp", "abs", "tc", "traction", "drs", "flag", "warn", "oil",
            ))
            if is_warn or rpm_sw is None:
                if ol not in warn_seen:
                    warn_seen.add(ol)
                    dig["warn_leds"].append(obj)
                dig["warn_led_kinds"][ol] = _classify_ac_warn_led_kind(obj, typ)
            else:
                rpm_leds_raw.append((rpm_sw, idx_s, {"name": obj, "rpm_switch": rpm_sw, "blink_switch": blink_sw, "color": led_col}))
                rpm_lo_cands.append(rpm_sw)
                if blink_sw and blink_sw < 25000.0:
                    rpm_hi_cands.append(blink_sw)
        elif "RPM_SERIE" in su or "RPM_SERIES" in su:
            pref = kv.get("PREFIX", "").strip()
            if not pref:
                continue
            si = int(float(_floats(kv.get("START_INDEX", "0"))[0])) if _floats(kv.get("START_INDEX", "")) else 0
            ei = int(float(_floats(kv.get("END_INDEX", "0"))[0])) if _floats(kv.get("END_INDEX", "")) else si
            rs = float(_floats(kv["RPM_START"])[0]) if _floats(kv.get("RPM_START", "")) else 0.0
            re_v = float(_floats(kv["RPM_END"])[0]) if _floats(kv.get("RPM_END", "")) else 0.0
            ser_col = _norm_rgb(_floats(kv.get("COLOR") or kv.get("EMISSIVE") or ""), default=(0, 0, 0), brighten=True)
            if rs > 0:
                rpm_lo_cands.append(rs)
            if re_v > 0:
                rpm_hi_cands.append(re_v)
            dig["rpm_series"].append({
                "prefix": pref,
                "start_idx": si,
                "end_idx": ei,
                "rpm_start": rs,
                "rpm_end": re_v,
                "color": ser_col if any(c > 0 for c in ser_col) else None,
                "names": [f"{pref}{i}" for i in range(si, ei + 1)],
            })
        elif su.startswith(("KERS_LOAD_SERIE", "KERS_INPUT_SERIE", "ERS_LOAD_SERIE", "ERS_INPUT_SERIE")):
            pref = kv.get("PREFIX", "").strip()
            if not pref:
                continue
            si = int(float(_floats(kv.get("START_INDEX", "0"))[0])) if _floats(kv.get("START_INDEX", "")) else 0
            ei = int(float(_floats(kv.get("END_INDEX", "0"))[0])) if _floats(kv.get("END_INDEX", "")) else si
            for i in range(si, ei + 1):
                nm = f"{pref}{i}"
                nl = nm.lower()
                if nl not in kers_seen:
                    kers_seen.add(nl)
                    dig["kers_leds"].append(nm)
        elif su.startswith(("DRS_AVAILABLE", "DRS_ENABLED")):
            obj = kv.get("OBJECT_NAME", "").strip()
            if obj:
                ol = obj.lower()
                if ol not in warn_seen:
                    warn_seen.add(ol)
                    dig["warn_leds"].append(obj)
                dig["warn_led_kinds"][ol] = "drs"
    rpm_leds_raw.sort(key=lambda t: (t[0], t[1]))
    dig["rpm_leds"] = [t[2] for t in rpm_leds_raw]
    if rpm_lo_cands:
        dig["rpm_min"] = min(rpm_lo_cands)
    if rpm_hi_cands:
        dig["rpm_max"] = max(rpm_hi_cands)
    if parent_counts:
        dig["primary_display_parent"] = max(
            parent_counts.items(),
            key=lambda kv: (
                1 if any(t in kv[0].upper() for t in ("STEER", "SW", "DASH", "DISPLAY", "MOTEC", "TELA")) else 0,
                kv[1],
            ),
        )[0]
    return dig


def parse_ext_config_ini(text: str, base_dir=None) -> dict:
    """Parse CSP `extension/ext_config.ini` overrides (models, shaders, materials, emissives, displays, mirrors)."""
    out = {
        "model_replacements": [],
        "shader_replacements": [],
        "material_adjustments": [],
        "emissives": [],
        "displays": [],
        "mirrors": [],
    }
    if not text:
        return out

    def _parse_prop_line(val: str):
        if "," not in val:
            return None
        name, rest = val.split(",", 1)
        pname = name.strip()
        nums = _floats(rest)
        if not pname or not nums:
            return None
        return pname, tuple(nums)

    def _parse_res_line(val: str):
        if "," not in val:
            return None
        slot, tex = val.split(",", 1)
        return slot.strip(), tex.strip()

    for sec, items in _parse_csp_ini_text(text):
        kv = {}
        multi = {}
        for k, v in items:
            kv[k] = v
            multi.setdefault(k, []).append(v)

        if sec.startswith("MODEL_REPLACEMENT"):
            hides = []
            for hval in multi.get("HIDE", []):
                hides.extend(_split_csv(hval))
            off = _floats(kv.get("OFFSET", ""))
            scl = _floats(kv.get("SCALE", ""))
            out["model_replacements"].append({
                "section": sec,
                "file": kv.get("FILE", "").strip(),
                "hide": hides,
                "insert": kv.get("INSERT", "").strip(),
                "insert_in": kv.get("INSERT_IN", "").strip(),
                "insert_after": kv.get("INSERT_AFTER", "").strip(),
                "offset": tuple(off[:3]) if len(off) >= 3 else (0.0, 0.0, 0.0),
                "scale": tuple(scl[:3]) if len(scl) >= 3 else (float(scl[0]) if len(scl) == 1 else 1.0),
            })
        elif sec.startswith("SHADER_REPLACEMENT"):
            meshes = []
            for mval in multi.get("MESHES", []):
                meshes.extend(_split_csv(mval))
            mats = []
            for mval in multi.get("MATERIALS", []):
                mats.extend(_split_csv(mval))
            props = {}
            textures = {}
            for k, vals in multi.items():
                if k.startswith("PROP"):
                    for v in vals:
                        pr = _parse_prop_line(v)
                        if pr:
                            props[pr[0]] = pr[1]
                elif k.startswith("RESOURCE"):
                    for v in vals:
                        rs = _parse_res_line(v)
                        if rs:
                            textures[rs[0]] = rs[1]
            for slot in ("TXDIFFUSE", "TXNORMAL", "TXMAPS", "TXDETAIL", "TXNORMALDETAIL", "TXEMISSIVE"):
                if slot in kv:
                    textures[slot] = kv[slot].strip()
            shader = kv.get("SHADER", "").strip()
            cull_mode = kv.get("CULL_MODE", "").strip().upper() or None
            dbl = _parse_bool(kv.get("DOUBLE_SIDED", ""), default=None)
            if dbl is None and cull_mode in ("NONE", "OFF"):
                dbl = True
            bm = _floats(kv.get("BLEND_MODE", ""))
            at = _floats(kv.get("ALPHA_TEST", "") or kv.get("ALPHA_TESTED", ""))
            tr = _parse_bool(kv.get("IS_TRANSPARENT", ""), default=None)
            rec = {
                "section": sec,
                "meshes": meshes,
                "materials": mats,
                "shader": shader,
                "props": props,
                "textures": textures,
                "double_sided": dbl,
                "cull_mode": cull_mode,
                "blend_mode": int(bm[0]) if bm else None,
                "alpha_tested": int(at[0]) if at else None,
                "is_transparent": tr,
            }
            out["shader_replacements"].append(rec)
            if "mirror" in shader.lower():
                out["mirrors"].append({"section": sec, "meshes": meshes, "materials": mats, "shader": shader})
        elif sec.startswith("MATERIAL_ADJUSTMENT"):
            meshes = []
            for mval in multi.get("MESHES", []):
                meshes.extend(_split_csv(mval))
            mats = []
            for mval in multi.get("MATERIALS", []):
                mats.extend(_split_csv(mval))
            props = {}
            for k, vals in multi.items():
                if k.startswith("PROP"):
                    for v in vals:
                        pr = _parse_prop_line(v)
                        if pr:
                            props[pr[0]] = pr[1]
            k_name = kv.get("KEY_0", "").strip()
            k_val = _floats(kv.get("VALUE_0", ""))
            if k_name and k_val:
                props[k_name] = tuple(k_val)
            dmult = None
            for pk, pv in props.items():
                if pk.lower() == "detailuvmultiplier" and pv:
                    dmult = float(pv[0])
            out["material_adjustments"].append({
                "section": sec,
                "meshes": meshes,
                "materials": mats,
                "condition": kv.get("CONDITION", "").strip(),
                "props": props,
                "detail_uv_multiplier": dmult,
            })
        elif (
            sec.startswith(("EMISSIVE_", "CUSTOM_EMISSIVE", "LIGHT_HEADLIGHT", "LIGHT_BRAKE", "LIGHT_RAIN", "LIGHT_REVERSE"))
            or "CUSTOM_EMISSIVE" in sec
        ):
            meshes = []
            for key in ("MESHES", "NAME", "BOUND_TO"):
                for mval in multi.get(key, []):
                    meshes.extend(_split_csv(mval))
            mats = []
            for mval in multi.get("MATERIALS", []):
                mats.extend(_split_csv(mval))
            role = "HEADLIGHT"
            if "BRAKE" in sec:
                role = "BRAKE"
            elif "RAIN" in sec:
                role = "RAIN"
            elif "REVERSE" in sec:
                role = "REVERSE"
            elif "TURN" in sec or "INDICATOR" in sec:
                role = "INDICATOR"
            elif "TAIL" in sec:
                role = "TAIL"
            elif sec.startswith("EMISSIVE_LIGHT") or sec.startswith("EMISSIVE"):
                role = "LIGHT"
            col = _floats(kv.get("COLOR", ""))
            pos = _floats(kv.get("POSITION", ""))
            mir = _floats(kv.get("MIRROR", ""))
            out["emissives"].append({
                "section": sec,
                "role": role,
                "meshes": meshes,
                "materials": mats,
                "color": tuple(col[:4]) if col else (),
                "position": tuple(pos[:3]) if len(pos) >= 3 else None,
                "mirror": float(mir[0]) if mir else None,
                "is_light": "LIGHT" in sec or role in ("HEADLIGHT", "TAIL", "LIGHT"),
                "is_brake": role == "BRAKE" or "BRAKE" in sec,
            })
        elif sec.startswith(("DISPLAY_", "SCRIPTABLE_DISPLAY_")):
            meshes = []
            for key in ("MESHES", "NAME"):
                for mval in multi.get(key, []):
                    meshes.extend(_split_csv(mval))
            mats = []
            for mval in multi.get("MATERIALS", []):
                mats.extend(_split_csv(mval))
            res = _floats(kv.get("RESOLUTION", ""))
            out["displays"].append({
                "section": sec,
                "meshes": meshes,
                "materials": mats,
                "script": kv.get("SCRIPT", "").strip(),
                "resolution": (int(res[0]), int(res[1])) if len(res) >= 2 else None,
                "texture_slot": kv.get("TEXTURE_SLOT", "").strip(),
            })
        elif sec.startswith(("REAL_MIRROR", "MIRROR_")):
            meshes = []
            for key in ("MESHES", "NAME"):
                for mval in multi.get(key, []):
                    meshes.extend(_split_csv(mval))
            if meshes:
                out["mirrors"].append({"section": sec, "meshes": meshes, "materials": [], "shader": ""})
    return out


def load_ac_data(car_dir) -> dict:
    """Inspect `car_dir` (`car_dir/data.acd` or `car_dir/data`) and `extension/ext_config.ini` for AC INI files."""
    base = Path(car_dir)
    if base.is_file():
        base = base.parent
    data_dir = base / "data" if (base / "data").is_dir() else base
    out = {
        "car_dir": str(base),
        "data_dir": str(data_dir),
        "found_files": [],
        "lights": {},             # mesh_name_lower -> role ('HEADLIGHT'|'BRAKE'|'TAIL'|'REVERSE'|'RAIN'|'DRL')
        "light_entries": [],      # detailed entries from lights.ini + CSP emissives
        "combined_brake_lights": set(),  # lowercase names present in BOTH [LIGHT_*] and [BRAKE_*]
        "lods": [],               # [{'index', 'section', 'filename', 'file', 'in', 'out'}, ...]
        "lod_0": None,            # primary LOD_0 entry dict if found on disk
        "cockpit_hr_distance": None,
        "graphics_offset": [0.0, 0.0, 0.0],
        "driver3d": {
            "model": "",
            "position": None,
            "steer_animation": "",
            "steer_lock": None,
            "shift_animation": "",
            "hide_objects": [],
        },
        "driver_knh": {},
        "mirrors": [],
        "mirror_names": set(),
        "mirror_materials": set(),
        "blurred_objects": [],
        "blurred_names": set(),
        "static_wheel_names": set(),
        "csp": {
            "model_replacements": [],
            "shader_replacements": [],
            "material_adjustments": [],
            "emissives": [],
            "displays": [],
            "mirrors": [],
        },
        "analog_gauges": {},
        "analog_specs": {},
        "analog_led_series": [],
        "digital": {
            "items": [],
            "display_parents": [],
            "rpm_graph_parents": [],
            "rpm_leds": [],
            "rpm_series": [],
            "warn_leds": [],
            "warn_led_kinds": {},
            "rpm_min": 0.0,
            "rpm_max": 0.0,
            "primary_display_parent": "",
        },
        "specs": {"graphics_offset": [0.0, 0.0, 0.0]},
    }
    if not base.is_dir():
        return out

    acd_archive = {}
    acd_path = base / "data.acd"
    if acd_path.is_file():
        acd_archive = unpack_acd(acd_path, folder_hint=base.name)

    def read_text_asset(name: str) -> str | None:
        nl = name.lower()
        if nl in acd_archive:
            out["found_files"].append(f"data.acd:{name}")
            return acd_archive[nl]
        if data_dir.is_dir():
            for cand in (data_dir / name, base / name):
                if cand.is_file():
                    out["found_files"].append(cand.name)
                    return _decode_ini_bytes(cand.read_bytes())
        return None

    def read_ini_sections(name: str) -> list:
        txt = read_text_asset(name)
        return _parse_ini_text(txt) if txt is not None else []

    # 1. lights.ini
    lights_txt = read_text_asset("lights.ini")
    if lights_txt is not None:
        lp = parse_lights_ini(lights_txt)
        out["lights"].update(lp["lights"])
        out["light_entries"].extend(lp["entries"])
        out["combined_brake_lights"].update(lp["combined_brake_lights"])

    # 2. lods.ini
    lods_txt = read_text_asset("lods.ini")
    if lods_txt is not None:
        ld = parse_lods_ini(lods_txt, base_dir=base)
        out["cockpit_hr_distance"] = ld["cockpit_hr_distance"]
        for e in ld["lods"]:
            fp = Path(e["file"])
            if fp.is_file():
                out["lods"].append(e)
                if ld["lod_0"] is e:
                    out["lod_0"] = e

    # 3. car.ini
    car_txt = read_text_asset("car.ini")
    if car_txt is not None:
        cs = parse_car_ini(car_txt)
        out["specs"].update(cs)
        out["graphics_offset"] = list(cs.get("graphics_offset") or [0.0, 0.0, 0.0])

    # 3b. driver3d.ini, driver_base_pos.knh, mirrors.ini, blurred_objects.ini
    drv_txt = read_text_asset("driver3d.ini")
    if drv_txt is not None:
        out["driver3d"] = parse_driver3d_ini(drv_txt)

    knh_path = base / "driver_base_pos.knh"
    if not knh_path.is_file() and base.is_dir():
        knh_path = next((p for p in base.iterdir() if p.is_file() and p.name.lower() == "driver_base_pos.knh"), knh_path)
    if knh_path.is_file():
        knh_parsed = parse_driver_knh(knh_path.read_bytes())
        if knh_parsed:
            out["driver_knh"] = knh_parsed
            out["found_files"].append(knh_path.name)

    mir_txt = read_text_asset("mirrors.ini")
    if mir_txt is not None:
        mp = parse_mirrors_ini(mir_txt)
        out["mirrors"].extend(mp["mirrors"])
        out["mirror_names"].update(mp["mirror_names"])

    blur_txt = read_text_asset("blurred_objects.ini")
    if blur_txt is not None:
        bp = parse_blurred_objects_ini(blur_txt)
        out["blurred_objects"] = bp["objects"]
        out["blurred_names"] = bp["blurred_names"]
        out["static_wheel_names"] = bp["static_wheel_names"]

    # 4. suspensions.ini
    s_secs = read_ini_sections("suspensions.ini")
    if s_secs:
        for sec, kv in s_secs:
            if sec == "BASIC":
                if "WHEELBASE" in kv:
                    out["specs"]["wheelbase_m"] = float(_floats(kv["WHEELBASE"])[0])
                if "CG_LOCATION" in kv:
                    # AC CG_LOCATION = front weight fraction -> AMS 2 rear_weight = 1 - cg
                    out["specs"]["rear_weight"] = round(1.0 - float(_floats(kv["CG_LOCATION"])[0]), 3)
            elif sec == "FRONT" and "TRACK" in kv:
                out["specs"]["track_front_m"] = float(_floats(kv["TRACK"])[0])
            elif sec == "REAR" and "TRACK" in kv:
                out["specs"]["track_rear_m"] = float(_floats(kv["TRACK"])[0])

    # 5. tyres.ini
    t_secs = read_ini_sections("tyres.ini")
    if t_secs:
        for sec, kv in t_secs:
            if sec in ("FRONT", "FRONT_0") and "WIDTH" in kv and "RADIUS" in kv:
                out["specs"]["tyre_front"] = {
                    "width_m": float(_floats(kv["WIDTH"])[0]),
                    "radius_m": float(_floats(kv["RADIUS"])[0]),
                    "rim_radius_m": float(_floats(kv.get("RIM_RADIUS", "0.23"))[0]),
                }
            elif sec in ("REAR", "REAR_0") and "WIDTH" in kv and "RADIUS" in kv:
                out["specs"]["tyre_rear"] = {
                    "width_m": float(_floats(kv["WIDTH"])[0]),
                    "radius_m": float(_floats(kv["RADIUS"])[0]),
                    "rim_radius_m": float(_floats(kv.get("RIM_RADIUS", "0.23"))[0]),
                }

    # 6. engine.ini + power.lut
    e_secs = read_ini_sections("engine.ini")
    if e_secs:
        for sec, kv in e_secs:
            if sec == "ENGINE_DATA" and "LIMITER" in kv:
                out["specs"]["rev_limit"] = int(float(_floats(kv["LIMITER"])[0]))
        lut_txt = read_text_asset("power.lut")
        if lut_txt:
            rows = _parse_lut_text(lut_txt)
            if rows:
                out["specs"]["torque_curve"] = rows
                out["specs"]["torque_nm"] = round(max(r[1] for r in rows), 1)
                # Peak power kW = max(torque_nm * rpm * 2*pi / 60000)
                out["specs"]["power_kw"] = round(max(r[1] * r[0] * 0.0001047198 for r in rows), 1)

    # 7. drivetrain.ini
    d_secs = read_ini_sections("drivetrain.ini")
    if d_secs:
        gears = []
        for sec, kv in d_secs:
            if sec == "TRACTION" and "TYPE" in kv:
                out["specs"]["drivetrain"] = kv["TYPE"].upper()
            elif sec == "GEARS":
                count = int(float(_floats(kv.get("COUNT", "0"))[0])) if kv.get("COUNT") else 0
                for gi in range(1, count + 1):
                    val = _floats(kv.get(f"GEAR_{gi}", ""))
                    if val:
                        gears.append(round(val[0], 3))
                fd = _floats(kv.get("FINAL", ""))
                if fd:
                    out["specs"]["final_drive"] = round(fd[0], 3)
        if gears:
            out["specs"]["gears"] = gears

    # 8. analog_instruments.ini
    a_secs = read_ini_sections("analog_instruments.ini")
    if a_secs:
        def _analog_kind(sec_u: str, obj_u: str = "") -> str:
            def _match_kind(s: str) -> str:
                if ("OIL" in s or "OLIO" in s) and ("PRESS" in s or "OILP" in s or "DRUCK" in s):
                    return "OILP"
                if "DRUCK" in s and "PRESS" in s:
                    return "OILP"
                if "OIL" in s or "OLIO" in s:
                    return "OILT"
                if ("FUEL" in s or "BENZ" in s) and ("PRESS" in s or "FUELP" in s):
                    return "FUELP"
                if "FUEL" in s or "BENZ" in s:
                    return "FUEL"
                if "WATER" in s or "COOLANT" in s or "ACQUA" in s:
                    return "WATER"
                if "TURBO" in s or "BOOST" in s:
                    return "BOOST"
                if "SPEED" in s or "KMH" in s or "MPH" in s:
                    return "SPEED"
                if "RPM" in s or "TACH" in s or "GIRI" in s:
                    return "TACH"
                if "TEMP" in s:
                    return "WATER"
                return ""

            # Explicit section name wins first (unless generic PLACE_HOLDER / AUX section)
            if not sec_u.startswith(("PLACE_HOLDER", "PLACEHOLDER", "GENERIC", "EXTRA", "AUX")):
                hit = _match_kind(sec_u)
                if hit:
                    return hit
            if obj_u:
                hit_obj = _match_kind(obj_u)
                if hit_obj:
                    return hit_obj
            hit_sec = _match_kind(sec_u)
            return hit_sec or "AUX"

        for sec, kv in a_secs:
            sec_u = sec.upper()
            pref = kv.get("PREFIX", "").strip()
            if pref and ("LED_COUNT" in kv or "END_INDEX" in kv):
                si = int(float(_floats(kv.get("START_INDEX", "0"))[0])) if kv.get("START_INDEX") else 0
                if kv.get("END_INDEX"):
                    ei = int(float(_floats(kv["END_INDEX"])[0]))
                else:
                    cnt = int(float(_floats(kv.get("LED_COUNT", "1"))[0]))
                    ei = si + max(cnt - 1, 0)
                out["analog_led_series"].append({
                    "prefix": pref.lower(),
                    "start_idx": si,
                    "end_idx": ei,
                    "kind": _analog_kind(sec_u, pref.upper()),
                })
                continue

            obj = kv.get("OBJECT_NAME", "").strip()
            if not obj:
                continue
            kind = _analog_kind(sec_u, obj.upper())
            min_v = float(_floats(kv.get("MIN_VALUE", "0"))[0]) if kv.get("MIN_VALUE") else 0.0
            default_max = {"TACH": float(out["specs"].get("rev_limit") or 8000), "SPEED": 280.0, "BOOST": 2.0, "FUEL": 1.0, "WATER": 130.0, "OILT": 150.0, "OILP": 600.0}.get(kind, 100.0)
            max_v = float(_floats(kv["MAX_VALUE"])[0]) if kv.get("MAX_VALUE") else None
            step_v = float(_floats(kv["STEP"])[0]) if kv.get("STEP") else None
            zero_v = float(_floats(kv["ZERO"])[0]) if kv.get("ZERO") else 0.0
            lut_pts = []
            if kv.get("LUT"):
                if "|" in kv["LUT"]:
                    for part in re.findall(r"([-+]?\d*\.?\d+)\s*=\s*([-+]?\d*\.?\d+)", kv["LUT"]):
                        lut_pts.append((float(part[0]), float(part[1])))
                else:
                    ext_lut = read_text_asset(kv["LUT"].strip())
                    if ext_lut:
                        lut_pts = [(float(r[0]), float(r[1])) for r in _parse_lut_text(ext_lut)]
            if lut_pts:
                lut_pts.sort(key=lambda t: t[0])
                min_v = lut_pts[0][0]
                max_v = lut_pts[-1][0]
                sweep_deg = lut_pts[-1][1] - lut_pts[0][1]
            else:
                if max_v is None:
                    max_v = default_max
                if step_v is not None and abs(step_v) > 1e-6:
                    # AC STEP is typically deg/unit (or for SPEED when max_v unknown, ~1.0)
                    sweep_deg = step_v * max(max_v - min_v, 1.0)
                else:
                    sweep_deg = {"TACH": 250.0, "SPEED": 240.0, "BOOST": 220.0}.get(kind, 90.0)
            # Guard unreasonable AC unit scales (e.g. STEP given in rad vs deg -> < 12 deg across full dial)
            if abs(sweep_deg) < 12.0:
                sweep_deg = {"TACH": 250.0, "SPEED": 240.0, "BOOST": 220.0}.get(kind, 90.0)
            spec = {
                "kind": kind,
                "object_name": obj,
                "min_val": min_v,
                "max_val": max_v,
                "step": step_v,
                "zero": zero_v,
                "sweep_deg": sweep_deg,
            }
            out["analog_gauges"][obj.lower()] = spec
            out["analog_specs"].setdefault(kind, spec)

    # 9. digital_instruments.ini
    di_txt = read_text_asset("digital_instruments.ini")
    if di_txt is not None:
        out["digital"] = parse_digital_instruments_ini(di_txt)

    # 10. extension/ext_config.ini (CSP)
    ext_cfg_path = None
    for cand in (base / "extension" / "ext_config.ini", base / "ext_config.ini"):
        if cand.is_file():
            ext_cfg_path = cand
            break
    if ext_cfg_path is not None:
        out["found_files"].append("extension/ext_config.ini" if ext_cfg_path.parent.name.lower() == "extension" else ext_cfg_path.name)
        csp = parse_ext_config_ini(_decode_ini_bytes(ext_cfg_path.read_bytes()), base_dir=base)
        out["csp"] = csp
        for em in csp.get("emissives", []):
            is_brk = bool(em.get("is_brake"))
            is_lgt = bool(em.get("is_light"))
            role = em.get("role") or "HEADLIGHT"
            for mname in em.get("meshes", []) + em.get("materials", []):
                nl = mname.lower()
                if not nl:
                    continue
                out["light_entries"].append({
                    "section": em["section"],
                    "name": mname,
                    "name_lower": nl,
                    "role": role,
                    "color": list(em.get("color") or ()),
                    "is_light": is_lgt,
                    "is_brake": is_brk,
                    "position": em.get("position"),
                    "mirror": em.get("mirror"),
                    "source": "ext_config.ini",
                })
                if nl not in out["lights"] or role == "BRAKE":
                    out["lights"][nl] = role
                if is_brk and any(e["name_lower"] == nl and e.get("is_light") for e in out["light_entries"]):
                    out["combined_brake_lights"].add(nl)
        for mir in csp.get("mirrors", []):
            for mn in mir.get("meshes", []):
                out["mirror_names"].add(mn.lower())
            for mt in mir.get("materials", []):
                out["mirror_materials"].add(mt.lower())

    return out


def resolve_primary_kn5(kn5_path, ac_dir=None, *, ac_data: dict = None) -> tuple[Path, bool]:
    """Resolve user-selected `.kn5` to `[LOD_0]` from `lods.ini` if user picked `collider.kn5` or `_lod_b/c/d`."""
    kp = Path(kn5_path)
    folder = Path(ac_dir) if ac_dir else kp.parent
    acd = ac_data if ac_data is not None else load_ac_data(folder)
    lod_0 = acd.get("lod_0")
    if lod_0 and lod_0.get("file"):
        l0_path = Path(lod_0["file"])
        if l0_path.is_file() and l0_path.resolve() != kp.resolve():
            kl = kp.name.lower()
            other_lod_names = {
                Path(e["file"]).name.lower()
                for e in acd.get("lods", [])
                if e.get("index", 0) > 0 or e.get("is_collider")
            }
            if kl in other_lod_names or "collider" in kl or re.search(r"(?:_lod_?[bcd123]|_[bcd])\.kn5$", kl):
                return l0_path, True
    return kp, False


def list_ac_skins(ac_dir, kn5_tex_names=None) -> list:
    """List AC livery skin folders under `<ac_dir>/skins/`, noting which texture files override KN5 textures.

    Returns list of `{name, path, overrides, tex_count}` sorted with skins that override KN5 textures first.
    """
    if not ac_dir:
        return []
    root = Path(ac_dir)
    skins_root = root / "skins"
    if not skins_root.is_dir():
        return []
    want = {n.lower() for n in (kn5_tex_names or [])}
    out = []
    for sd in sorted(skins_root.iterdir(), key=lambda p: p.name.lower()):
        if not sd.is_dir():
            continue
        tex_files = [
            f.name for f in sd.iterdir()
            if f.is_file() and f.suffix.lower() in (".dds", ".png", ".jpg", ".jpeg", ".tga")
            and f.name.lower() not in ("preview.jpg", "preview.png", "livery.png", "ui_skin.json")
        ]
        overrides = [f for f in tex_files if not want or f.lower() in want]
        label = sd.name
        display_name = sd.name
        ui_skin = sd / "ui_skin.json"
        if ui_skin.is_file():
            try:
                import json
                meta = json.loads(ui_skin.read_text(encoding="utf-8-sig", errors="replace"))
                sn = str(meta.get("skinname") or "").strip()
                num = str(meta.get("number") or "").strip()
                drv = str(meta.get("drivername") or "").strip()
                if sn:
                    label = f"{sd.name} — {sn}"
                    display_name = sn if (not num or f"#{num}" in sn or num in sn) else f"#{num} {sn}"
                elif drv:
                    display_name = f"#{num} {drv}".strip() if num else drv
            except Exception:
                pass
        if display_name == sd.name and sd.name.isdigit():
            display_name = f"Livery #{sd.name.zfill(2)}"
        preview_path = None
        for p_cand in ("preview.jpg", "preview.png", "livery.png"):
            pp = sd / p_cand
            if pp.is_file():
                preview_path = str(pp)
                break
        out.append({
            "name": sd.name,
            "label": label,
            "display_name": display_name,
            "path": str(sd),
            "preview": preview_path,
            "overrides": sorted(overrides),
            "tex_count": len(tex_files),
        })
    # Skins that override KN5 textures first
    out.sort(key=lambda s: (0 if s["overrides"] else 1, s["name"].lower()))
    return out


def discover_ac_lod_kn5s(kn5_path, ac_dir=None, *, ac_data: dict = None) -> list:
    """Discover lower-detail LOD `.kn5` files (LODB, LODC, LODD) next to a primary LODA `.kn5`.

    Checks `data/lods.ini` first, then standard AC filename conventions in the same folder:
      - `<stem>_lod_b.kn5`, `<stem>_lod_c.kn5`, `<stem>_lod_d.kn5`
      - `<stem>_b.kn5`, `<stem>_c.kn5`, `<stem>_d.kn5`
      - `<stem>_lod_1.kn5`, `<stem>_lod_2.kn5`, `<stem>_lod_3.kn5`
      - `<prefix>B.kn5`, `<prefix>C.kn5`, `<prefix>D.kn5` (when LODA ends with `A`, e.g. `_grA.kn5` / `_lod_a.kn5`)
    Returns ordered list of `{tag, name, file, size_mb, in_m, out_m, source}` for `'lodb'`, `'lodc'`, `'lodd'`.
    """
    kp = Path(kn5_path).resolve()
    folder = Path(ac_dir).resolve() if ac_dir else kp.parent
    acd = ac_data if ac_data is not None else load_ac_data(folder)

    tags = ("lodb", "lodc", "lodd")
    found = []
    seen_paths = {str(kp).lower()}

    # 1. From data/lods.ini (if unpacked and matching existing files)
    if acd.get("lods"):
        lod_0_file = str(Path(acd["lod_0"]["file"]).resolve()).lower() if (acd.get("lod_0") and acd["lod_0"].get("file")) else ""
        for entry in acd["lods"]:
            fp = Path(entry["file"]).resolve()
            if not fp.is_file() or "collider" in fp.name.lower() or entry.get("is_collider"):
                continue
            key = str(fp).lower()
            if key in seen_paths or (lod_0_file and key == lod_0_file) or entry.get("index", 1) == 0:
                continue
            seen_paths.add(key)
            idx_num = int(entry.get("index", len(found) + 1))
            tag = tags[idx_num - 1] if 1 <= idx_num <= len(tags) else (tags[len(found)] if len(found) < len(tags) else None)
            if not tag:
                break
            found.append({
                "tag": tag,
                "name": fp.name,
                "file": str(fp),
                "size_mb": round(fp.stat().st_size / 1e6, 2),
                "in_m": float(entry.get("in", 0.0)),
                "out_m": float(entry.get("out", 0.0)),
                "source": "lods.ini",
            })
        if found:
            return found

    # 2. Fallback: filename patterns in kp.parent (and folder if distinct)
    by_stem = {}
    for search_dir in (kp.parent, folder):
        if not search_dir.is_dir():
            continue
        for p in sorted(search_dir.glob("*.kn5"), key=lambda x: x.name.lower()):
            if "collider" in p.name.lower() or str(p.resolve()).lower() == str(kp).lower():
                continue
            by_stem.setdefault(p.stem.lower(), p.resolve())

    stem_l = kp.stem.lower()
    # Strip trailing 'a' variants like `_lod_a`, `_loda`, `_gra`, `_a` so `_grA` matches `_grB/_grC/_grD`
    m_alt = re.match(r"^(.*?(?:_lod_|_lod|_gr|_))a$", stem_l)
    alt_prefix = m_alt.group(1) if m_alt else ""

    tier_defs = (
        ("lodb", "b", "1"),
        ("lodc", "c", "2"),
        ("lodd", "d", "3"),
    )
    for tag, letter, num in tier_defs:
        cands = [
            f"{stem_l}_lod_{letter}",
            f"{stem_l}_lod{letter}",
            f"{stem_l}_{letter}",
            f"{stem_l}_lod_{num}",
            f"{stem_l}_lod{num}",
            f"{stem_l}{letter}",
        ]
        if alt_prefix:
            cands.extend([
                f"{alt_prefix}{letter}",
                f"{alt_prefix}{num}",
            ])
        hit = next((by_stem[c] for c in cands if c in by_stem and str(by_stem[c]).lower() not in seen_paths), None)
        if hit is not None:
            seen_paths.add(str(hit).lower())
            found.append({
                "tag": tag,
                "name": hit.name,
                "file": str(hit),
                "size_mb": round(hit.stat().st_size / 1e6, 2),
                "in_m": 0.0,
                "out_m": 0.0,
                "source": "filename",
            })
    return found
