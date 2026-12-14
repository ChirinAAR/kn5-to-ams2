"""Optional reader for Assetto Corsa car `data/` configuration files.

When an unpacked AC car folder (containing `data/*.ini`) sits alongside the `.kn5` or is passed
explicitly via `--ac-dir`, this module extracts:
  - `lights.ini`            -> exact mesh-name -> light role (HEADLIGHT, BRAKE, TAIL, REVERSE, RAIN)
  - `lods.ini`              -> LOD B / C / D `.kn5` filenames
  - `car.ini`               -> total mass, CG, screen name, cockpit eye/graphics offset
  - `suspensions.ini`       -> wheelbase, front/rear track, basey
  - `tyres.ini`             -> front/rear tyre width, radius, rim radius (for AMS 2 `tyre_size`)
  - `engine.ini` / `power.lut` -> rev limit and torque curve (for ams2kit Specs)
  - `drivetrain.ini`        -> drive type (RWD/FWD/AWD), gear ratios, final drive
  - `analog_instruments.ini` -> gauge needle names (`ARROW_*`) and min/max angles
"""
import re
import struct
from pathlib import Path


def _parse_ini_text(text: str) -> list:
    """Parse AC INI text preserving repeated section names as [(section, {key: val}), ...]."""
    sections = []
    cur_sec = None
    cur_map = {}
    for raw in (text or "").splitlines():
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
    for i in range(1, len(chars) - 2, 3):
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
    candidates.append(ap.parent.name)
    for kp in ap.parent.glob("*.kn5"):
        if kp.stem not in candidates:
            candidates.append(kp.stem)

    for cand in candidates:
        key = _derive_acd_key(cand)
        if not key:
            continue
        off = 8 if (len(raw) >= 8 and struct.unpack_from("<i", raw, 0)[0] == -1111) else 0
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
            files[fname.lower()] = dec.decode("utf-8", errors="replace")
        if ok and files:
            sample_txt = files.get("car.ini") or files.get("engine.ini") or next(iter(files.values()), "")
            if "[" in sample_txt and "=" in sample_txt:
                return files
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


