"""Cockpit properties files (`vehicles\\<car>\\<car>_cockpit.bin`, crd prop "Cockpit properties").

Format (docs/10): a serialized C++ struct with a pointer-relocation table.

    0x00  51 02 01 NN 08 00 01 04   magic/version; NN = number of sections + 1 (5, 3 or 2)
    0x08  u64  lookup8 uid of the file's own resource path (pak_tool.path_uid, lower case)
    0x10  u32  data size
    0x14  u8 1, u8 unknown (0..15), u16 0
    0x18  (u32 size, u32 tag) x (NN-1)  section table; tag low byte = kind:
              0x10 pointer relocations: u64 data offsets of pointer fields (pointers are data-relative)
              0x32 enum-name string pool (e.g. "eGauge_Tach\\0...")
              0x33 enum fixups: (u64 field offset in data, u64 offset in the enum pool)
              0x50 type table: u32 count + count x (u32 type hash, u16 version, 2 chars)
    data at align16(end of section table), then each section at the next 16-byte boundary,
    file padded to 16.

The game loads the cockpit model from `<car folder>\\` + the string at data+0x10
(`Camaro_SS_Cockpit.vhf`). If that model is missing, the game crashes when the car loads.
"""
import math
import re
import struct

from . import pak_tool

MAGIC = b"\x51\x02\x01"
KIND_RELOC, KIND_ENUMSTR, KIND_FIXUP, KIND_TYPES = 0x10, 0x32, 0x33, 0x50

# string pointer fields of the cockpit properties struct (data offsets)
F_GEARSHIFT_NODE = 0x00   # node in the cockpit .vhf, e.g. CAMARO_SS_GEARSHIFT_CPIT (may be null)
F_CONTAINER = 0x08        # "Container"
F_COCKPIT_VHF = 0x10      # cockpit render model, resolved in the car's own folder
F_DISPLAY = 0x18          # HUD/dashboard display name, e.g. display_camaro_ss (may be null)
F_EYE_POS = 0x88          # float3 driver eye / cockpit camera position in game space
F_SEC_CAM = 0x94          # float3 secondary camera / head offset in game space
F_SEAT_VERT_LIMIT = 0xDC  # float32 vertical seat adjustment limit (+/- m)
F_SEAT_LONG_MIN = 0xE0    # float32 longitudinal seat min (rearward m)
F_SEAT_LONG_MAX = 0xE4    # float32 longitudinal seat max (forward m)
F_SEAT_NEUTRAL = 0xE8     # float32 longitudinal neutral offset
F_SEAT_MAX_RANGE = 0xEC   # float32 seat adjustment range scalar
F_SEAT_ADJUST_FLAG = 0x128  # u32 adjustable seat enabled flag (1 = active)
STRING_FIELDS = {F_GEARSHIFT_NODE: "gearshift_node", F_CONTAINER: "container",
                 F_COCKPIT_VHF: "cockpit_vhf", F_DISPLAY: "display"}

# .cgp camera offsets inside CockpitBin-layout HRDF files (verified on vanilla Formula_Reiza, BMW_M4_GT3, Porsche_992_GT3R)
CGP_BUMPER_CAM = 0x60        # float3 bumper camera in AMS 2 space
CGP_BONNET_CAM = 0x6C        # float3 bonnet / hood camera in AMS 2 space
CGP_ONBOARD_SIDE_CAM = 0x78  # float3 secondary cockpit/mirror-side camera
CGP_TCAM_ROOF_CAM = 0x84     # float3 roof / airbox T-Cam
CGP_HIGH_TCAM_CAM = 0x90     # float3 high T-Cam / roll-hoop cam


def _a16(x):
    return (x + 15) & ~15


