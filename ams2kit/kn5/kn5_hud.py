"""Custom Assetto Corsa -> Automobilista 2 digital HUD (`.bgui` + `.dds` + `motecdisplay.bin`) generator.

Instead of inheriting the donor car's unrelated HUD layout (and collapsing multi-screen cockpits onto
a single display), this module builds a native Madness Engine `GUI\\display_<car>.bgui` + `GUI\\display_<car>.dds`
atlas directly from the AC `.kn5` display meshes, textures, and `data/digital_instruments.ini` (or `data.acd`):

  - Supports 1, 2, or 3+ independent screens simultaneously (e.g. steering-wheel LCD + center console panel).
  - Extracts & UV-crops each screen's genuine AC display artwork from the `.kn5` (or active skin folder).
  - Projects AC `digital_instruments.ini` `[ITEM_*]` 3D anchors (or KN5 dummy/anchor nodes) onto each screen's
    atlas region as live Madness Engine telemetry widgets (`Gear`, `Speed`, `RPM`, `LapTime`, `WaterTemp`,
    `OilTemp`, `OilPressure`, `Fuel`, `TyrePressureFL..RR`, `TCSetting`, `ABSSetting`, progressive `RPM_GRAPH`).
  - Emits progressive color-coded shift LEDs (`display_led_off1..N` + `RPMbarContainer -> RPMbar1..60`) on the
    MFD canvas and maps both steering-wheel and dashboard 3D shift LEDs synchronously by their RPM thresholds.
"""
from __future__ import annotations

import io
import math
from pathlib import Path
import struct

import numpy as np
from PIL import Image, ImageDraw

from .. import cockpit, pak_tool, textures
from . import kn5_classify
from .kn5_read import Kn5File

# Verified 32-bit case-insensitive Madness Engine `BHashCode` values extracted from official AMS 2 `.bgui` files
WIDGET_HASHES = {
    "Container": 0x148B26E0,
    "page1": 0x900FCEE1,
    "Page 1": 0xB4B54870,
    "on": 0x7FDD3CE2,
    "On": 0x7FDD3CE2,
    "off": 0x2B6C7253,
    "Layer": 0x016C91CB,
    "Page": 0xF62DE128,
    "Layer_Layer": 0x9526B6B8,
    "Layer_page1": 0x72C33846,
    "Layer_on": 0xD6EC9627,
    "display_background": 0x5C3D1F05,
    "Plain": 0x75203F9C,
    "Gear": 0x70CDB2B9,
    "Speed": 0xFB6E8B46,
    "RPM": 0x0D7DB664,
    "LapTime": 0xC6749756,
    "LapTimeBest": 0x76A4C0F7,
    "LapDeltaBest": 0xF3EF2E22,
    "LapDeltaLast": 0x08B7E4B4,
    "SplitTime": 0xECB763EE,
    "Lap": 0xBA4F3BD0,
    "LapsTotal": 0x2A535697,
    "Position": 0xE66CF0CC,
    "Time": 0x6B54C545,
    "Fuel": 0x41579F07,
    "FuelDelta": 0x923324E5,
    "FuelLastLap": 0xE9C7EA30,
    "FuelAverageLap": 0x5727B7DF,
    "FuelPressure": 0xB31E79BB,
    "WaterTemp": 0xEC3F66A0,
    "WaterPressure": 0x28BCAD56,
    "OilTemp": 0xA7A75CF3,
    "OilPressure": 0x9416BFBC,
    "GearboxTemp": 0x647F0D9A,
    "PitSpeedLimit": 0xA1E36020,
    "TurboBoost": 0x548BB3BA,
    "KERS": 0x508CE4B4,
    "KERSDeploymentModeName": 0xB56017E1,
    "KERSPower": 0xA744D65F,
    "map": 0x71359523,
    "TyrePressureFL": 0x7D96D2E4,
    "TyrePressureFR": 0xDFF61378,
    "TyrePressureRL": 0x0B77687C,
    "TyrePressureRR": 0xDA091EFB,
    "TyreTempFL": 0x19A8B63D,
    "TyreTempFR": 0x69EA5AE4,
    "TyreTempRL": 0x2683E7D9,
    "TyreTempRR": 0xE1396EDC,
    "BrakeTempFL": 0x3CACE7DB,
    "BrakeTempFR": 0xB7FA298D,
    "BrakeTempRL": 0xC1ACE340,
    "BrakeTempRR": 0x2920AEAA,
    "TCSetting": 0x9BF955E1,
    "ABSSetting": 0xF4DA8CA5,
    "BrakeBalance_F": 0xE1D10E73,
    "Brakebalance_F": 0xE1D10E73,
    "Battery": 0x4CBE57AB,
    "AmbientTemp": 0x30FA03BB,
    "Text": 0x5F5D2B52,
    "RPMbarContainer": 0x44FFE075,
    "TCStateContainer": 0xEB1895BD,
    "ABSStateContainer": 0xE8AA99D0,
    "PitLimiterActiveContainer": 0x2766A3C2,
    "DRSStateContainer": 0x1B46153A,
    "DRSStateEnabledNow": 0x80D194D4,
    "DRSStateAvailableNow": 0xEE1B8E90,
    "DRSStateAvailableNextZone": 0x581D439F,
    "TyreLockStateContainerFL": 0xFAAD7C71,
    "TyreLockStateContainerFR": 0xDE2851DD,
    "TyreLockStateContainerRL": 0x617365BE,
    "TyreLockStateContainerRR": 0x5565839F,
    "Layer_Laptime": 0x3BC97727,
    "Pitlimiter": 0x4663632A,
    "PITLIMITER": 0x4663632A,
    "Pitlights": 0x65F84D23,
    "display_led_lock_fl": 0x2105B723,
    "display_led_lock_fr": 0x7E9900C4,
    "display_led_slip_rl": 0xA723A0B1,
    "FUELLEVELbarContainer": 0x1F5E22ED,
    "WATERTEMPbarContainer": 0x6E3AFD14,
    "OILTEMPbarContainer": 0x57979508,
    "KERSbarContainer": 0xDD580345,
}

_RPMBAR_HASHES = [
    0xB2E9E200, 0xC3055350, 0xEE4CFFF9, 0xF060AC92, 0xD8DB8EF0, 0x14B3B980, 0xF0F85E0E, 0xE8C06A9F,
    0x4E5D82D4, 0x83E9BA90, 0xC26378F7, 0xF0DF00D9, 0x32F416A1, 0x6A10485D, 0x810298BE, 0x5F68FE26,
    0x5B44C95D, 0x2925738B, 0x5C3E0D0E, 0x4931BF18, 0xBF861B6B, 0x7031520E, 0x8E6214E5, 0xAB6EB1BB,
    0xAF606F5F, 0xF98B1260, 0xFD51C152, 0x057A8C75, 0xA4C261C8, 0x03ADCAB6, 0xB74395FE, 0xD52B48E2,
    0xD3E322EF, 0xACA19A20, 0x6D565BAA, 0x351F0C20, 0xC694686C, 0x1638865B, 0x94766BE8, 0xFD29BC2A,
    0x5C127549, 0xB84765CD, 0x0A626317, 0xA32C659A, 0x2BD3268C, 0xF2BD798A, 0x26A853C1, 0xB09A9562,
    0xB5C39EBE, 0x3A12F28E, 0xD400893B, 0xD17F6881, 0xBAC4D6EA, 0x51E7A9F0, 0xF24EA510, 0xD933A555,
    0x38258762, 0xB5806892, 0xD855F734, 0xEC42E391, 0xCBDAF1AC, 0xD48A737A, 0xAF109173, 0xA65B983A,
]
for _i, _h in enumerate(_RPMBAR_HASHES, start=1):
    WIDGET_HASHES[f"RPMbar{_i}"] = _h

_LED_OFF_HASHES = [
    0x7244CF35, 0xA947E504, 0x96011A08, 0xACD65E6E, 0xCD5B3930, 0x6BA41E98, 0x9CBA1BDE, 0xFADE61F1,
    0xD27E41BC, 0x1F4DE7BA, 0xBAD72C8F, 0xBD8B03B6, 0xD96C248B, 0x131DD041, 0x92F5EF58, 0x16ED5E55,
    0x23AA40EA, 0xC9B12D74, 0xC7E2CDE5, 0x65BE3AD0, 0x9462D747, 0xC400DE38, 0xD75D222F, 0xFD2CFB72,
]
for _i, _h in enumerate(_LED_OFF_HASHES, start=1):
    WIDGET_HASHES[f"display_led_off{_i}"] = _h

# Built-in AMS 2 fonts (always present in Pakfiles/HUDDISPLAY.bff & GUI) and their native pixel line heights
_STD_FONTS = [
    (29.0, "GUI\\font_arial_bold_20.bfont"),
    (45.0, "GUI\\font_arial_bold_32.bfont"),
    (57.0, "GUI\\font_arial_bold_40.bfont"),
    (73.0, "GUI\\font_arial_bold_52.bfont"),
    (84.0, "GUI\\font_arial_bold_60.bfont"),
]
_GEAR_BIG_FONT = (168.0, "GUI\\font_arial_bold_limitedchars_120.bfont")
_LED_FONT = (52.0, "GUI\\font_display_generic_7seg.bfont")
_SEVEN_SEG_CHARS = set("0123456789RNrn:.,-+/ ")


def _choose_bfont(
    target_h_px: float,
    widget_name: str,
    ac_font_hint: str = "",
    sample_text: str = "",
) -> tuple[str, float]:
    """Select built-in AMS 2 `.bfont` and uniform scale factor so glyph line height == `target_h_px`."""
    h = max(float(target_h_px), 10.0)
    needs_alpha = (widget_name in ("Text", "KERSDeploymentModeName")) or any(
        ch not in _SEVEN_SEG_CHARS for ch in (sample_text or "")
    )
    if needs_alpha:
        best_native, best_path = min(_STD_FONTS, key=lambda pair: abs(pair[0] - h))
        return best_path, round(max(0.35, min(h / best_native, 3.2)), 3)
    if any(k in (ac_font_hint or "").lower() for k in ("led", "7seg", "lcd", "dig")) and h >= 16.0:
        native_h, fpath = _LED_FONT
        return fpath, round(max(0.35, min(h / native_h, 4.5)), 3)
    if widget_name == "Gear" and h >= 72.0:
        native_h, fpath = _GEAR_BIG_FONT
        return fpath, round(max(0.35, min(h / native_h, 3.0)), 3)
    best_native, best_path = min(_STD_FONTS, key=lambda pair: abs(pair[0] - h))
    return best_path, round(max(0.35, min(h / best_native, 3.2)), 3)