def load_ac_data(car_dir) -> dict:
    """Inspect `car_dir` (`car_dir/data` or packed `car_dir/data.acd`) for AC INI files."""
    base = Path(car_dir)
    if base.is_file():
        base = base.parent
    data_dir = base / "data" if (base / "data").is_dir() else base
    out = {
        "car_dir": str(base),
        "data_dir": str(data_dir),
        "found_files": [],
        "lights": {},        # mesh_name_lower -> role ('HEADLIGHT'|'BRAKE'|'TAIL'|'REVERSE'|'RAIN'|'DRL')
        "lods": [],          # [{'file': Path, 'in': float, 'out': float}, ...]
        "analog_gauges": {},  # needle_name_lower -> {'kind': 'TACH'|'SPEED'|'FUEL'|'WATER'|'OILP'|'OILT'|'BOOST', ...}
        "analog_specs": {},   # gauge kind -> {'min_val', 'max_val', 'step', 'zero', 'sweep_deg', 'object_name'}
        "analog_led_series": [],  # [{'prefix', 'start_idx', 'end_idx', 'kind'}]
        "digital": {
            "items": [],
            "display_parents": [],
            "rpm_graph_parents": [],
            "rpm_leds": [],
            "rpm_series": [],
            "warn_leds": [],
            "rpm_min": 0.0,
            "rpm_max": 0.0,
        },
        "specs": {},         # extracted mass, wheelbase, tracks, tyres, gears, torque_curve, eye_ac
    }
    if not base.is_dir():
        return out

    acd_archive = {}
    acd_path = base / "data.acd"
    if acd_path.is_file():
        acd_archive = unpack_acd(acd_path, folder_hint=base.name)

    def read_text_asset(name: str) -> str | None:
        if data_dir.is_dir():
            for cand in (data_dir / name, base / name):
                if cand.is_file():
                    out["found_files"].append(cand.name)
                    return cand.read_text(encoding="utf-8", errors="replace")
        nl = name.lower()
        if nl in acd_archive:
            out["found_files"].append(f"data.acd:{name}")
            return acd_archive[nl]
        return None

    def read_ini_sections(name: str) -> list:
        txt = read_text_asset(name)
        return _parse_ini_text(txt) if txt is not None else []

    # 1. lights.ini
    l_secs = read_ini_sections("lights.ini")
    if l_secs:
        for sec, kv in l_secs:
            name = kv.get("NAME", "").strip()
            if not name:
                continue
            color = _floats(kv.get("COLOR", ""))
            if sec.startswith("BRAKE"):
                role = "BRAKE"
            elif "REVERSE" in sec or "REV" in name.upper():
                role = "REVERSE"
            elif "RAIN" in sec or "RAIN" in name.upper():
                role = "RAIN"
            elif sec.startswith("LIGHT"):
                # Distinguish red taillights vs white/amber headlights from COLOR vector
                if len(color) >= 3 and color[0] > max(color[1], color[2]) * 2.2:
                    role = "TAIL"
                else:
                    role = "HEADLIGHT"
            else:
                continue
            out["lights"][name.lower()] = role

    # 2. lods.ini
    ld_secs = read_ini_sections("lods.ini")
    if ld_secs:
        for sec, kv in ld_secs:
            if sec.startswith("LOD_") and kv.get("FILE"):
                f = base / kv["FILE"]
                if f.is_file():
                    out["lods"].append({
                        "file": str(f),
                        "in": float(kv.get("IN", 0)),
                        "out": float(kv.get("OUT", 0)),
                    })

    # 3. car.ini
    c_secs = read_ini_sections("car.ini")
    if c_secs:
        for sec, kv in c_secs:
            if sec == "BASIC":
                if "TOTALMASS" in kv:
                    out["specs"]["mass_kg"] = float(_floats(kv["TOTALMASS"])[0])
            elif sec == "INFO" and "SCREEN_NAME" in kv:
                out["specs"]["display_name"] = kv["SCREEN_NAME"]
            elif sec == "GRAPHICS":
                if "DRIVEREYES" in kv:
                    v = _floats(kv["DRIVEREYES"])
                    if len(v) >= 3:
                        out["specs"]["eye_ac"] = v[:3]
                if "STEER_LOCK" in kv:
                    v = _floats(kv["STEER_LOCK"])
                    if v:
                        out["specs"]["steer_lock_deg"] = v[0]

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
        def _analog_kind(sec_u: str) -> str:
            if "OIL" in sec_u and ("PRESS" in sec_u or "OILP" in sec_u):
                return "OILP"
            if "OIL" in sec_u:
                return "OILT"
            if "FUEL" in sec_u and ("PRESS" in sec_u or "FUELP" in sec_u):
                return "FUELP"
            if "FUEL" in sec_u:
                return "FUEL"
            if "WATER" in sec_u or "COOLANT" in sec_u:
                return "WATER"
            if "TURBO" in sec_u or "BOOST" in sec_u:
                return "BOOST"
            if "SPEED" in sec_u or "KMH" in sec_u or "MPH" in sec_u:
                return "SPEED"
            return "TACH"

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
                    "kind": _analog_kind(sec_u),
                })
                continue

            obj = kv.get("OBJECT_NAME", "").strip()
            if not obj:
                continue
            kind = _analog_kind(sec_u)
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
    di_secs = read_ini_sections("digital_instruments.ini")
    if di_secs:
        dig = out["digital"]
        disp_seen = set()
        graph_seen = set()
        rpm_leds_raw = []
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
                is_warn = any(k in ol or k in typ for k in ("limit", "pit", "slip", "fuel", "water", "temp", "abs", "tc", "flag", "warn", "oil"))
                if is_warn or rpm_sw is None:
                    if ol not in warn_seen:
                        warn_seen.add(ol)
                        dig["warn_leds"].append(obj)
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
        rpm_leds_raw.sort(key=lambda t: (t[0], t[1]))
        dig["rpm_leds"] = [t[2] for t in rpm_leds_raw]
        if rpm_lo_cands:
            dig["rpm_min"] = min(rpm_lo_cands)
        if rpm_hi_cands:
            dig["rpm_max"] = max(rpm_hi_cands)

    return out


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
        lod_idx = 0
        for entry in acd["lods"]:
            fp = Path(entry["file"]).resolve()
            if not fp.is_file() or "collider" in fp.name.lower():
                continue
            key = str(fp).lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            if lod_idx >= len(tags):
                break
            found.append({
                "tag": tags[lod_idx],
                "name": fp.name,
                "file": str(fp),
                "size_mb": round(fp.stat().st_size / 1e6, 2),
                "in_m": float(entry.get("in", 0.0)),
                "out_m": float(entry.get("out", 0.0)),
                "source": "lods.ini",
            })
            lod_idx += 1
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