class CockpitBin:
    def __init__(self, data: bytes):
        if data[:3] != MAGIC:
            raise ValueError("not a cockpit properties file (magic)")
        self.head = bytearray(data[:0x18])
        self.uid, = struct.unpack_from("<Q", data, 8)
        size, = struct.unpack_from("<I", data, 0x10)
        nsec = data[3] - 1
        self.sections = []   # [tag, bytes]
        tbl = [struct.unpack_from("<II", data, 0x18 + 8 * i) for i in range(nsec)]
        self.table_end = 0x18 + 8 * nsec
        start = _a16(self.table_end)
        self.header_pad = data[self.table_end:start]
        self.data = bytearray(data[start:start + size])
        # Prefer explicit section pad bytes (data[0x15] and (tag >> 8) & 0xff), since some community mods
        # carry non-minimal 16-byte padding (e.g. pad=0x12 instead of 0x02). Fall back to _a16() if needed.
        o = start + size + data[0x15]
        secs_explicit = []
        ok_explicit = True
        for sz, tag in tbl:
            if o + sz > len(data):
                ok_explicit = False
                break
            secs_explicit.append([tag, bytes(data[o:o + sz])])
            o += sz + ((tag >> 8) & 0xFF)
        if ok_explicit and o == len(data):
            self.sections = secs_explicit
        else:
            self.sections = []
            o = start + size
            for sz, tag in tbl:
                o = _a16(o)
                self.sections.append([tag, bytes(data[o:o + sz])])
                o += sz
            if _a16(o) != len(data):
                raise ValueError(f"layout mismatch: computed {_a16(o):#x}, file {len(data):#x}")

    # -- sections
    def section(self, kind):
        for tag, raw in self.sections:
            if tag & 0xFF == kind:
                return raw
        return b""

    @property
    def relocs(self):
        raw = self.section(KIND_RELOC)
        return [v for (v,) in struct.iter_unpack("<Q", raw)]

    @property
    def enum_fixups(self):
        raw, pool = self.section(KIND_FIXUP), self.section(KIND_ENUMSTR)
        out = []
        for field, soff in struct.iter_unpack("<QQ", raw):
            out.append((field, pool[soff:pool.index(b"\0", soff)].decode("ascii", "replace")))
        return out

    # -- pointers and strings
    def ptr(self, field):
        return struct.unpack_from("<Q", self.data, field)[0] if field in self.relocs else None

    def cstr(self, off):
        end = self.data.index(b"\0", off)
        return self.data[off:end].decode("latin-1")

    def get_string(self, field):
        p = self.ptr(field)
        return None if p is None else self.cstr(p)

    def strings(self):
        return {name: self.get_string(f) for f, name in STRING_FIELDS.items()}

    def set_string(self, field, s):
        """Point `field` at string `s`: overwrite in place when it fits and nothing else shares the
        old string, otherwise append it to the end of the data block (all offsets are data-relative,
        so appending moves nothing)."""
        p = self.ptr(field)
        if p is None:
            raise KeyError(f"field {field:#x} is not a pointer in this file")
        new = s.encode("latin-1") + b"\0"
        old_len = len(self.cstr(p)) + 1
        shared = [f for f in self.relocs if f != field and struct.unpack_from("<Q", self.data, f)[0] == p]
        if len(new) <= old_len and not shared:
            self.data[p:p + old_len] = new.ljust(old_len, b"\0")
        else:
            off = len(self.data)
            self.data += new
            struct.pack_into("<Q", self.data, field, off)

    def set_resource_path(self, path):
        self.uid = pak_tool.path_uid(path.lower())

    def get_eye_position(self):
        if len(self.data) < F_EYE_POS + 12:
            return None
        return struct.unpack_from("<3f", self.data, F_EYE_POS)

    def get_sec_cam(self):
        if len(self.data) < F_SEC_CAM + 12:
            return None
        return struct.unpack_from("<3f", self.data, F_SEC_CAM)

    def set_eye_position(self, xyz, *, sync_sec_cam: bool = True):
        if len(self.data) < F_EYE_POS + 12:
            raise ValueError("cockpit data block too small for eye position")
        old_eye = self.get_eye_position()
        nx, ny, nz = float(xyz[0]), float(xyz[1]), float(xyz[2])
        struct.pack_into("<3f", self.data, F_EYE_POS, nx, ny, nz)
        if sync_sec_cam and old_eye is not None and len(self.data) >= F_SEC_CAM + 12:
            old_sec = self.get_sec_cam()
            if (old_sec is not None
                    and all(math.isfinite(v) for v in old_eye + old_sec)
                    and any(abs(v) > 1e-6 for v in old_sec)
                    and all(abs(v) < 10.0 for v in old_eye + old_sec)):
                dx, dy, dz = nx - old_eye[0], ny - old_eye[1], nz - old_eye[2]
                struct.pack_into("<3f", self.data, F_SEC_CAM,
                                 old_sec[0] + dx, old_sec[1] + dy, old_sec[2] + dz)

    def get_driver_offset(self):
        """Return `(eye_pos, sec_cam)` camera coordinates stored in the cockpit properties."""
        return {"eye_pos": self.get_eye_position(), "sec_cam": self.get_sec_cam()}

    def set_driver_offset(self, delta_xyz):
        """Shift cockpit eye/secondary camera coordinates by `(dx, dy, dz)` in AMS 2 space."""
        dx, dy, dz = float(delta_xyz[0]), float(delta_xyz[1]), float(delta_xyz[2])
        cur_eye = self.get_eye_position()
        if cur_eye is not None and all(math.isfinite(v) for v in cur_eye):
            self.set_eye_position((cur_eye[0] + dx, cur_eye[1] + dy, cur_eye[2] + dz), sync_sec_cam=True)
        elif len(self.data) >= F_SEC_CAM + 12:
            cur_sec = self.get_sec_cam()
            if cur_sec is not None and all(math.isfinite(v) for v in cur_sec) and any(abs(v) > 1e-6 for v in cur_sec):
                struct.pack_into("<3f", self.data, F_SEC_CAM, cur_sec[0] + dx, cur_sec[1] + dy, cur_sec[2] + dz)

    def get_seat_limits(self):
        if len(self.data) < F_SEAT_MAX_RANGE + 4:
            return None
        vert_limit, long_min, long_max, neutral, max_range = struct.unpack_from("<5f", self.data, F_SEAT_VERT_LIMIT)
        adjustable = None
        if len(self.data) >= F_SEAT_ADJUST_FLAG + 4:
            adjustable, = struct.unpack_from("<I", self.data, F_SEAT_ADJUST_FLAG)
        return {
            "vert_limit": float(vert_limit),
            "long_min": float(long_min),
            "long_max": float(long_max),
            "neutral": float(neutral),
            "max_range": float(max_range),
            "adjustable": int(adjustable) if adjustable is not None else None,
        }

    def ensure_valid_seat_limits(self, *, min_vert: float = 0.10, min_long: float = 0.15):
        """Guarantee finite, non-zero seat adjustment bounds (`long_min < long_max`) and active flag."""
        cur = self.get_seat_limits()
        if cur is None:
            return None
        vert = cur["vert_limit"]
        if not math.isfinite(vert) or vert < min_vert:
            vert = max(0.15, float(min_vert))
        lmin = cur["long_min"]
        if not math.isfinite(lmin) or lmin > -min_long:
            lmin = -max(0.15, float(min_long))
        lmax = cur["long_max"]
        if not math.isfinite(lmax) or lmax < min_long or lmax <= lmin:
            lmax = max(0.15, float(min_long))
        neutral = cur["neutral"]
        if not math.isfinite(neutral) or abs(neutral) > max(abs(lmin), abs(lmax)):
            neutral = 0.0
        mrange = cur["max_range"]
        if not math.isfinite(mrange) or mrange < min_long:
            mrange = max(0.25, float(min_long))
        struct.pack_into("<5f", self.data, F_SEAT_VERT_LIMIT, vert, lmin, lmax, neutral, mrange)
        if len(self.data) >= F_SEAT_ADJUST_FLAG + 4:
            adj, = struct.unpack_from("<I", self.data, F_SEAT_ADJUST_FLAG)
            if adj == 0:
                struct.pack_into("<I", self.data, F_SEAT_ADJUST_FLAG, 1)
        return self.get_seat_limits()

    # -- write
    def to_bytes(self):
        head = bytearray(self.head)
        struct.pack_into("<Q", head, 8, self.uid)
        struct.pack_into("<I", head, 0x10, len(self.data))
        # byte 0x15 / tag byte 1 = the section's pad to 16: the game rejects the file unless
        # header + sum(size + pad) == file length (docs/12)
        head[0x15] = -len(self.data) % 16
        out = bytearray(head)
        for tag, raw in self.sections:
            tag = (tag & ~0xFF00) | ((-len(raw) % 16) << 8)
            out += struct.pack("<II", len(raw), tag)
        out += self.header_pad
        out = out.ljust(_a16(len(out)), b"\0")
        out += self.data
        for tag, raw in self.sections:
            out = out.ljust(_a16(len(out)), b"\0")
            out += raw
        return bytes(out.ljust(_a16(len(out)), b"\0"))