def _led_sprite_for_rgb(rgb: tuple) -> tuple[str, tuple[int, int, int, int]]:
    """Map an RGB LED color to AMS 2's built-in radial-glow `display_generic_light7_*.dds` sprite."""
    r, g, b = (int(v) for v in rgb[:3])
    if b >= 150 and r < 110 and g < 160:
        return ("display_generic_light7_blue.dds", (255, 255, 255, 255))
    if r >= 170 and g < 90 and b < 90:
        return ("display_generic_light7_red.dds", (255, 255, 255, 255))
    if g >= 150 and r < 110 and b < 110:
        return ("display_generic_light7_green.dds", (255, 255, 255, 255))
    if r >= 170 and g >= 130 and b < 90:
        return ("display_generic_light7_yellow.dds", (255, 255, 255, 255))
    if r >= 170 and b >= 140 and g < 110:
        return ("display_generic_light7_purple.dds", (255, 255, 255, 255))
    return ("display_generic_light7_white.dds", (255, r, g, b))


def _ac_item_to_ams2_widget(item: dict) -> tuple[str, str] | None:
    """Map an AC `digital_instruments.ini` `[ITEM_*]` dict to `(ams2_widget_name, sample_text)`."""
    t = (item.get("type") or "").upper()
    pu = (item.get("parent") or "").upper()
    tyre_n = item.get("tyre_number")
    if "GRAPH" in t or t == "RPM_BAR":
        return None
    if t == "PLACE_HOLDER":
        txt = (item.get("text") or "").strip()
        return ("Text", txt) if txt else None
    if t in ("GEAR", "GEAR_TEXT"):
        return ("Gear", "N")
    if t in ("SPEED", "SPEED_KMH", "SPEED_MPH"):
        return ("Speed", "120")
    if t in ("RPM", "RPM_TEXT"):
        return ("RPM", "6500")
    if t in ("LAPTIME", "LAP_TIME", "CURRENT_LAPTIME"):
        return ("LapTime", "1:32.4")
    if t in ("BEST_LAP", "BEST_LAPTIME", "BESTLAP"):
        return ("LapTimeBest", "1:31.8")
    if t in ("LAST_LAP", "LAST_LAPTIME", "LASTLAP"):
        return ("SplitTime", "1:32.1")
    if t in ("PERF", "DIFF", "DELTA", "LAP_DELTA", "PREDICTIVE"):
        return ("LapDeltaBest", "+0.12")
    if t in ("CURRENT_LAP", "LAP", "LAPS"):
        return ("Lap", "3")
    if t in ("LAPS_TOTAL", "TOTAL_LAPS"):
        return ("LapsTotal", "20")
    if t in ("POSITION", "POS", "PLACE", "RACE_POS"):
        return ("Position", "1")
    if t in ("FUEL", "FUEL_LITERS", "FUEL_LEVEL"):
        return ("Fuel", "42.5")
    if t in ("FUEL_DELTA", "FUEL_EST", "FUEL_LAPS"):
        return ("FuelDelta", "+1.2")
    if t in ("FUEL_CONS", "FUEL_PER_LAP", "FUEL_LAP"):
        return ("FuelLastLap", "2.4")
    if t in ("FUEL_PRESSURE", "FUEL_PRESS"):
        return ("FuelPressure", "3.8")
    if t in ("WATER_TEMP", "WATER", "COOLANT_TEMP", "ENG_TEMP"):
        return ("WaterTemp", "85")
    if t in ("OIL_TEMPERATURE", "OIL_TEMP", "OILT"):
        return ("OilTemp", "98")
    if t in ("OIL_PRESS", "OIL_PRESSURE", "OILP"):
        return ("OilPressure", "5.2")
    if t in ("GEARBOX_TEMP", "GBOX_TEMP", "TRANS_TEMP"):
        return ("GearboxTemp", "92")
    if t in ("TURBO", "BOOST", "TURBO_BOOST", "BOOST_BAR"):
        return ("TurboBoost", "1.2")
    if t in ("KERS", "ERS", "KERS_CHARGE", "ERS_CHARGE", "ERS_BATTERY"):
        return ("KERS", "85")
    if t in ("KERS_INPUT", "ERS_MODE", "ERS_DEPLOY", "MGU_K_DELIVERY"):
        return ("KERSDeploymentModeName", "HOTLAP")
    if t in ("ENGINE_MAP", "MAP", "ECU_MAP", "POWER_MAP"):
        return ("map", "1")
    if t in ("PIT_LIMIT", "PIT_SPEED", "PITLIMIT"):
        return ("PitSpeedLimit", "60")
    if "BRAKE_TEMP" in t:
        idx = tyre_n if tyre_n in (0, 1, 2, 3) else (
            0 if ("LF" in pu or "FL" in pu) else (1 if ("RF" in pu or "FR" in pu) else (2 if ("LR" in pu or "RL" in pu) else 3))
        )
        return (["BrakeTempFL", "BrakeTempFR", "BrakeTempRL", "BrakeTempRR"][idx], "420")
    if "PRESSURE" in t or t == "TYRE_PRESSURE":
        idx = tyre_n if tyre_n in (0, 1, 2, 3) else (
            0 if ("LF" in pu or "FL" in pu or "_ET" in pu) else
            1 if ("RF" in pu or "FR" in pu or "_OT" in pu) else
            2 if ("LR" in pu or "RL" in pu or "_AT" in pu) else 3
        )
        return (["TyrePressureFL", "TyrePressureFR", "TyrePressureRL", "TyrePressureRR"][idx], "26.5")
    if "TYRE_TEMP" in t or "TIRE_TEMP" in t:
        idx = tyre_n if tyre_n in (0, 1, 2, 3) else (
            0 if ("LF" in pu or "FL" in pu) else (1 if ("RF" in pu or "FR" in pu) else (2 if ("LR" in pu or "RL" in pu) else 3))
        )
        return (["TyreTempFL", "TyreTempFR", "TyreTempRL", "TyreTempRR"][idx], "82")
    if t in ("TC_LEVEL", "TC", "TRACTION_CONTROL"):
        return ("TCSetting", "3")
    if t in ("ABS_LEVEL", "ABS"):
        return ("ABSSetting", "3")
    if t in ("BRAKE_BIAS", "BRAKE_BALANCE", "BBAL"):
        return ("BrakeBalance_F", "58")
    if t in ("CLOCK", "TIME", "AMBIENT_TIME"):
        return ("Time", "14:00")
    if t in ("BATTERY", "VOLTS", "VOLTAGE"):
        return ("Battery", "13.8")
    if t in ("AMBIENT_TEMP", "AIR_TEMP"):
        return ("AmbientTemp", "24")
    return None


def _pack_widget_base(
    name: str,
    wid: int,
    rect: tuple,
    *,
    align_byte: int = 3,
    is_root: bool = False,
    layer_state_idx: int = -1,
) -> bytes:
    """Pack widget header + 49-byte base block matching official AMS 2 `.bgui` v2.25 binary layout.

    Verified across vanilla `display_ligier_jsp320.bgui`, `display_oreca_07.bgui`, `display_alpine_a110_gt4.bgui`,
    `display_mclaren_720s_gt3.bgui`, and `display_mclaren_mp48.bgui`:
      - `base49[24]` = alignment (`0x0F` for `Layer_*`, `2`=center / `3`=left / `6`=right)
      - `base49[29]` = `0x00`
      - `base49[36:40]` = `int32 layer_state_idx` (`0, 1, ...` on `Layer_*`, `-1` (`0xFFFFFFFF`) on ALL other widgets,
        including transparent containers such as `RPMbarContainer`, `TCStateContainer`, `PitLimiterActiveContainer`!)
    """
    nb = name.encode("latin-1")
    wh = WIDGET_HASHES[name]
    x, y, w, h = (float(v) for v in rect)
    out = bytearray()
    out.append(len(nb))
    out.extend(nb)
    out.extend(struct.pack("<II4f2f4f", wh, int(wid), x, y, w, h, 0.0, 0.0, -1000.0, -1000.0, 1000.0, 1000.0))
    if is_root:
        out.extend(bytes([3, 0]) + b"\x00" * 10 + b"\xff\xff\xff\xff\x00" + b"\x00" * 8)
    else:
        state_bytes = struct.pack("<i", int(layer_state_idx))
        out.extend(bytes([align_byte, 2, 0, 0, 0, 0]) + b"\x00" * 6 + state_bytes + b"\x00\x0d\xd1\x49\xbd\x00\x00\x00\x00")
    return bytes(out)


def _pack_type3(
    name: str,
    wid: int,
    rect: tuple,
    *,
    tex_name: str = "",
    argb: tuple = (0, 255, 255, 255),
    children_bytes: bytes = b"",
    num_children: int = 0,
    layer_state_idx: int = -1,
) -> bytes:
    a, r, g, b = (int(v) & 0xFF for v in argb)
    out = bytearray(struct.pack("<I", 3))
    out.extend(
        _pack_widget_base(
            name, wid, rect,
            align_byte=(0x0F if name.startswith("Layer_") else 3),
            layer_state_idx=layer_state_idx,
        )
    )
    tb = tex_name.encode("latin-1")
    out.extend(struct.pack("<IB", 1, len(tb)))
    out.extend(tb)
    # 103-byte Type 3 Image/Panel payload verified against official AMS 2 `.bgui` files
    payload = bytearray(103)
    struct.pack_into("<4f", payload, 0, 0.0, 0.0, 1.0, 1.0)
    struct.pack_into("<2f", payload, 55, 1.0, 1.0)
    payload[75:79] = bytes([a, r, g, b])
    struct.pack_into("<f", payload, 79, 1.0)
    out.extend(payload)
    out.extend(struct.pack("<I", int(num_children)))
    out.extend(children_bytes)
    return bytes(out)