def parse(data: bytes) -> CockpitBin:
    return CockpitBin(data)


def _swap_key(s, donor_key, car_name):
    return re.sub(re.escape(donor_key), lambda m: car_name, s, flags=re.I)


def retarget_cockpit_bin(data: bytes, donor_key: str, car_key: str, car_name: str = None,
                         resource_path: str = None, vhf_name: str = None, display_name: str = None,
                         eye_position=None, driver_offset=None, ensure_seat_limits: bool = True) -> bytes:
    """Make a donor's cockpit properties usable by a cloned car.

    - cockpit model name (data+0x10): donor key -> car name, e.g. Camaro_SS_Cockpit.vhf ->
      BYD_Seal_Cockpit.vhf. The game loads it from the CAR's folder (vehicles\\<car_key>\\), so the
      car's cockpit pak must contain vehicles\\<car_key>\\<car_key>_cockpit.vhf (+ .vhf.bml), which
      build._renamed_copies already produces. Pass vhf_name to choose it explicitly.
    - header uid: path_uid of the new resource path (default vehicles\\<car_key>\\<car_key>_cockpit.bin).
    - gearshift node / gauges: unchanged (they name nodes inside the cockpit .vhf, which is the donor's).
    - display name: unchanged by default (the donor's global gui\\display_<donor> exists); pass
      display_name to change it.
    - eye_position: optional (x, y, z) in game space to override the cockpit camera point (+0x88).
    - driver_offset: optional (dx, dy, dz) shift applied when eye_position is not given.
    - ensure_seat_limits: when True, repair missing/zero/inverted seat adjustment limits.
    """
    car_name = car_name or car_key
    cb = parse(data)
    old = cb.get_string(F_COCKPIT_VHF)
    if old is not None:
        cb.set_string(F_COCKPIT_VHF, vhf_name or _swap_key(old, donor_key, car_name))
    if display_name is not None and cb.ptr(F_DISPLAY) is not None:
        cb.set_string(F_DISPLAY, display_name)
    if eye_position is not None and len(cb.data) >= F_EYE_POS + 12:
        cb.set_eye_position(eye_position)
    elif driver_offset is not None:
        cb.set_driver_offset(driver_offset)
    if ensure_seat_limits:
        cb.ensure_valid_seat_limits()
    cb.set_resource_path(resource_path or f"vehicles\\{car_key.lower()}\\{car_key.lower()}_cockpit.bin")
    return cb.to_bytes()


def retarget_cdv_bin(data: bytes, car_key: str, bab_rel_path: str) -> bytes:
    """Retarget a cloned `<car>.cdv` HRDF binary so AMS 2 loads the repositioned `animation/driver/<car>/<car>.bab`.

    Without retargeting `.cdv`, AMS 2 ignores `Animation/Driver/<new_key>/<new_key>.bab` and keeps loading the
    donor's `.bab` from `Pakfiles\\Dir\\ANIMATION.bff`, leaving the driver stuck in the donor car's position!
    """
    cb = parse(data)
    bab_norm = bab_rel_path.replace("\\", "/").lstrip("/")
    patched = False
    for rel in list(cb.relocs):
        val = cb.get_string(rel)
        if val and val.lower().endswith(".bab"):
            cb.set_string(rel, bab_norm)
            patched = True
            break
    if not patched:
        raise ValueError("retarget_cdv_bin: no .bab string relocation found in .cdv")
    cb.set_resource_path(f"vehicles\\{car_key.lower()}\\{car_key.lower()}.cdv")
    return cb.to_bytes()


def retarget_motec_display_bin(data: bytes, car_key: str) -> bytes:
    """Retarget a `motecdisplay.bin` HRDF header UID to `vehicles\\<car_key>\\motecdisplay.bin`."""
    cb = parse(data)
    cb.set_resource_path(f"vehicles\\{(car_key or 'mod').lower()}\\motecdisplay.bin")
    return cb.to_bytes()