def _pack_type4(name: str, wid: int, rect: tuple, *, font_path: str, scale: float, argb: tuple, align_byte: int, sample_text: str) -> bytes:
    a, r, g, b = (int(v) & 0xFF for v in argb)
    out = bytearray(struct.pack("<I", 4))
    out.extend(_pack_widget_base(name, wid, rect, align_byte=align_byte, layer_state_idx=-1))
    fb = font_path.encode("latin-1")
    out.append(len(fb))
    out.extend(fb)
    out.extend(struct.pack("<I", 0))
    out.extend(bytes([a, r, g, b]))
    out.extend(struct.pack("<I2f", 0, float(scale), 1.0))
    out.extend(b"\x00" * 38)
    s_u16 = (sample_text or "0").encode("utf-16le")
    out.extend(struct.pack("<I", len(s_u16) // 2))
    out.extend(s_u16)
    out.extend(struct.pack("<I", 0))  # 0 children
    return bytes(out)


def _pack_bgui_page(name: str, layer_indices: list[int]) -> bytes:
    """Serialize one Page entry matching vanilla `display_ligier_jsp320.bgui` / `display_oreca_07.bgui`."""
    pb = name.encode("latin-1")
    return (
        bytes([len(pb)]) + pb
        + struct.pack("<II", WIDGET_HASHES[name], len(layer_indices))
        + b"\x00" * 20
        + b"".join(struct.pack("<I", int(i)) for i in layer_indices)
        + struct.pack("<II", 0, 0x0E)
        + b"\x00" * 14
    )


def build_bgui_bytes(
    canvas_w: float,
    canvas_h: float,
    dds_filename: str,
    bg_rect: tuple,
    text_widgets: list,
    led_off_rects: list,
    rpm_steps: list,
    *,
    state_led_slots: dict | None = None,
) -> bytes:
    """Serialize a complete standalone AMS 2 `.bgui` binary (v2.25, zero external `.bspr` dependencies).

    `text_widgets`: `[{'name', 'rect': (x,y,w,h), 'font', 'scale', 'argb': (a,r,g,b), 'align': 2|3|6, 'sample'}]`
    `led_off_rects`: `[(x, y, w, h), ...]` (up to 24 unlit dark LED backing slots)
    `rpm_steps`: `[{'rect': (x,y,w,h), 'argb': (a,r,g,b)}, ...]` (1..64 progressive `RPMbar1..N` steps relative to `RPMbarContainer`)
    `state_led_slots`: optional dict `{'pit'|'tc'|'abs'|'drs'|'lock': (x, y, w, h)}` emitting live Madness Engine state LEDs
    """
    cw, ch = float(canvas_w), float(canvas_h)
    next_id = 1

    def alloc_id() -> int:
        nonlocal next_id
        wid = next_id
        next_id += 1
        return wid

    root_id = alloc_id()       # 1: Container
    layer_p1_id = alloc_id()   # 2: Layer_page1

    layer_children_blobs = bytearray()
    layer_tree = []

    # 1. Background atlas DDS image
    bg_id = alloc_id()
    layer_children_blobs.extend(
        _pack_type3("display_background", bg_id, bg_rect, tex_name=dds_filename, argb=(255, 255, 255, 255))
    )
    layer_tree.append((bg_id, []))

    # 2. Unlit dark LED slot backings (`display_led_off1..K`)
    for idx_l, lrect in enumerate(led_off_rects[:24], start=1):
        lid = alloc_id()
        lname = f"display_led_off{idx_l}"
        layer_children_blobs.extend(
            _pack_type3(lname, lid, lrect, tex_name="display_generic_light7_off.dds", argb=(255, 255, 255, 255))
        )
        layer_tree.append((lid, []))

    # 3. Progressive RPM bar & shift LEDs (`RPMbarContainer -> RPMbar1..N`)
    if rpm_steps:
        rc_id = alloc_id()
        rpm_blobs = bytearray()
        rpm_sub_tree = []
        for idx_r, step in enumerate(rpm_steps[:64], start=1):
            rid = alloc_id()
            rname = f"RPMbar{idx_r}"
            rpm_blobs.extend(
                _pack_type3(rname, rid, step["rect"], tex_name=step.get("tex", ""), argb=step["argb"])
            )
            rpm_sub_tree.append((rid, []))
        layer_children_blobs.extend(
            _pack_type3(
                "RPMbarContainer", rc_id, (0.0, 0.0, cw, ch), tex_name="",
                argb=(0, 255, 255, 255), children_bytes=bytes(rpm_blobs), num_children=len(rpm_sub_tree),
            )
        )
        layer_tree.append((rc_id, rpm_sub_tree))

    # 3b. Live Secondary State LEDs (Pit Limiter, TC, ABS, DRS, Wheel Lockup)
    # Match Ferrari 296 GT3 reference: wrap child sprite `(0, 0, w, h)` inside each transparent state container
    if state_led_slots:
        if "pit" in state_led_slots:
            pr = state_led_slots["pit"]
            pid = alloc_id()
            pid_c = alloc_id()
            pit_child = _pack_type3(
                "PITLIMITER", pid_c, (0.0, 0.0, pr[2], pr[3]),
                tex_name="display_generic_light7_white.dds", argb=(255, 255, 145, 0),
            )
            layer_children_blobs.extend(
                _pack_type3(
                    "PitLimiterActiveContainer", pid, pr, tex_name="",
                    argb=(0, 255, 255, 255), children_bytes=pit_child, num_children=1,
                )
            )
            layer_tree.append((pid, [(pid_c, [])]))
        if "tc" in state_led_slots:
            tr = state_led_slots["tc"]
            tid_s = alloc_id()
            tid_c = alloc_id()
            tc_child = _pack_type3(
                "display_led_slip_rl", tid_c, (0.0, 0.0, tr[2], tr[3]),
                tex_name="display_generic_light7_blue.dds", argb=(255, 255, 255, 255),
            )
            layer_children_blobs.extend(
                _pack_type3(
                    "TCStateContainer", tid_s, tr, tex_name="",
                    argb=(0, 255, 255, 255), children_bytes=tc_child, num_children=1,
                )
            )
            layer_tree.append((tid_s, [(tid_c, [])]))
        if "abs" in state_led_slots:
            ar = state_led_slots["abs"]
            aid_s = alloc_id()
            aid_c = alloc_id()
            abs_child = _pack_type3(
                "Plain", aid_c, (0.0, 0.0, ar[2], ar[3]),
                tex_name="display_generic_light7_yellow.dds", argb=(255, 255, 255, 255),
            )
            layer_children_blobs.extend(
                _pack_type3(
                    "ABSStateContainer", aid_s, ar, tex_name="",
                    argb=(0, 255, 255, 255), children_bytes=abs_child, num_children=1,
                )
            )
            layer_tree.append((aid_s, [(aid_c, [])]))
        if "drs" in state_led_slots:
            drs_r = state_led_slots["drs"]
            did_c = alloc_id()
            did_av = alloc_id()
            did_en = alloc_id()
            drs_children = (
                _pack_type3(
                    "DRSStateAvailableNow", did_av, drs_r,
                    tex_name="display_generic_light7_yellow.dds", argb=(255, 255, 255, 255),
                )
                + _pack_type3(
                    "DRSStateEnabledNow", did_en, drs_r,
                    tex_name="display_generic_light7_green.dds", argb=(255, 255, 255, 255),
                )
            )
            layer_children_blobs.extend(
                _pack_type3(
                    "DRSStateContainer", did_c, (0.0, 0.0, cw, ch), tex_name="",
                    argb=(0, 255, 255, 255), children_bytes=drs_children, num_children=2,
                )
            )
            layer_tree.append((did_c, [(did_av, []), (did_en, [])]))
        if "lock" in state_led_slots:
            lrect = state_led_slots["lock"]
            for lname_lk, child_nm in (
                ("TyreLockStateContainerFL", "display_led_lock_fl"),
                ("TyreLockStateContainerFR", "display_led_lock_fr"),
            ):
                lk_id = alloc_id()
                lk_cid = alloc_id()
                lk_child = _pack_type3(
                    child_nm, lk_cid, (0.0, 0.0, lrect[2], lrect[3]),
                    tex_name="display_generic_light7_red.dds", argb=(255, 255, 255, 255),
                )
                layer_children_blobs.extend(
                    _pack_type3(
                        lname_lk, lk_id, lrect, tex_name="",
                        argb=(0, 255, 255, 255), children_bytes=lk_child, num_children=1,
                    )
                )
                layer_tree.append((lk_id, [(lk_cid, [])]))

    # 4. Live telemetry Text widgets (`Gear`, `Speed`, `RPM`, `LapTime`, `WaterTemp`, `TyrePressure*`, ...)
    for tw in text_widgets:
        tid = alloc_id()
        layer_children_blobs.extend(
            _pack_type4(
                tw["name"], tid, tw["rect"],
                font_path=tw["font"], scale=tw["scale"],
                argb=tw["argb"], align_byte=tw["align"], sample_text=tw["sample"],
            )
        )
        layer_tree.append((tid, []))

    layer_p1_bytes = _pack_type3(
        "Layer_page1", layer_p1_id, (0.0, 0.0, cw, ch), tex_name="",
        argb=(0, 255, 255, 255), children_bytes=bytes(layer_children_blobs), num_children=len(layer_tree),
        layer_state_idx=0,
    )

    # Empty `Layer_on` state layer (state_idx=1) so `ON`/`OFF` headlight state transitions in `motecdisplay.bin` are valid
    layer_on_id = alloc_id()
    layer_on_bytes = _pack_type3(
        "Layer_on", layer_on_id, (0.0, 0.0, cw, ch), tex_name="",
        argb=(0, 255, 255, 255), children_bytes=b"", num_children=0,
        layer_state_idx=1,
    )

    root_tree = [(layer_p1_id, layer_tree), (layer_on_id, [])]
    n_pages = 2

    # Build file header + Root Container (exact 40-byte extra header `<5f3IfI` verified on all vanilla `.bgui`s)
    out = bytearray()
    out.extend(struct.pack("<fII", 2.25, 0, 1))  # version=2.25, 0 external .bspr, 1 root
    out.extend(struct.pack("<I", 1))             # Type 1: Container
    out.extend(_pack_widget_base("Container", root_id, (0.0, 0.0, cw, ch), is_root=True))
    out.extend(struct.pack("<5f3IfI", 0.0, cw, ch, cw, ch, 0x0F, 2, 2, 1.0, 1))

    # States table (2 states: `page1` [idx 0], `on` [idx 1])
    out.extend(struct.pack("<I", 2))
    out.extend(b"\x05page1" + struct.pack("<III", WIDGET_HASHES["page1"], 0x11, 0))
    out.extend(b"\x02on" + struct.pack("<III", WIDGET_HASHES["on"], 0x10, 0))

    # Pages table (2 pages: `Page 1` -> [0], `On` -> [1], plus 12-byte zero font-styles trailer = 130B exact match)
    out.extend(struct.pack("<II", 1, n_pages))
    out.extend(_pack_bgui_page("Page 1", [0]))
    out.extend(_pack_bgui_page("On", [1]))
    out.extend(b"\x00" * 12)

    # Root children (`Layer_page1`, `Layer_on`)
    out.extend(struct.pack("<I", len(root_tree)))
    out.extend(layer_p1_bytes)
    out.extend(layer_on_bytes)

    # Footer (`24 + 4*n_pages` zero bytes + `0x0e` + 18 zero bytes + `1` + recursive widget ID tree)
    def _encode_id_tree(nodes: list) -> bytes:
        buf = bytearray(struct.pack("<I", len(nodes)))
        for w_id, sub in nodes:
            buf.extend(struct.pack("<I", w_id))
            buf.extend(_encode_id_tree(sub))
        return bytes(buf)

    out.extend(b"\x00" * (24 + 4 * n_pages))
    out.extend(struct.pack("<I", 0x0E))
    out.extend(b"\x00" * 18)
    out.extend(struct.pack("<I", 1))
    out.extend(_encode_id_tree(root_tree))
    return bytes(out)


def parse_bgui_widgets(raw: bytes) -> list:
    """Parse widget list from a v2.25 `.bgui` binary (works on both our generated and vanilla AMS 2 `.bgui` files)."""
    off = 0
    _ver, n_bspr = struct.unpack_from("<fI", raw, off)
    off += 8
    for _ in range(n_bspr):
        l = raw[off]
        off += 1 + l
    _n_roots, = struct.unpack_from("<I", raw, off)
    off += 4
    # Root Container (base49 + 40-byte `<5f3IfI` extra header)
    wtype, = struct.unpack_from("<I", raw, off)
    if wtype != 1:
        raise ValueError(f"Expected root Type 1 Container, got {wtype}")
    nl = raw[off + 4]
    off += 5 + nl + 8 + 16 + 49 + 40
    n_states, = struct.unpack_from("<I", raw, off)
    off += 4
    for _ in range(n_states):
        sl = raw[off]
        off += 1 + sl + 12
    _u1, n_pages = struct.unpack_from("<II", raw, off)
    off += 8
    for _pi in range(n_pages):
        pl = raw[off]
        off += 1 + pl + 4  # len + name + hash
        n_layers, = struct.unpack_from("<I", raw, off)
        off += 4 + 20 + 4 * n_layers + 4 + 4 + 14  # 20B + layer_idxs + u32(0) + u32(0x0E) + 14B
    # Post-pages table (12 zero bytes when n_font_styles == 0)
    n_fstyles, = struct.unpack_from("<I", raw, off)
    if n_fstyles != 0:
        raise ValueError(f"Font-styles table (count={n_fstyles}) not supported in simple parser")
    off += 12

    found = []

    def _walk(pos: int) -> tuple[int, list]:
        nc, = struct.unpack_from("<I", raw, pos)
        pos += 4
        tree = []
        for _ in range(nc):
            wt, = struct.unpack_from("<I", raw, pos)
            pos += 4
            nlen = raw[pos]
            pos += 1
            nm = raw[pos:pos + nlen].decode("latin-1")
            pos += nlen
            wh, wid = struct.unpack_from("<II", raw, pos)
            pos += 8
            rect = struct.unpack_from("<4f", raw, pos)
            pos += 16
            base49 = raw[pos:pos + 49]
            pos += 49
            layer_state_idx, = struct.unpack_from("<i", base49, 36)
            rec = {
                "id": wid,
                "type": wt,
                "name": nm,
                "hash": wh,
                "rect": rect,
                "align": base49[24],
                "vis3": base49[29],
                "layer_state_idx": layer_state_idx,
            }
            if wt == 3:
                pos += 4
                tl = raw[pos]
                pos += 1
                rec["tex"] = raw[pos:pos + tl].decode("latin-1")
                pos += tl
                rec["argb"] = tuple(raw[pos + 75:pos + 79])
                pos += 103
            elif wt == 4:
                fl = raw[pos]
                pos += 1
                rec["font"] = raw[pos:pos + fl].decode("latin-1")
                pos += fl
                rec["argb"] = tuple(raw[pos + 4:pos + 8])
                sx, _sy = struct.unpack_from("<2f", raw, pos + 12)
                rec["scale"] = sx
                pos += 20 + 38
                tl, = struct.unpack_from("<I", raw, pos)
                pos += 4
                rec["sample"] = raw[pos:pos + tl * 2].decode("utf-16le", errors="replace")
                pos += tl * 2
            else:
                raise ValueError(f"Unsupported widget type {wt}")
            found.append(rec)
            pos, sub = _walk(pos)
            tree.append((wid, sub))
        return pos, tree

    end_pos, id_tree = _walk(off)
    footer_start = end_pos + (24 + 4 * n_pages) + 4 + 18 + 4

    def _enc(nodes):
        b = bytearray(struct.pack("<I", len(nodes)))
        for wi, sb in nodes:
            b.extend(struct.pack("<I", wi))
            b.extend(_enc(sb))
        return bytes(b)

    if raw[footer_start:] != _enc(id_tree):
        raise ValueError("BGUI footer ID tree mismatch")
    return found


def build_motec_display_bin(car_key: str, *, include_pitlimiter: bool = True) -> bytes:
    """Build a standalone 5-section Q02 v5 `motecdisplay.bin` via OMVT (`_LCD`, `_LCD_LIGHT`, `ON`, `OFF`, `PAGE1`)."""
    from ..omvt import motecdisplay as _omvt_motec

    uid = pak_tool.path_uid(f"vehicles\\{(car_key or 'mod').lower()}\\motecdisplay.bin")
    ident_hex = struct.pack("<Q", uid).hex()
    lines = [
        "[motecdisplay]",
        f"id = {ident_hex}",
        "screen = _LCD",
        "light = _LCD_LIGHT",
        "globalSelfIlluminationFactor = 0.5",
        "states = ON OFF",
        "pages = PAGE1",
    ]
    if include_pitlimiter:
        lines += ["", "[widgets]", "PITLIMITER = 0.5 0.5 0"]
    return _omvt_motec.pack_bytes("\n".join(lines) + "\n")


def _screen_basis_ac(kn5: Kn5File, nodes: list) -> dict:
    """Compute driver-facing orthonormal plane basis `(origin, en, eu, ev, w_m, h_m)` in AC world space."""
    pts = np.concatenate([kn5.world_positions(n) for n in nodes], axis=0).astype(np.float64)
    nrms = np.concatenate([kn5.world_normals(n) for n in nodes], axis=0).astype(np.float64)
    en = nrms.mean(axis=0)
    nl = float(np.linalg.norm(en))
    if nl < 1e-6:
        en = np.array([0.0, 0.0, -1.0], dtype=np.float64)
    else:
        en /= nl
        # In AC world space, +Z is forward and -Z is toward the driver
        if en[2] > 0.0:
            en = -en
    up_hint = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    if abs(float(np.dot(en, up_hint))) > 0.98:
        up_hint = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    # Driver looks along -en (+Z); driver's RIGHT is cross(-en, up_hint) -> points toward -X in AC
    eu = np.cross(-en, up_hint)
    eu /= max(float(np.linalg.norm(eu)), 1e-9)
    if eu[0] > 0.0:
        eu = -eu
    # Screen DOWN is cross(-en, -eu) == cross(en, eu) -> points toward -Y in AC
    ev = np.cross(en, eu)
    ev /= max(float(np.linalg.norm(ev)), 1e-9)
    if ev[1] > 0.0:
        ev = -ev

    center = pts.mean(axis=0)
    rel = pts - center
    px = rel @ eu
    py = rel @ ev
    x0, x1 = float(px.min()), float(px.max())
    y0, y1 = float(py.min()), float(py.max())
    return {
        "center": center,
        "en": en,
        "eu": eu,
        "ev": ev,
        "x0": x0,
        "x1": x1,
        "y0": y0,
        "y1": y1,
        "w_m": max(x1 - x0, 1e-4),
        "h_m": max(y1 - y0, 1e-4),
        "aabb_min": pts.min(axis=0),
        "aabb_max": pts.max(axis=0),
    }


def _extract_panel_bg_image(kn5: Kn5File, panel_nodes: list, bg_overrides: dict, skin_dir=None) -> Image.Image | None:
    """Decode & UV-crop the AC display background texture for `panel_nodes` from KN5 (or active skin)."""
    primary = max(panel_nodes, key=lambda n: n.num_tris)
    mid = bg_overrides.get(primary.index, primary.mat_id)
    if not (0 <= mid < len(kn5.materials)):
        return None
    km = kn5.materials[mid]
    tex_name = km.tex("txDiffuse") or km.tex("txEmissive")
    if not tex_name:
        return None

    raw_bytes = None
    if skin_dir:
        sp = Path(skin_dir)
        if sp.is_dir():
            cand = sp / tex_name
            if cand.is_file():
                raw_bytes = cand.read_bytes()
            else:
                hit = next((f for f in sp.iterdir() if f.is_file() and f.name.lower() == tex_name.lower()), None)
                if hit:
                    raw_bytes = hit.read_bytes()
    if raw_bytes is None:
        kt = kn5.textures_by_name.get(tex_name) or next(
            (v for nm, v in kn5.textures_by_name.items() if nm.lower() == tex_name.lower()), None
        )
        if kt is not None:
            raw_bytes = kt.data
    if not raw_bytes:
        return None

    try:
        im = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    except Exception:
        return None

    # Composite onto dark LCD backing & force opaque alpha so `.bgui` draws solid display artwork
    arr = np.asarray(im, dtype=np.float32)
    alpha = arr[..., 3:4] / 255.0
    rgb = arr[..., :3] * alpha + 12.0 * (1.0 - alpha)
    opaque = np.concatenate([np.clip(rgb, 0, 255).astype(np.uint8), np.full(arr.shape[:2] + (1,), 255, dtype=np.uint8)], axis=-1)
    im_op = Image.fromarray(opaque, mode="RGBA")

    # Determine wrapped UV sub-rectangle sampled by `primary` (or by the bg override mesh if different)
    uv_node = primary
    if primary.index in bg_overrides:
        ov_mid = bg_overrides[primary.index]
        alt = next((n for n in kn5.mesh_nodes() if n.mat_id == ov_mid and n.uv is not None), None)
        if alt is not None:
            uv_node = alt
    if uv_node.uv is None or len(uv_node.uv) < 3:
        return im_op

    uv = np.asarray(uv_node.uv, dtype=np.float64)
    u_span = float(uv[:, 0].max() - uv[:, 0].min())
    v_span = float(uv[:, 1].max() - uv[:, 1].min())
    if u_span < 0.02 or v_span < 0.02:
        return im_op

    u_shift = math.floor(float(uv[:, 0].min()) + 1e-4)
    v_shift = math.floor(float(uv[:, 1].min()) + 1e-4)
    uw = uv[:, 0] - u_shift
    vw = uv[:, 1] - v_shift
    u0, u1 = max(0.0, float(uw.min())), min(1.0, float(uw.max()))
    v0, v1 = max(0.0, float(vw.min())), min(1.0, float(vw.max()))
    if (u1 - u0) < 0.03 or (v1 - v0) < 0.03:
        return im_op

    tw, th = im_op.size
    box = (
        int(max(0, min(tw - 2, round(u0 * tw)))),
        int(max(0, min(th - 2, round(v0 * th)))),
        int(max(2, min(tw, round(u1 * tw)))),
        int(max(2, min(th, round(v1 * th)))),
    )
    cropped = im_op.crop(box)

    # Check UV orientation against 3D driver-facing `(eu, ev)` axes so mirrored AC quads un-mirror cleanly
    basis = _screen_basis_ac(kn5, [uv_node])
    wp = kn5.world_positions(uv_node).astype(np.float64) - basis["center"]
    px = wp @ basis["eu"]
    py = wp @ basis["ev"]
    if float(np.dot(px - px.mean(), uw - uw.mean())) < -1e-6:
        cropped = cropped.transpose(Image.FLIP_LEFT_RIGHT)
    if float(np.dot(py - py.mean(), vw - vw.mean())) < -1e-6:
        cropped = cropped.transpose(Image.FLIP_TOP_BOTTOM)
    return cropped


def _synthesize_fallback_items_from_kn5_nodes(kn5: Kn5File) -> list:
    """Discover instrument anchor dummies/quads (`FT_GEAR`, `MFT_SPEED`, `GEAR`, `LAP`, etc.) when INI is absent."""
    rules = [
        (("MFT_GEAR", "FT_GEAR", "DISP_GEAR", "LCD_GEAR", "GEAR"), "GEAR", 0.028, (255, 255, 255)),
        (("MFT_SPEED", "FT_SPEED", "DISP_SPEED", "SPEED"), "SPEED", 0.016, (255, 255, 255)),
        (("MFT_RPM", "FT_RPM", "DISP_RPM", "RPM"), "RPM", 0.015, (255, 255, 255)),
        (("MFT_LAP_TIME", "FT_LAPTIME", "LAP_TIME", "LAPTIME", "LAP", "RACELOGIC"), "LAPTIME", 0.010, (255, 255, 255)),
        (("MFT_BEST_LAP", "BEST_LAP", "BEST"), "BEST_LAP", 0.009, (255, 255, 255)),
        (("MFT_TIME_DIFF", "TIME_DIFF", "DELTA", "PRED"), "PERF", 0.009, (255, 255, 255)),
        (("FT_ENG_TEMP", "WATERT", "WATER_TEMP"), "WATER_TEMP", 0.011, (255, 255, 255)),
        (("FT_OIL_TEMP", "OILT", "OIL_TEMP"), "OIL_TEMPERATURE", 0.011, (255, 255, 255)),
        (("FT_OIL_PRESS", "OILP", "OIL_PRESS"), "OIL_PRESS", 0.011, (255, 255, 255)),
        (("FT_FUEL_PRESS", "FUELP", "FUEL_PRESS"), "FUEL_PRESSURE", 0.011, (255, 255, 255)),
        (("FT_FUEL", "MFT_FUEL", "FUEL"), "FUEL", 0.011, (255, 255, 255)),
        (("PLF", "MFT_ET"), "PRESSURE", 0.009, (255, 255, 255)),
        (("PRF", "MFT_OT"), "PRESSURE", 0.009, (255, 255, 255)),
        (("PLR", "MFT_AT"), "PRESSURE", 0.009, (255, 255, 255)),
        (("PRR", "MFT_GT"), "PRESSURE", 0.009, (255, 255, 255)),
    ]
    by_upper = {}
    for n in kn5.nodes:
        by_upper.setdefault(n.name.upper(), n)

    items = []
    seen = set()
    for names, typ, sz, col in rules:
        for cand in names:
            if cand in by_upper and cand not in seen:
                seen.add(cand)
                tnum = 0 if cand in ("PLF", "MFT_ET") else (1 if cand in ("PRF", "MFT_OT") else (2 if cand in ("PLR", "MFT_AT") else (3 if cand in ("PRR", "MFT_GT") else None)))
                items.append({
                    "section": f"AUTO_{cand}",
                    "parent": by_upper[cand].name,
                    "type": typ,
                    "position": (0.0, -0.45 * sz, 0.0),
                    "size": sz,
                    "width": 0.0,
                    "height": 0.0,
                    "color": col,
                    "align": "CENTER",
                    "tyre_number": tnum,
                    "text": "",
                    "font": "",
                })
    return items


def _is_racelogic_node(kn5: Kn5File, node_idx: int) -> bool:
    """True for Racelogic / VBox / lap-timer / delta secondary cockpit screens."""
    if not (0 <= node_idx < len(kn5.nodes)):
        return False
    nd = kn5.nodes[node_idx]
    mat_u = kn5.materials[nd.mat_id].name.upper() if (0 <= nd.mat_id < len(kn5.materials)) else ""
    joined = f"{nd.name.upper()} {mat_u}"
    return any(k in joined for k in ("RACELOGIC", "LAPTIME", "LAP_TIMER", "VBOX", "CHRONO", "AIM_SOLO", "DELTA_BOX"))


def _is_rearcam_node(kn5: Kn5File, node_idx: int) -> bool:
    """True for dedicated rear-view camera monitors (`REARCAM`, `CAM_DISPLAY`, `BACKCAM`, `RVM`)."""
    if not (0 <= node_idx < len(kn5.nodes)):
        return False
    nd = kn5.nodes[node_idx]
    mat_u = kn5.materials[nd.mat_id].name.upper() if (0 <= nd.mat_id < len(kn5.materials)) else ""
    joined = f"{nd.name.upper()} {mat_u}"
    return any(k in joined for k in ("REARCAM", "REAR_CAM", "REARVIEW", "CAM_DISPLAY", "BACKCAM", "RVM", "MIRROR_MON"))


def _classify_warn_led_slot(node_name: str, mat_name: str = "", warn_led_kinds: dict | None = None) -> str:
    """Map an AC `WARN_LED` node to a live Madness Engine state LED slot: `'pit'|'tc'|'abs'|'drs'|'lock'`."""
    nl = (node_name or "").lower()
    if warn_led_kinds and nl in warn_led_kinds:
        k = warn_led_kinds[nl]
        if k in ("pit", "tc", "abs", "drs", "lock"):
            return k
    joined = f"{nl} {(mat_name or '').lower()}"
    if any(t in joined for t in ("pit", "limit")):
        return "pit"
    if any(t in joined for t in ("drs", "flap")):
        return "drs"
    if "abs" in joined:
        return "abs"
    if any(t in joined for t in ("lock", "slip")):
        return "lock"
    if any(t in joined for t in ("tc", "traction")):
        return "tc"
    return "pit"


def build_custom_ac_hud(
    kn5: Kn5File,
    plan: kn5_classify.ClassificationPlan,
    display_name: str,
    *,
    ac_data: dict = None,
    car_key: str = "",
    skin_dir=None,
    donor_has_rearcam: bool = False,
) -> dict | None:
    """Build custom AMS 2 `GUI\\<display_name>.bgui` + `GUI\\<display_name>.dds` + `motecdisplay.bin` from AC KN5."""
    acd = ac_data or {}
    dig = acd.get("digital") or {}
    bg_overrides = getattr(plan, "display_bg_overrides", None) or {}
    mirror_nodes = set(getattr(plan, "mirror_nodes", None) or ())
    primary_nodes = set(getattr(plan, "primary_display_nodes", None) or ())
    secondary_nodes = set(getattr(plan, "secondary_display_nodes", None) or ())
    hud_cands = getattr(plan, "hud_candidates", None) or []
    static_override_nodes = {c["node_idx"] for c in hud_cands if (c.get("override") or "").upper() == "STATIC"}

    sw_items = plan.by_role.get("STEERINGWHEEL_CPIT", [])
    dash_items = plan.by_role.get("DISPLAY_CPIT", [])

    sw_lcds = [
        kn5.nodes[a.node_idx] for a in sw_items
        if a.node_idx not in mirror_nodes and a.node_idx not in static_override_nodes
        and (
            lambda dk: dk == "LCD" or (a.node_idx in primary_nodes and dk not in ("RPM_LED", "WARN_LED"))
        )(kn5_classify.classify_display_node(kn5, a.node_idx, ac_data=acd))
    ]
    dash_lcds = [
        kn5.nodes[a.node_idx] for a in dash_items
        if a.node_idx not in mirror_nodes and a.node_idx not in static_override_nodes
        and (
            lambda dk: dk == "LCD" or (a.node_idx in primary_nodes and dk not in ("RPM_LED", "WARN_LED"))
        )(kn5_classify.classify_display_node(kn5, a.node_idx, ac_data=acd))
    ]

    # Separate explicit rear-view camera screens vs live Racelogic/secondary telemetry screens vs static panels
    rearcam_nodes = set()
    static_display_nodes = set(static_override_nodes)
    live_secondary_racelogic = set()
    extra_secondary = {
        n for n in secondary_nodes
        if n not in primary_nodes and n not in mirror_nodes and n not in static_override_nodes
    }
    if primary_nodes:
        for nd in list(sw_lcds) + list(dash_lcds):
            if nd.index not in primary_nodes:
                extra_secondary.add(nd.index)

    for ni in list(extra_secondary):
        if _is_rearcam_node(kn5, ni):
            rearcam_nodes.add(ni)
        elif _is_racelogic_node(kn5, ni):
            # Keep Racelogic / lap-timer screens as LIVE dedicated telemetry panels (like vanilla Oreca 07 Layer_Laptime)
            live_secondary_racelogic.add(ni)
            extra_secondary.discard(ni)
        elif donor_has_rearcam:
            rearcam_nodes.add(ni)
        else:
            static_display_nodes.add(ni)

    for nd in list(sw_lcds) + list(dash_lcds):
        if _is_rearcam_node(kn5, nd.index):
            rearcam_nodes.add(nd.index)

    excluded_lcd = rearcam_nodes | static_display_nodes
    sw_lcds = [nd for nd in sw_lcds if nd.index not in excluded_lcd]
    dash_lcds = [nd for nd in dash_lcds if nd.index not in excluded_lcd]

    all_led_nodes = []
    for role_tag, lst in (("SW", sw_items), ("DASH", dash_items)):
        for a in lst:
            if a.node_idx in mirror_nodes or a.node_idx in static_display_nodes or a.node_idx in rearcam_nodes:
                continue
            dk = kn5_classify.classify_display_node(kn5, a.node_idx, ac_data=acd)
            if dk in ("RPM_LED", "WARN_LED"):
                all_led_nodes.append((role_tag, a.node_idx, kn5.nodes[a.node_idx], dk))

    if not sw_lcds and not dash_lcds and not all_led_nodes:
        return None

    # 1. Cluster LCD meshes into distinct physical screen panels (Steering wheel first, then Main Dash, then Racelogic)
    panels = []
    for grp_tag, lcd_nodes in (("SW", sw_lcds), ("DASH", dash_lcds)):
        clusters = []
        for nd in lcd_nodes:
            c = kn5.world_positions(nd).mean(axis=0)
            nd_rl = _is_racelogic_node(kn5, nd.index)
            placed = False
            for cl in clusters:
                cl_rl = _is_racelogic_node(kn5, cl[0].index)
                if nd_rl != cl_rl:
                    continue
                c0 = kn5.world_positions(cl[0]).mean(axis=0)
                if float(np.linalg.norm(c - c0)) < 0.065:
                    cl.append(nd)
                    placed = True
                    break
            if not placed:
                clusters.append([nd])
        for cl in clusters:
            b = _screen_basis_ac(kn5, cl)
            is_rl = any(_is_racelogic_node(kn5, nd.index) or nd.index in live_secondary_racelogic for nd in cl)
            pkind = "RACELOGIC" if is_rl else ("WHEEL" if grp_tag == "SW" else "MAIN")
            panels.append({"group": grp_tag, "kind": pkind, "nodes": cl, "basis": b, "area": b["w_m"] * b["h_m"]})

    panels.sort(key=lambda p: (0 if p["group"] == "SW" else (2 if p["kind"] == "RACELOGIC" else 1), -p["area"]))
    panels = panels[:3]  # Cap at 3 simultaneous physical screens on 1024x1024 atlas

    canvas_w, canvas_h = 1024, 1024
    atlas = Image.new("RGBA", (canvas_w, canvas_h), (8, 9, 11, 255))

    # 2. Assign each panel its dedicated horizontal band on the 1024x912 screen area (bottom 112px = shift LEDs)
    usable_h = 912
    n_pan = len(panels)
    panel_uv_rects = {}
    if n_pan == 1:
        band_slots = [(0, usable_h)]
    elif n_pan == 2:
        band_slots = [(0, 450), (462, 450)]
    else:
        bh_slot = (usable_h - 16) // max(n_pan, 1)
        band_slots = [(i * (bh_slot + 8), bh_slot) for i in range(n_pan)]

    band_boxes = []
    for pan, (slot_y, slot_max_h) in zip(panels, band_slots):
        b_p = pan["basis"]
        aspect_h = int(round(canvas_w * (b_p["h_m"] / max(b_p["w_m"], 1e-4))))
        bh_p = max(min(slot_max_h, 224), min(aspect_h, slot_max_h))
        band_boxes.append((0, slot_y, canvas_w, bh_p))

    for pan, (bx, by, bw, bh) in zip(panels, band_boxes):
        pan["px_rect"] = (bx, by, bw, bh)
        uv_r = (
            round(bx / float(canvas_w), 5),
            round(by / float(canvas_h), 5),
            round((bx + bw) / float(canvas_w), 5),
            round((by + bh) / float(canvas_h), 5),
        )
        pan["uv_rect"] = uv_r
        for nd in pan["nodes"]:
            panel_uv_rects[nd.index] = uv_r

        bg_img = _extract_panel_bg_image(kn5, pan["nodes"], bg_overrides, skin_dir=skin_dir)
        if bg_img is not None:
            pan["bg_luma"] = float(np.asarray(bg_img, dtype=np.float32)[..., :3].mean())
            resized = bg_img.resize((bw, bh), Image.LANCZOS)
            atlas.paste(resized, (bx, by))
        else:
            pan["bg_luma"] = 16.0
            draw = ImageDraw.Draw(atlas)
            draw.rectangle([bx + 4, by + 4, bx + bw - 5, by + bh - 5], fill=(16, 18, 22, 255), outline=(48, 54, 64, 255), width=2)

    # 3. Project AC `digital_instruments.ini` `[ITEM_*]` onto their owning physical screen panel
    raw_items = list(dig.get("items") or [])
    if not raw_items and panels:
        raw_items = _synthesize_fallback_items_from_kn5_nodes(kn5)

    nodes_by_lower = {}
    mesh_by_lower = {}
    dummy_by_lower = {}
    for nd in kn5.nodes:
        nl = nd.name.lower()
        nodes_by_lower.setdefault(nl, nd)
        if nd.pos is not None and nd.num_tris > 0:
            mesh_by_lower.setdefault(nl, nd)
        elif nd.node_class == 1:
            dummy_by_lower.setdefault(nl, nd)

    text_widgets = []
    rpm_graph_bars = []
    panels_with_widgets = set()

    for item in raw_items:
        par_name = (item.get("parent") or "").strip().lower()
        if not par_name:
            continue
        p_mesh = mesh_by_lower.get(par_name)
        p_dummy = dummy_by_lower.get(par_name) or nodes_by_lower.get(par_name)
        if p_mesh is None and p_dummy is None:
            continue

        # Check if `p_mesh` is an invisible text-box anchor quad (e.g. Ginetta `GEAR`..`PRR` with `TRANSPARENTE`)
        is_anchor_quad = False
        if p_mesh is not None and 0 <= p_mesh.mat_id < len(kn5.materials):
            if kn5.materials[p_mesh.mat_id].name.upper() in kn5_classify._INVISIBLE_ANCHOR_MATS:
                is_anchor_quad = True

        dx, dy, dz = item.get("position") or (0.0, 0.0, 0.0)
        if is_anchor_quad:
            wp_box = kn5.world_positions(p_mesh).astype(np.float64)
            pt_world = wp_box.mean(axis=0)
        elif p_dummy is not None:
            W = np.asarray(p_dummy.world_matrix, dtype=np.float64)
            pt_world = (np.array([dx, dy, dz, 1.0], dtype=np.float64) @ W)[:3]
        else:
            wp_box = kn5.world_positions(p_mesh).astype(np.float64)
            pt_world = wp_box.mean(axis=0) + np.array([dx, dy, dz], dtype=np.float64)

        # Match item to the physical screen panel it sits on
        best_pi = None
        best_score = 1e9
        for pi, pan in enumerate(panels):
            if any(
                nd.name.lower() == par_name
                or any(a.name.lower() == par_name for a in kn5.ancestors(nd)[:3])
                for nd in pan["nodes"]
            ):
                best_pi = pi
                break
            b = pan["basis"]
            rel = pt_world - b["center"]
            depth = abs(float(rel @ b["en"]))
            u_m = float(rel @ b["eu"])
            v_m = float(rel @ b["ev"])
            out_x = max(0.0, b["x0"] - u_m, u_m - b["x1"])
            out_y = max(0.0, b["y0"] - v_m, v_m - b["y1"])
            dist_score = depth + 2.5 * (out_x + out_y)
            if depth < 0.09 and out_x < 0.06 and out_y < 0.06 and dist_score < best_score:
                best_score = dist_score
                best_pi = pi

        if best_pi is None:
            continue

        pan = panels[best_pi]
        b = pan["basis"]
        bx, by, bw, bh = pan["px_rect"]

        # Handle progressive `RPM_GRAPH` bar directly on the screen (e.g. Stock Car `FT_RPM_BAR`)
        typ_u = (item.get("type") or "").upper()
        if "GRAPH" in typ_u or typ_u == "RPM_BAR":
            if p_mesh is not None:
                wp_bar = kn5.world_positions(p_mesh).astype(np.float64) - b["center"]
                ux = (wp_bar @ b["eu"] - b["x0"]) / b["w_m"]
                vy = (wp_bar @ b["ev"] - b["y0"]) / b["h_m"]
                u0_b, u1_b = max(0.0, float(ux.min())), min(1.0, float(ux.max()))
                v0_b, v1_b = max(0.0, float(vy.min())), min(1.0, float(vy.max()))
            else:
                rel = pt_world - b["center"]
                uc = (float(rel @ b["eu"]) - b["x0"]) / b["w_m"]
                vc = (float(rel @ b["ev"]) - b["y0"]) / b["h_m"]
                w_bar = (item.get("width") or (0.8 * b["w_m"])) / b["w_m"]
                h_bar = (item.get("height") or 0.016) / b["h_m"]
                u0_b, u1_b = max(0.0, uc), min(1.0, uc + w_bar)
                v0_b, v1_b = max(0.0, vc - 0.5 * h_bar), min(1.0, vc + 0.5 * h_bar)
            if u1_b - u0_b > 0.05 and v1_b - v0_b > 0.01:
                rpm_graph_bars.append({
                    "rect": (bx + u0_b * bw, by + v0_b * bh, (u1_b - u0_b) * bw, max(6.0, (v1_b - v0_b) * bh)),
                    "color": item.get("color") or (0, 230, 80),
                    "rpm_min": item.get("rpm_min") or 0.0,
                    "rpm_max": item.get("rpm_max") or 0.0,
                })
            continue

        mapped = _ac_item_to_ams2_widget(item)
        if mapped is None:
            continue
        wname, sample = mapped

        if is_anchor_quad:
            wp_q = kn5.world_positions(p_mesh).astype(np.float64) - b["center"]
            ux = (wp_q @ b["eu"] - b["x0"]) / b["w_m"]
            vy = (wp_q @ b["ev"] - b["y0"]) / b["h_m"]
            u_lo, u_hi = max(0.0, float(ux.min())), min(1.0, float(ux.max()))
            v_lo, v_hi = max(0.0, float(vy.min())), min(1.0, float(vy.max()))
            h_px = max(14.0, min((v_hi - v_lo) * bh * 0.96, bh * 0.62))
            w_px = max(h_px * 1.4, (u_hi - u_lo) * bw * 1.15)
            cx_px = bx + 0.5 * (u_lo + u_hi) * bw
            cy_px = by + 0.5 * (v_lo + v_hi) * bh
            rx = cx_px - 0.5 * w_px
            ry = cy_px - 0.5 * h_px
            align_b = 2
            fpath, fscale = _choose_bfont(h_px, wname, item.get("font") or "", sample_text=sample)
        else:
            rel = pt_world - b["center"]
            u_anc = float(np.clip((float(rel @ b["eu"]) - b["x0"]) / b["w_m"], 0.01, 0.99))
            v_bot = float(np.clip((float(rel @ b["ev"]) - b["y0"]) / b["h_m"], 0.03, 0.99))
            sz_m = float(item.get("size") or 0.014)
            is_strip = (b["w_m"] / max(b["h_m"], 1e-4)) >= 3.0
            if is_strip:
                h_cap = 0.64 if wname == "Gear" else 0.56
                h_px = max(14.0, min((sz_m / b["h_m"]) * bh * 0.78, bh * h_cap))
            else:
                h_px = max(14.0, min((sz_m / b["h_m"]) * bh * 0.88, bh * 0.66))
            fpath, fscale = _choose_bfont(h_px, wname, item.get("font") or "", sample_text=sample)
            char_ratio = 0.66 if "7seg" in fpath.lower() else 0.60
            n_eff = max(1.0, sum(0.45 if ch in ".:," else 1.0 for ch in (sample or "0")))
            max_w = float(bw) * 0.44 if is_strip else float(bw)
            w_px = min(max_w, max(h_px * char_ratio * n_eff, 36.0))
            x_anc = bx + u_anc * bw
            al = (item.get("align") or "CENTER").upper()
            if al == "LEFT":
                rx = x_anc
                align_b = 3
            elif al == "RIGHT":
                # Avoid Madness Engine ver=7 bitmap align=6 (which shifts text leftward off `x`);
                # instead center within `[x_anc - w_px, x_anc]` so right edge aligns to `x_anc`.
                rx = x_anc - w_px
                align_b = 2
            else:
                rx = x_anc - 0.5 * w_px
                align_b = 2
            rx = max(float(bx) + 6.0, min(rx, float(bx + bw) - w_px - 6.0))
            if is_strip and (v_bot >= 0.78 or abs(v_bot - 0.5) <= 0.25):
                ry = float(by) + 0.5 * (float(bh) - h_px)
            else:
                pad_y = max(6.0, float(bh) * (0.12 if is_strip else 0.04))
                ry = max(float(by) + pad_y, min(float(by) + v_bot * float(bh) - h_px * 0.92, float(by + bh) - h_px - pad_y))
        cr, cg, cb = item.get("color") or (255, 255, 255)
        if max(cr, cg, cb) < 10:
            if pan.get("bg_luma", 16.0) >= 45.0:
                cr, cg, cb = (10, 12, 10)
            else:
                cr, cg, cb = (240, 240, 240)
        text_widgets.append({
            "name": wname,
            "rect": (round(rx, 2), round(ry, 2), round(w_px, 2), round(h_px, 2)),
            "font": fpath,
            "scale": fscale,
            "argb": (255, cr, cg, cb),
            "align": align_b,
            "sample": sample,
            "_parent": par_name,
        })
        panels_with_widgets.add(best_pi)

    # Drop legacy AC non-CSP static placeholder `Text` items when a live telemetry widget shares the same slot
    live_cells = {
        (w.get("_parent", ""), round((w["rect"][0] + 0.5 * w["rect"][2]) / 24.0), round((w["rect"][1] + 0.5 * w["rect"][3]) / 24.0))
        for w in text_widgets
        if w["name"] != "Text"
    }
    dedup_tw = []
    seen_tw = set()
    for w in text_widgets:
        cell = (w.get("_parent", ""), round((w["rect"][0] + 0.5 * w["rect"][2]) / 24.0), round((w["rect"][1] + 0.5 * w["rect"][3]) / 24.0))
        if w["name"] == "Text" and cell in live_cells:
            continue
        sig = (w["name"], cell[1], cell[2])
        if sig in seen_tw:
            continue
        seen_tw.add(sig)
        w.pop("_parent", None)
        dedup_tw.append(w)
    text_widgets = dedup_tw

    # Fallback default telemetry layout ONLY for screens that had zero INI items and zero KN5 anchor dummies
    for pi, pan in enumerate(panels):
        if pi in panels_with_widgets:
            continue
        bx, by, bw, bh = pan["px_rect"]
        if pan.get("kind") == "RACELOGIC":
            defaults = [
                ("LapTime", (bx + bw * 0.08, by + bh * 0.08, bw * 0.84, bh * 0.30), 2, (255, 255, 255, 255), "1:32.45"),
                ("LapDeltaBest", (bx + bw * 0.14, by + bh * 0.42, bw * 0.72, bh * 0.28), 2, (255, 80, 240, 120), "-0.15"),
                ("LapTimeBest", (bx + bw * 0.12, by + bh * 0.72, bw * 0.76, bh * 0.22), 2, (255, 255, 215, 70), "1:31.80"),
            ]
        else:
            defaults = [
                ("Gear", (bx + bw * 0.38, by + bh * 0.24, bw * 0.24, bh * 0.44), 2, (255, 255, 255, 255), "N"),
                ("Speed", (bx + bw * 0.36, by + bh * 0.70, bw * 0.28, bh * 0.20), 2, (255, 255, 255, 255), "180"),
                ("RPM", (bx + bw * 0.36, by + bh * 0.05, bw * 0.28, bh * 0.16), 2, (255, 120, 255, 120), "7200"),
                ("LapTime", (bx + bw * 0.66, by + bh * 0.22, bw * 0.30, bh * 0.16), 2, (255, 255, 255, 255), "1:32.4"),
                ("LapDeltaBest", (bx + bw * 0.66, by + bh * 0.50, bw * 0.30, bh * 0.16), 2, (255, 80, 235, 120), "-0.15"),
                ("WaterTemp", (bx + bw * 0.04, by + bh * 0.22, bw * 0.24, bh * 0.16), 3, (255, 255, 255, 255), "86"),
                ("Fuel", (bx + bw * 0.04, by + bh * 0.50, bw * 0.24, bh * 0.16), 3, (255, 255, 210, 80), "45.0"),
            ]
        for wname, rct, alb, argb, smp in defaults:
            fp, fsc = _choose_bfont(rct[3], wname, sample_text=smp)
            text_widgets.append({
                "name": wname, "rect": tuple(round(v, 2) for v in rct),
                "font": fp, "scale": fsc, "argb": argb, "align": alb, "sample": smp,
            })

    # 4. Build progressive Shift LED strip (`x=16..756, y=942..982`) & live secondary state LEDs (`x=780..1004`)
    sw_rpm_cnt = sum(1 for gt, _, _, dk in all_led_nodes if gt == "SW" and dk == "RPM_LED")
    dash_rpm_cnt = sum(1 for gt, _, _, dk in all_led_nodes if gt == "DASH" and dk == "RPM_LED")
    max_grp_rpm = max(sw_rpm_cnt, dash_rpm_cnt)
    n_slots = max(4, min(max_grp_rpm, 16)) if max_grp_rpm > 0 else 16
    pitch = min(46.0, 740.0 / float(n_slots))
    sw_px = sh_px = min(40.0, pitch - 4.0)
    sy = 942.0
    led_off_rects = []
    slot_uvs = []
    slot_colors = []
    for si in range(n_slots):
        sx = 16.0 + si * pitch
        led_off_rects.append((sx, sy, sw_px, sh_px))
        slot_uvs.append((
            round(sx / canvas_w, 5),
            round(sy / canvas_h, 5),
            round((sx + sw_px) / canvas_w, 5),
            round((sy + sh_px) / canvas_h, 5),
        ))
        frac = si / float(max(n_slots - 1, 1))
        if frac < 0.42:
            slot_colors.append((0, 235, 40))     # Green
        elif frac < 0.74:
            slot_colors.append((255, 210, 0))    # Yellow / Amber
        else:
            slot_colors.append((255, 24, 20))    # Red

    # 5 dedicated live secondary state LED slots (Pit Limiter, TC, ABS, DRS, Wheel Lockup)
    state_led_slots = {
        "pit": (780.0, 942.0, 40.0, 40.0),
        "tc": (826.0, 942.0, 40.0, 40.0),
        "abs": (872.0, 942.0, 40.0, 40.0),
        "drs": (918.0, 942.0, 40.0, 40.0),
        "lock": (964.0, 942.0, 40.0, 40.0),
    }
    state_led_uvs = {
        k: (
            round(r[0] / canvas_w, 5),
            round(r[1] / canvas_h, 5),
            round((r[0] + r[2]) / canvas_w, 5),
            round((r[1] + r[3]) / canvas_h, 5),
        )
        for k, r in state_led_slots.items()
    }

    # Paint LED strip backing pure black with subtle circular dark unlit pockets (zero grey rectangles!)
    draw_a = ImageDraw.Draw(atlas)
    draw_a.rectangle([0, 912, canvas_w - 1, canvas_h - 1], fill=(0, 0, 0, 255))
    for sx, sy, sw_p, sh_p in led_off_rects:
        pad = 3
        draw_a.ellipse([int(sx) + pad, int(sy) + pad, int(sx + sw_p) - pad, int(sy + sh_p) - pad], fill=(18, 18, 22, 255))
    for rx_s, ry_s, rw_s, rh_s in state_led_slots.values():
        pad = 3
        draw_a.ellipse([int(rx_s) + pad, int(ry_s) + pad, int(rx_s + rw_s) - pad, int(ry_s + rh_s) - pad], fill=(18, 18, 22, 255))

    # Resolve per-LED RPM threshold & color from `digital_instruments.ini` when present
    ini_led_info = {}
    for entry in dig.get("rpm_leds") or []:
        ini_led_info[entry["name"].lower()] = (float(entry.get("rpm_switch") or 0.0), entry.get("color"))
    for ser in dig.get("rpm_series") or []:
        names = ser.get("names") or []
        rs, re_v = float(ser.get("rpm_start") or 0.0), float(ser.get("rpm_end") or 0.0)
        for idx_n, nm in enumerate(names):
            t_f = idx_n / float(max(len(names) - 1, 1))
            r_sw = rs + (re_v - rs) * t_f if re_v > rs else 0.0
            ini_led_info.setdefault(nm.lower(), (r_sw, ser.get("color")))

    rev_max = float(
        (acd.get("specs") or {}).get("rev_limit")
        or dig.get("rpm_max")
        or 7500.0
    )
    rpm_switches = [v[0] for v in ini_led_info.values() if v[0] > 500.0]
    rev_start = min(rpm_switches) if rpm_switches else (0.62 * rev_max)
    rev_end = max(max(rpm_switches), rev_start + 500.0) if rpm_switches else (0.97 * rev_max)
    rev_max = max(rev_max, rev_end * 1.01)

    # Map each 3D LED node (separately per group `SW` and `DASH` so both wheel & dash LED rows progress 0..n_slots-1!)
    led_uv_map = {}
    warn_led_kinds = dig.get("warn_led_kinds") or {}
    rpm_led_nodes_by_group = {"SW": [], "DASH": []}
    warn_led_nodes_by_kind = {}
    for grp_tag in ("SW", "DASH"):
        grp_rpm = [(ni, nd) for gt, ni, nd, dk in all_led_nodes if gt == grp_tag and dk == "RPM_LED"]
        grp_warn = [(ni, nd) for gt, ni, nd, dk in all_led_nodes if gt == grp_tag and dk == "WARN_LED"]

        # Order RPM LEDs by INI `rpm_switch` -> trailing integer index -> driver left-to-right (+X -> -X in AC)
        def _led_order(pair):
            _ni, nd = pair
            nl = nd.name.lower()
            if nl in ini_led_info and ini_led_info[nl][0] > 0:
                return (0, ini_led_info[nl][0], 0.0)
            base_nm = nl.split(".")[0]
            nums = [int(x) for x in __import__("re").findall(r"\d+", base_nm)]
            cx = float(kn5.world_positions(nd)[:, 0].mean())
            if nums:
                return (1, float(nums[-1]), -cx)
            return (2, -cx, 0.0)

        grp_rpm.sort(key=_led_order)
        m_cnt = len(grp_rpm)
        for idx_m, (ni, nd) in enumerate(grp_rpm):
            nl = nd.name.lower()
            if nl in ini_led_info and ini_led_info[nl][0] > 0 and rev_end > rev_start:
                frac = (ini_led_info[nl][0] - rev_start) / (rev_end - rev_start)
                si = int(round(max(0.0, min(1.0, frac)) * (n_slots - 1)))
                col_override = ini_led_info[nl][1]
                if col_override and any(c > 0 for c in col_override):
                    slot_colors[si] = col_override
            else:
                si = int(round((idx_m / float(max(m_cnt - 1, 1))) * (n_slots - 1))) if m_cnt > 1 else 0
            # Also check LED material name for explicit color hint (e.g. Ginetta `LEDGREEN`, `LEDYELLOWN`, `LEDBLUE`)
            if 0 <= nd.mat_id < len(kn5.materials):
                mn_u = kn5.materials[nd.mat_id].name.upper()
                if "BLUE" in mn_u:
                    slot_colors[si] = (20, 110, 255)
                elif "GREEN" in mn_u or "VERDE" in mn_u:
                    slot_colors[si] = (0, 235, 45)
                elif "YELLOW" in mn_u or "AMBER" in mn_u:
                    slot_colors[si] = (255, 215, 0)
                elif "RED" in mn_u or "VERMELH" in mn_u:
                    slot_colors[si] = (255, 24, 20)
            led_uv_map[ni] = slot_uvs[si]
            rpm_led_nodes_by_group[grp_tag].append(nd.name)

        for ni, nd in grp_warn:
            mat_nm = kn5.materials[nd.mat_id].name if (0 <= nd.mat_id < len(kn5.materials)) else ""
            wkind = _classify_warn_led_slot(nd.name, mat_nm, warn_led_kinds)
            led_uv_map[ni] = state_led_uvs[wkind]
            warn_led_nodes_by_kind.setdefault(wkind, []).append(nd.name)

    # Build progressive `RPMbar1..N` steps calibrated directly against `rpm_range` in `*_Cockpit.bin`.
    # Madness Engine sweeps `RPMbar1..N` uniformly across `[ranges] RPMBar = lo hi`.
    rpm_steps = []
    if not rpm_graph_bars:
        for si in range(n_slots):
            sp_tex, sp_argb = _led_sprite_for_rgb(slot_colors[si])
            rpm_steps.append({"rect": led_off_rects[si], "argb": sp_argb, "tex": sp_tex})
        rpm_range_out = (round(float(rev_start), 1), round(float(rev_end), 1))
    else:
        bar = rpm_graph_bars[0]
        bx_b, by_b, bw_b, bh_b = bar["rect"]
        bar_lo = float(bar.get("rpm_min") or 0.0)
        if bar_lo <= 0.0 or bar_lo >= rev_start:
            bar_lo = 0.15 * rev_max
        lo_span = max(rev_start - bar_lo, 100.0)
        tot_span = max(rev_end - bar_lo, 200.0)
        n_bar_segs = 24
        n_bar_low = max(1, min(n_bar_segs - 4, int(round(n_bar_segs * (lo_span / tot_span)))))
        seg_w = bw_b / float(n_bar_segs)
        for seg_i in range(n_bar_low):
            cr, cg, cb = (0, 230, 65) if seg_i < 15 else ((255, 205, 0) if seg_i < 20 else (255, 30, 25))
            rpm_steps.append({
                "rect": (round(bx_b + seg_i * seg_w, 2), round(by_b, 2), round(max(seg_w - 1.5, 2.0), 2), round(bh_b, 2)),
                "argb": (255, cr, cg, cb),
                "tex": "",
            })
        bar_hi_idx = n_bar_low
        hi_step = max(1, n_slots // max(1, n_bar_segs - n_bar_low))
        for si in range(n_slots):
            sp_tex, sp_argb = _led_sprite_for_rgb(slot_colors[si])
            rpm_steps.append({"rect": led_off_rects[si], "argb": sp_argb, "tex": sp_tex})
            if bar_hi_idx < n_bar_segs and (si % hi_step == 0):
                bcr, bcg, bcb = (0, 230, 65) if bar_hi_idx < 15 else ((255, 205, 0) if bar_hi_idx < 20 else (255, 30, 25))
                rpm_steps.append({
                    "rect": (round(bx_b + bar_hi_idx * seg_w, 2), round(by_b, 2), round(max(seg_w - 1.5, 2.0), 2), round(bh_b, 2)),
                    "argb": (255, bcr, bcg, bcb),
                    "tex": "",
                })
                bar_hi_idx += 1
        while bar_hi_idx < n_bar_segs:
            bcr, bcg, bcb = (0, 230, 65) if bar_hi_idx < 15 else ((255, 205, 0) if bar_hi_idx < 20 else (255, 30, 25))
            rpm_steps.append({
                "rect": (round(bx_b + bar_hi_idx * seg_w, 2), round(by_b, 2), round(max(seg_w - 1.5, 2.0), 2), round(bh_b, 2)),
                "argb": (255, bcr, bcg, bcb),
                "tex": "",
            })
            bar_hi_idx += 1
        rpm_range_out = (round(float(bar_lo), 1), round(float(rev_end), 1)) if rev_end > bar_lo else (round(float(rev_start), 1), round(float(rev_end), 1))

    dds_filename = f"{display_name}.dds"
    rgba_arr = np.asarray(atlas, dtype=np.uint8)
    dds_bytes = textures.dds_dxt5(rgba_arr)
    bgui_bytes = build_bgui_bytes(
        canvas_w, canvas_h, dds_filename, (0.0, 0.0, float(canvas_w), float(canvas_h)),
        text_widgets, led_off_rects, rpm_steps,
        state_led_slots=state_led_slots,
    )
    eff_car_key = (car_key or display_name.replace("display_", "")).lower()
    motec_bytes = build_motec_display_bin(eff_car_key)

    primary_uv = panels[0]["uv_rect"] if panels else (0.0, 0.0, 1.0, round(usable_h / float(canvas_h), 5))
    diagnostics = {
        "display_name": display_name,
        "car_key": eff_car_key,
        "panels": [
            {
                "group": p["group"],
                "kind": p["kind"],
                "nodes": [nd.name for nd in p["nodes"]],
                "uv_rect": p["uv_rect"],
            }
            for p in panels
        ],
        "rpm_led_nodes": rpm_led_nodes_by_group,
        "warn_led_nodes": warn_led_nodes_by_kind,
        "state_led_slots": sorted(state_led_slots.keys()),
        "rearcam_nodes": [kn5.nodes[ni].name for ni in sorted(rearcam_nodes)],
        "static_display_nodes": [kn5.nodes[ni].name for ni in sorted(static_display_nodes)],
        "widget_names": sorted({w["name"] for w in text_widgets}),
    }
    return {
        "display_name": display_name,
        "bgui_rel": f"GUI/{display_name}.bgui",
        "bgui_bytes": bgui_bytes,
        "dds_rel": f"GUI/{dds_filename}",
        "dds_bytes": dds_bytes,
        "motec_bytes": motec_bytes,
        "lcd_uv": primary_uv,
        "panel_uv_rects": panel_uv_rects,
        "led_uv_map": led_uv_map,
        "rpm_leds": slot_uvs,
        "warn_leds": list(state_led_uvs.values()),
        "state_led_uvs": state_led_uvs,
        "panel_count": len(panels),
        "widget_count": len(text_widgets),
        "rpm_range": rpm_range_out,
        "redline": round(float(rev_max), 1),
        "rearcam_nodes": sorted(rearcam_nodes),
        "static_display_nodes": sorted(static_display_nodes),
        "diagnostics": diagnostics,
        "ac_data": acd,
    }


def compute_display_quad_placement(
    kn5,
    plan,
    ac_data: dict | None = None,
    graphics_offset: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> dict | None:
    """Compute target 3D screen center, bounding radius, and steering-wheel attachment in AMS 2 space.

    Returns `{"pos_ams2": (x, y, z), "radius_m": float, "on_steering_wheel": bool}` or None.
    """
    from . import kn5_geometry as G

    mirror_nodes = set(getattr(plan, "mirror_nodes", None) or ())
    primary_nodes = set(getattr(plan, "primary_display_nodes", None) or ())
    sw_node_idxs = {a.node_idx for a in plan.by_role.get("STEERINGWHEEL_CPIT", [])}
    acd = ac_data or {}

    pts_list = []
    on_steer = False

    # 1. Explicit primary display nodes detected from digital_instruments.ini / classifier
    for ni in sorted(primary_nodes):
        if ni in mirror_nodes or ni < 0 or ni >= len(kn5.nodes):
            continue
        wp = kn5.world_positions(kn5.nodes[ni])
        if len(wp):
            pts_list.append(G.ac_to_ams2_transform(wp, graphics_offset=graphics_offset))
            if ni in sw_node_idxs:
                on_steer = True

    # 2. Fallback to DISPLAY_CPIT meshes (excluding mirrors)
    if not pts_list:
        for a in plan.by_role.get("DISPLAY_CPIT", []):
            if a.node_idx in mirror_nodes:
                continue
            wp = kn5.world_positions(kn5.nodes[a.node_idx])
            if len(wp):
                pts_list.append(G.ac_to_ams2_transform(wp, graphics_offset=graphics_offset))

    # 3. Fallback to LCD nodes inside STEERINGWHEEL_CPIT
    if not pts_list:
        for a in plan.by_role.get("STEERINGWHEEL_CPIT", []):
            if a.node_idx in mirror_nodes:
                continue
            if kn5_classify.classify_display_node(kn5, a.node_idx, ac_data=acd) == "LCD":
                wp = kn5.world_positions(kn5.nodes[a.node_idx])
                if len(wp):
                    pts_list.append(G.ac_to_ams2_transform(wp, graphics_offset=graphics_offset))
                    on_steer = True

    # 4. Last fallback: STEER_HR pivot (e.g. formula wheel display)
    if not pts_list and getattr(plan, "steer_pivot_ac", None) is not None:
        soff, _ = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac, graphics_offset=graphics_offset)
        return {
            "pos_ams2": (float(soff[0]), float(soff[1]) + 0.02, float(soff[2])),
            "radius_m": 0.075,
            "on_steering_wheel": True,
        }

    if not pts_list:
        return None
    all_p = np.concatenate(pts_list, axis=0)
    cent = all_p.mean(axis=0)
    dists = np.linalg.norm(all_p - cent, axis=1)
    rad = float(np.percentile(dists, 95)) if len(dists) else 0.08
    return {
        "pos_ams2": (float(cent[0]), float(cent[1]), float(cent[2])),
        "radius_m": max(0.02, min(rad, 0.30)),
        "on_steering_wheel": on_steer,
    }