def retarget_cdp_bin(data: bytes, car_key: str) -> bytes:
    """Retarget a `<car>.cdp` HRDF header UID to `vehicles\\<car_key>\\<car_key>.cdp`."""
    cb = parse(data)
    cb.set_resource_path(f"vehicles\\{(car_key or 'mod').lower()}\\{(car_key or 'mod').lower()}.cdp")
    return cb.to_bytes()


def retarget_cgp_bin(
    data: bytes,
    car_key: str,
    *,
    driver_delta: tuple[float, float, float] | None = None,
    bonnet_pos_ams2: tuple[float, float, float] | None = None,
    bumper_pos_ams2: tuple[float, float, float] | None = None,
    body_max_y: float | None = None,
    ground_y_offset: float = 0.0,
) -> bytes:
    """Update `<car>.cgp` onboard / T-Cam / bonnet / bumper cameras and retarget its HRDF UID."""
    cb = parse(data)

    def _valid_vec3(off: int):
        if off + 12 > len(cb.data):
            return None
        v = struct.unpack_from("<3f", cb.data, off)
        if all(math.isfinite(x) and abs(x) < 10.0 for x in v) and v[1] > 0.05:
            return v
        return None

    def _write_vec3(off: int, xyz: tuple[float, float, float]) -> None:
        if off + 12 <= len(cb.data):
            struct.pack_into("<3f", cb.data, off, float(xyz[0]), float(xyz[1]), float(xyz[2]))

    if len(cb.data) >= 0x9C:
        if driver_delta is not None and all(math.isfinite(float(x)) for x in driver_delta) and sum(abs(float(x)) for x in driver_delta) > 1e-4:
            dx, dy, dz = float(driver_delta[0]), float(driver_delta[1]), float(driver_delta[2])
            side = _valid_vec3(CGP_ONBOARD_SIDE_CAM)
            if side is not None:
                sx = side[0] if abs(side[0]) < 0.02 else (side[0] + dx)
                _write_vec3(CGP_ONBOARD_SIDE_CAM, (sx, side[1] + dy, side[2] + dz))
            tcam = _valid_vec3(CGP_TCAM_ROOF_CAM)
            if tcam is not None:
                tx = tcam[0] if abs(tcam[0]) < 0.02 else (tcam[0] + dx)
                ty = tcam[1] + dy
                if body_max_y is not None and math.isfinite(body_max_y):
                    ty = max(ty, float(body_max_y) + 0.05)
                _write_vec3(CGP_TCAM_ROOF_CAM, (tx, ty, tcam[2] + dz))
            htcam = _valid_vec3(CGP_HIGH_TCAM_CAM)
            if htcam is not None:
                hx = htcam[0] if abs(htcam[0]) < 0.02 else (htcam[0] + dx)
                hy = htcam[1] + dy
                tcam_now = _valid_vec3(CGP_TCAM_ROOF_CAM)
                if tcam_now is not None:
                    hy = max(hy, tcam_now[1] + 0.08)
                elif body_max_y is not None and math.isfinite(body_max_y):
                    hy = max(hy, float(body_max_y) + 0.13)
                _write_vec3(CGP_HIGH_TCAM_CAM, (hx, hy, htcam[2] + dz))

        if (
            bonnet_pos_ams2 is not None
            and all(math.isfinite(float(x)) for x in bonnet_pos_ams2)
            and 0.2 < float(bonnet_pos_ams2[1]) < 2.2
            and -3.5 < float(bonnet_pos_ams2[2]) < 1.5
        ):
            _write_vec3(CGP_BONNET_CAM, bonnet_pos_ams2)
        elif abs(float(ground_y_offset)) > 1e-4:
            bon = _valid_vec3(CGP_BONNET_CAM)
            if bon is not None:
                _write_vec3(CGP_BONNET_CAM, (bon[0], bon[1] + float(ground_y_offset), bon[2]))

        if (
            bumper_pos_ams2 is not None
            and all(math.isfinite(float(x)) for x in bumper_pos_ams2)
            and 0.1 < float(bumper_pos_ams2[1]) < 1.8
            and -4.0 < float(bumper_pos_ams2[2]) < 0.5
        ):
            _write_vec3(CGP_BUMPER_CAM, bumper_pos_ams2)
        elif abs(float(ground_y_offset)) > 1e-4:
            bmp = _valid_vec3(CGP_BUMPER_CAM)
            if bmp is not None:
                _write_vec3(CGP_BUMPER_CAM, (bmp[0], bmp[1] + float(ground_y_offset), bmp[2]))

    cb.set_resource_path(f"vehicles\\{(car_key or 'mod').lower()}\\{(car_key or 'mod').lower()}.cgp")
    return cb.to_bytes()


def configure_digital_cockpit_bin(
    data: bytes,
    *,
    display_name: str = "",
    rpm_range: tuple[float, float] | None = None,
    redline: float | None = None,
    car_key: str = "",
) -> bytes:
    """Update a `*_cockpit.bin` with digital `display`, `[ranges] RPMBar`, and `redline` via OMVT.

    Unlike `CockpitBin.set_string`, unpacking/repacking via `ams2kit.omvt.cockpit_bin` can assign
    `display` even when `F_DISPLAY` was NULL (e.g. analog donors) and write `RPMBar` ranges for
    shift LEDs. Falls back cleanly for compact synthetic binaries (<304 bytes).
    """
    cb = parse(data)
    is_omvt_full = len(data) >= 0x18 and data[:3] == MAGIC and data[3] in (3, 5) and len(cb.data) >= 304
    if not is_omvt_full:
        if display_name and cb.ptr(F_DISPLAY) is not None:
            cb.set_string(F_DISPLAY, display_name)
        if car_key:
            cb.set_resource_path(f"vehicles\\{car_key.lower()}\\{car_key.lower()}_cockpit.bin")
        return cb.to_bytes()

    from .omvt import cockpit_bin as _omvt_cbin

    text = _omvt_cbin.unpack_bytes(data)
    blocks: dict[str, list[tuple[str, str]]] = {}
    meta: list[tuple[str, str]] = []
    section: str | None = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s[0] in ";#":
            continue
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
            blocks.setdefault(section, [])
            continue
        k, _, v = s.partition("=")
        k, v = k.strip(), v.strip()
        if section in (None, "cockpit"):
            meta.append((k, v))
        else:
            blocks[section].append((k, v))

    meta_map = dict(meta)
    meta_order = [k for k, _ in meta]

    def _set_meta(key: str, val: str) -> None:
        if key not in meta_map:
            meta_order.append(key)
        meta_map[key] = val

    if car_key:
        uid = pak_tool.path_uid(f"vehicles\\{car_key.lower()}\\{car_key.lower()}_cockpit.bin")
        _set_meta("id", struct.pack("<Q", uid).hex())
    if display_name:
        _set_meta("display", display_name)
    if redline is not None and float(redline) > 0.0:
        _set_meta("redline", f"{float(redline):.1f}")

    if rpm_range is not None and len(rpm_range) >= 2:
        lo, hi = float(rpm_range[0]), float(rpm_range[1])
        if hi > lo > 0.0:
            motec_rows = list(blocks.get("motec") or [])
            motec_keys = {k for k, _ in motec_rows}
            if "SpeedBar" not in motec_keys:
                motec_rows.insert(0, ("SpeedBar", "-1.0"))
            if "RPMBar" not in motec_keys:
                motec_rows.append(("RPMBar", "-1.0"))
            blocks["motec"] = motec_rows

            range_rows = list(blocks.get("ranges") or [])
            range_map = {k: v for k, v in range_rows}
            new_ranges: list[tuple[str, str]] = []
            # RPMBar must live at index 1 in [ranges] (after SpeedBar) for Madness Engine Motec bars
            speed_val = range_map.get("SpeedBar", "-1000.0 1.0")
            new_ranges.append(("SpeedBar", speed_val))
            new_ranges.append(("RPMBar", f"{lo:.1f} {hi:.1f}"))
            for k, v in range_rows:
                if k not in ("SpeedBar", "RPMBar"):
                    new_ranges.append((k, v))
            blocks["ranges"] = new_ranges

    out_lines = ["[cockpit]"]
    for k in meta_order:
        out_lines.append(f"{k} = {meta_map[k]}")
    for sec_name, pairs in blocks.items():
        if not pairs:
            continue
        out_lines.append("")
        out_lines.append(f"[{sec_name}]")
        for k, v in pairs:
            out_lines.append(f"{k} = {v}")
    return _omvt_cbin.pack_bytes("\n".join(out_lines) + "\n")


def describe(data: bytes) -> dict:
    cb = parse(data)
    return {
        "version": cb.head[3], "uid": f"{cb.uid:#018x}", "data_size": len(cb.data),
        "sections": [(f"{tag:#x}", len(raw)) for tag, raw in cb.sections],
        "strings": cb.strings(), "relocs": [hex(r) for r in cb.relocs],
        "enum_fixups": [(hex(f), n) for f, n in cb.enum_fixups],
        "camera_xyz": struct.unpack_from("<3f", cb.data, 0x88) if len(cb.data) >= 0x94 else None,
        "sec_cam_xyz": cb.get_sec_cam(),
        "seat_limits": cb.get_seat_limits(),
        "gauges": {k: {"min": v["min_val"], "points": v["points"]} for k, v in get_gauges(cb).items()},
    }


GAUGE_ROLE_TO_ENUM = {
    "NEEDLE_TACH_CPIT": "eGauge_Tach",
    "NEEDLE_SPEED_CPIT": "eGauge_Speed",
    "NEEDLE_BOOST_CPIT": "eGauge_Boost",
    "NEEDLE_FUEL_CPIT": "eGauge_FuelLevel",
    "NEEDLE_FUELP_CPIT": "eGauge_FuelPressure",
    "NEEDLE_WATER_CPIT": "eGauge_WaterTemp",
    "NEEDLE_OILP_CPIT": "eGauge_OilPressure",
    "NEEDLE_OILT_CPIT": "eGauge_OilTemp",
}

_DEFAULT_GAUGE_RANGES = {
    "eGauge_Tach": (0.0, 8000.0, 250.0),
    "eGauge_Speed": (0.0, 280.0, 240.0),
    "eGauge_Boost": (0.0, 250000.0, 220.0),
    "eGauge_FuelLevel": (0.0, 1.0, 90.0),
    "eGauge_FuelPressure": (0.0, 100.0, 90.0),
    "eGauge_WaterTemp": (40.0, 130.0, 90.0),
    "eGauge_OilPressure": (0.0, 600.0, 90.0),
    "eGauge_OilTemp": (50.0, 150.0, 90.0),
}


def get_gauges(cb: CockpitBin) -> dict:
    """Decode `(min_val, [(val, deg), ...])` gauge sweep tables from `CockpitBin.enum_fixups`."""
    relocs = set(cb.relocs)
    out = {}
    for off, ename in cb.enum_fixups:
        if off + 0x28 > len(cb.data) or (off + 0x20) not in relocs:
            continue
        min_v, step_v, count = struct.unpack_from("<ffI", cb.data, off + 0x10)
        ptr, = struct.unpack_from("<I", cb.data, off + 0x20)
        if count < 1 or ptr + count * 8 > len(cb.data):
            continue
        pts = [struct.unpack_from("<2f", cb.data, ptr + 8 * i) for i in range(count)]
        out.setdefault(ename, {
            "offset": off,
            "min_val": float(min_v),
            "step": float(step_v),
            "count": int(count),
            "ptr": int(ptr),
            "points": [(float(v), float(d)) for v, d in pts],
        })
    return out


def set_gauge(cb: CockpitBin, enum_name: str, min_val: float, max_val: float, max_angle_deg: float) -> bool:
    """Patch all valid entries of `enum_name` (`eGauge_Tach`, etc.) in place inside `cb.data`."""
    relocs = set(cb.relocs)
    patched = False
    for off, ename in cb.enum_fixups:
        if ename != enum_name:
            continue
        if off + 0x28 > len(cb.data) or (off + 0x20) not in relocs:
            continue
        _, _, count = struct.unpack_from("<ffI", cb.data, off + 0x10)
        ptr, = struct.unpack_from("<I", cb.data, off + 0x20)
        if count < 1 or ptr + count * 8 > len(cb.data):
            continue
        struct.pack_into("<f", cb.data, off + 0x10, float(min_val))
        for i in range(count):
            t = (i + 1) / float(count)
            v = float(min_val) + (float(max_val) - float(min_val)) * t
            d = float(max_angle_deg) * t
            struct.pack_into("<2f", cb.data, ptr + 8 * i, v, d)
        patched = True
    return patched


def calibrate_gauges(cb: CockpitBin, needle_roles, analog_specs: dict = None, *, rev_limit: float = 0.0) -> list:
    """Ensure active `NEEDLE_*` gauges in `cb` have non-zero AMS 2 sweep tables matching AC specs."""
    specs = analog_specs or {}
    cur = get_gauges(cb)
    updated = []
    for role in sorted(set(needle_roles or ())):
        ename = GAUGE_ROLE_TO_ENUM.get(role)
        if not ename or ename not in cur:
            continue
        g = cur[ename]
        kind = role.replace("NEEDLE_", "").replace("_CPIT", "")
        sp = specs.get(kind)
        if sp and abs(float(sp.get("sweep_deg", 0.0))) >= 12.0:
            min_v = float(sp.get("min_val", 0.0))
            max_v = float(sp.get("max_val", _DEFAULT_GAUGE_RANGES[ename][1]))
            deg_v = float(sp["sweep_deg"])
            # For digital donors with 0-boost or AC boost in bar (<10), scale to AMS 2 ~Pa if needed
            if ename == "eGauge_Boost" and 0.1 < max_v < 10.0 and g["points"] and g["points"][-1][0] > 1000.0:
                min_v *= 100000.0
                max_v *= 100000.0
            if set_gauge(cb, ename, min_v, max_v, deg_v):
                updated.append(ename)
            continue

        # No unpacked analog_instruments.ini: ensure zero-calibrated (digital) donors get active sweeps
        last_v, last_d = g["points"][-1] if g["points"] else (0.0, 0.0)
        is_dummy_speed = (
            ename == "eGauge_Speed"
            and last_v <= 125.0
            and abs(last_d) <= 95.0
        )
        if abs(last_d) < 1.0 or abs(last_v - g["min_val"]) < 1e-4 or is_dummy_speed:
            min_v, max_v, deg_v = (0.0, 280.0, 240.0) if is_dummy_speed else _DEFAULT_GAUGE_RANGES[ename]
            if ename == "eGauge_Tach" and rev_limit > 2500.0:
                # Round tach dial max up to nearest 1000 RPM above rev limiter
                max_v = float(int((rev_limit + 999) // 1000) * 1000)
            if set_gauge(cb, ename, min_v, max_v, deg_v):
                updated.append(ename)
        elif ename == "eGauge_Tach" and rev_limit > last_v:
            # Analog donor tach max below AC rev limiter: bump dial max cleanly
            new_max = float(int((rev_limit + 999) // 1000) * 1000)
            if set_gauge(cb, ename, g["min_val"], new_max, last_d):
                updated.append(ename)
    return updated
