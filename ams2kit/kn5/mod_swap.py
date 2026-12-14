"""Swap the 3D model of an existing Automobilista 2 vehicle MOD using an Assetto Corsa `.kn5`.

Supports THREE clean, safe workflows — strictly targeting MOD vehicles (never vanilla cars):
  1. `mode="replace"` (installed mod in AMS 2):
       Replaces the 3D model directly on an already-installed mod inside AMS 2 (`Vehicles/<car>`,
       `Vehicles/Textures/<car>`, `Vehicles/physics/...`) after taking an automatic one-time backup
       in `<car>/_kn5_backup/`. Restorable in 1 click via `restore_mod_3d()`.
  2. `mode="clone"` (installed mod in AMS 2):
       Clones an installed mod into a brand-new independent vehicle with its own name, `.crd`,
       `Vehicles/<new_key>/`, `Vehicles/Textures/<new_key>/`, `Vehicles/physics/`, `Pakfiles/Vehicles/`,
       `GUI/VehicleImages/`, and `UserData/Mods/<new_name>/` (`vehiclelist.lst`, `driveline.rg`, `.xml`)
       so BOTH the original mod and the new KN5 vehicle appear in the AMS 2 menu! Removable in 1 click
       via `uninstall_clone()`.
  3. `mode="export"` (external unpacked mod folder, e.g. for AMS2CM / JSGME):
       Clones an external mod folder to a clean output folder and replaces the 3D inside it without
       touching the original mod folder.

Physics, engine, gearbox, sound, UI and aero stay untouched — only optional wheel geometry alignment
(`.sdfbin` / `.cdfbin` / `.vdfm`) and cockpit eye position (`*_cockpit.bin`) are updated.
"""
import json
import re
import shutil
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

from .. import buildphys, cockpit as cockpit_mod, crd as crd_mod, donor as donor_mod, game, materials as mats_mod, paks, physics as phys_mod, tyres as tyres_mod
from ..mesh import blend_bridge as BB, meb_read as R, meb_write as W
from . import ac_data as ac_mod, kn5_build as KB, kn5_classify, kn5_geometry as G, kn5_hud, kn5_materials, kn5_read, kn5_vhf

CORNER_TO_AMS = {"FL": "lf", "FR": "rf", "RL": "lr", "RR": "rr"}
_TIRE_RE = re.compile(r"(TIRE|TYRE)[A-Z0-9_]*?_(LF|RF|LR|RR|FL|FR|RL)(_|$)", re.I)


class ModSwapError(ValueError):
    pass


# ------------------------------------------------------------------ Safety & case-insensitive path helpers
def _is_ams2_game_root(path: Path) -> bool:
    p = Path(path).resolve()
    if (p / "AMS2AVX.exe").exists():
        return True
    if (p / "Pakfiles" / "BOOTFLOW.bff").exists() and (p / "Pakfiles" / "PHYSICSPERSISTENT.bff").exists():
        return True
    return False


def _find_parent_ams2_root(path: Path) -> Path | None:
    p = Path(path).resolve()
    for cand in (p, *p.parents[:4]):
        if _is_ams2_game_root(cand):
            return cand
    return None


def _find_ci(root: Path, rel_path: str) -> Path | None:
    """Resolve a backslash/slash relative path case-insensitively inside `root`."""
    cur = Path(root)
    for part in re.split(r"[\\/]+", rel_path.strip("\\/")):
        if not part:
            continue
        direct = cur / part
        if direct.exists():
            cur = direct
            continue
        if not cur.is_dir():
            return None
        low = part.lower()
        hit = next((x for x in cur.iterdir() if x.name.lower() == low), None)
        if hit is None:
            return None
        cur = hit
    return cur if cur.exists() else None


def _rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _clean_vehiclelist_crd(line: str) -> str:
    """Clean one line of `vehiclelist.lst` (strips comments and leading `@` loose-file marker on filename)."""
    s = line.strip()
    if not s or s.startswith(("#", "//", ";")):
        return ""
    parts = re.split(r"[\\/]+", s)
    if parts and parts[-1].startswith("@"):
        parts[-1] = parts[-1][1:]
    return "\\".join(parts)


def _detect_vhf_tyre_corners(vhf_text: str) -> dict:
    """Return {corner: matrix_offset} for TIRE/TYRE LOD nodes present in an exterior `.vhf`."""
    mats = {}
    for m in re.finditer(r'<MATRIX\s+id="(\d+)"\s+Offset="([^"]+)"', vhf_text):
        vals = [float(x) for x in m.group(2).split()]
        if len(vals) == 3:
            mats[m.group(1)] = tuple(vals)
    out = {}
    for m in re.finditer(r'<NODE\s+type="LOD"\s+Name="([^"]+)"\s+MatrixNumber="(\d+)"', vhf_text):
        tm = _TIRE_RE.search(m.group(1))
        if tm and m.group(2) in mats:
            tok = tm.group(2).upper()
            corner = {"LF": "FL", "RF": "FR", "LR": "RL", "RR": "RR"}.get(tok, tok)
            out.setdefault(corner, mats[m.group(2)])
    return out


# ------------------------------------------------------------------ Per-car metadata inspector
def _inspect_single_crd(root: Path, crd_p: Path, *, source_kind: str, user_mod_name: str = "") -> dict:
    txt = crd_p.read_text(encoding="utf-8", errors="replace")
    props = game.crd_props(txt)
    name = props.get("Name") or crd_p.stem
    display = props.get("Vehicle Name") or name
    render_model = props.get("Vehicle Render Model") or f"{name}.vhf"
    cockpit_bin_name = props.get("Cockpit properties") or ""
    phys_model = props.get("Vehicle Physics Model") or name
    shadow_tex = props.get("Shadow Texture") or f"{name}_ambsh.dds"
    try:
        shadow_w = float(props.get("Shadow Width") or 5.0)
    except ValueError:
        shadow_w = 5.0
    try:
        shadow_l = float(props.get("Shadow Length") or 7.0)
    except ValueError:
        shadow_l = 7.0
    driver_char = props.get("Driver Character") or name

    car_dir = crd_p.parent
    car_folder_name = car_dir.name
    vhf_p = _find_ci(car_dir, render_model)

    # Cockpit .bin & cockpit .vhf
    cbin_p = _find_ci(car_dir, cockpit_bin_name) if cockpit_bin_name else None
    cpit_vhf_name = f"{name}_cockpit.vhf"
    eye_pos = None
    if cbin_p and cbin_p.is_file():
        try:
            cb = cockpit_mod.parse(cbin_p.read_bytes())
            cv = cb.get_string(cockpit_mod.F_COCKPIT_VHF)
            if cv:
                cpit_vhf_name = cv
            ep = cb.get_eye_position()
            if ep is not None:
                eye_pos = [round(float(x), 4) for x in ep]
        except Exception:
            pass
    cpit_vhf_p = _find_ci(car_dir, cpit_vhf_name)

    # Loose physics files (searched under root/Vehicles/physics/...)
    vdfm_p = _find_ci(root, f"vehicles/physics/vehicles/{phys_model}.vdfm")
    mrdf_p = _find_ci(root, f"vehicles/physics/statistics/{phys_model}.mrdf")
    sdf_p = None
    cdf_p = None
    phys_dims = {}
    vdfm_wheels = None
    if vdfm_p and vdfm_p.is_file():
        try:
            vb = vdfm_p.read_bytes()
            vf = phys_mod.read_vdfm(vb)
            vdfm_wheels = tyres_mod.read_vdfm_wheels(vb)
            if vf.get("suspension"):
                sdf_p = _find_ci(root, f"vehicles/physics/suspension/{vf['suspension']}.sdfbin")
            if vf.get("chassis"):
                cdf_p = _find_ci(root, f"vehicles/physics/chassis/{vf['chassis']}.cdfbin")
            if sdf_p and sdf_p.is_file():
                sus = phys_mod.Suspension(sdf_p.read_bytes())
                phys_dims = {
                    "wheelbase_m": round(sus.wheelbase, 4),
                    "track_front_m": round(sus.tracks[0], 4),
                    "track_rear_m": round(sus.tracks[1], 4),
                }
        except Exception:
            pass

    # Visual wheel geometry from exterior .vhf
    vis_dims = {}
    has_vhf_tyres = False
    if vhf_p and vhf_p.is_file():
        vtxt = vhf_p.read_text(encoding="utf-8", errors="replace")
        has_vhf_tyres = len(_detect_vhf_tyre_corners(vtxt)) == 4
        try:
            w = BB.visual_wheel_centres(vtxt)
            if len(w) == 4:
                wb = (w["RL"][2] + w["RR"][2]) / 2.0 - (w["FL"][2] + w["FR"][2]) / 2.0
                tf = w["FL"][0] - w["FR"][0]
                tr = w["RL"][0] - w["RR"][0]
                vis_dims = {
                    "wheelbase_m": round(wb, 4),
                    "track_front_m": round(tf, 4),
                    "track_rear_m": round(tr, 4),
                }
        except Exception:
            pass

    meb_count = sum(1 for f in car_dir.iterdir() if f.is_file() and f.suffix.lower() == ".meb")
    mtx_count = sum(1 for f in car_dir.iterdir() if f.is_file() and f.suffix.lower() == ".mtx")
    tyre_mebs = [
        f.name for f in car_dir.iterdir()
        if f.is_file() and f.suffix.lower() == ".meb" and _TIRE_RE.search(f.stem)
    ]

    backup_manifest = car_dir / "_kn5_backup" / "backup_manifest.json"
    clone_meta = None
    if user_mod_name:
        cm_p = root / "UserData" / "Mods" / user_mod_name / "_kn5_clone.json"
        if cm_p.is_file():
            try:
                clone_meta = json.loads(cm_p.read_text(encoding="utf-8"))
            except Exception:
                clone_meta = {"mod_name": user_mod_name}

    return {
        "source_kind": source_kind,
        "root_dir": str(root),
        "user_mod_name": user_mod_name,
        "crd_rel": _rel_posix(crd_p, root),
        "name": name,
        "display": display,
        "manufacturer": props.get("VehicleManufacturer", ""),
        "cls": props.get("Vehicle Class", ""),
        "car_folder": car_folder_name,
        "car_dir_rel": _rel_posix(car_dir, root),
        "render_model": render_model,
        "vhf_rel": _rel_posix(vhf_p, root) if vhf_p else None,
        "cockpit_vhf_name": cpit_vhf_name,
        "cockpit_vhf_rel": _rel_posix(cpit_vhf_p, root) if cpit_vhf_p else None,
        "cockpit_bin_rel": _rel_posix(cbin_p, root) if cbin_p else None,
        "shadow_tex": shadow_tex,
        "shadow_width": shadow_w,
        "shadow_length": shadow_l,
        "driver_char": driver_char,
        "eye_ams2": eye_pos,
        "physics_model": phys_model,
        "vdfm_rel": _rel_posix(vdfm_p, root) if vdfm_p else None,
        "mrdf_rel": _rel_posix(mrdf_p, root) if mrdf_p else None,
        "sdf_rel": _rel_posix(sdf_p, root) if sdf_p else None,
        "cdf_rel": _rel_posix(cdf_p, root) if cdf_p else None,
        "can_align_wheels": bool(sdf_p or vdfm_p),
        "visual_dims": vis_dims,
        "physics_dims": phys_dims,
        "vdfm_wheels": vdfm_wheels,
        "meb_count": meb_count,
        "mtx_count": mtx_count,
        "has_mod_tyres": has_vhf_tyres,
        "loose_tyre_mebs": len(tyre_mebs),
        "has_backup": backup_manifest.is_file(),
        "is_kn5_clone": bool(clone_meta),
    }


# ------------------------------------------------------------------ Installed Mods Discovery (AMS 2 UserData/Mods)
def list_installed_mods(gamedir=None) -> dict:
    """Discover every loose vehicle MOD installed in AMS 2 (`UserData/Mods/*/vehiclelist.lst`).

    Never lists vanilla cars (only mods registered in `UserData/Mods/` with loose `.crd` files under `Vehicles/`).
    """
    g = Path(gamedir).resolve() if gamedir else game.find_game()
    if not g or not g.is_dir():
        return {"game_dir": None, "cars": [], "warnings": ["No se encontró la carpeta de Automobilista 2."]}

    umods = g / "UserData" / "Mods"
    cars = []
    seen_crds = set()
    if umods.is_dir():
        for mdir in sorted(umods.iterdir(), key=lambda p: p.name.lower()):
            if not mdir.is_dir():
                continue
            vlist = _find_ci(mdir, "vehiclelist.lst")
            if not vlist or not vlist.is_file():
                continue
            for raw_ln in vlist.read_text(encoding="utf-8", errors="replace").splitlines():
                rel = _clean_vehiclelist_crd(raw_ln)
                if not rel or not rel.lower().endswith(".crd"):
                    continue
                crd_p = _find_ci(g, rel)
                if not crd_p or not crd_p.is_file():
                    continue
                key = str(crd_p.resolve()).lower()
                if key in seen_crds:
                    continue
                seen_crds.add(key)
                try:
                    info = _inspect_single_crd(g, crd_p, source_kind="installed", user_mod_name=mdir.name)
                    cars.append(info)
                except Exception:
                    continue
    cars.sort(key=lambda c: (1 if c["is_kn5_clone"] else 0, c["display"].lower()))
    return {"game_dir": str(g), "cars": cars, "warnings": []}


def inspect_mod(mod_dir) -> dict:
    """Inspect either an external unpacked AMS 2 mod folder OR an installed mod subfolder inside AMS 2."""
    p = Path(mod_dir).resolve()
    if not p.is_dir():
        raise ModSwapError(f"La carpeta del mod no existe: {p}")

    # Refuse selecting the vanilla AMS 2 game root itself!
    if _is_ams2_game_root(p):
        raise ModSwapError(
            "No se permite seleccionar la carpeta raíz vanilla de Automobilista 2. "
            "Elegí un mod instalado de la lista superior o una carpeta de mod externa."
        )

    # If user picked a subfolder inside AMS 2 (e.g. AMS2\Vehicles\porsche_992_cup), match it against installed MODs!
    parent_game = _find_parent_ams2_root(p)
    if parent_game is not None:
        inst = list_installed_mods(parent_game)
        matched = [
            c for c in inst["cars"]
            if (parent_game / c["car_dir_rel"]).resolve() == p
            or p in (parent_game / c["car_dir_rel"]).resolve().parents
            or (parent_game / "UserData" / "Mods" / c["user_mod_name"]).resolve() == p
        ]
        if not matched:
            raise ModSwapError(
                "Esa carpeta dentro de Automobilista 2 no corresponde a ningún vehículo MOD registrado en UserData\\Mods\\. "
                "Por seguridad, solo se permite trabajar sobre vehículos MOD."
            )
        return {
            "source_kind": "installed",
            "mod_dir": str(parent_game),
            "mod_name": matched[0]["user_mod_name"] or p.name,
            "cars": matched,
            "is_multi_car": len(matched) > 1,
            "warnings": [],
        }

    # External standalone mod folder (e.g. extracted zip/7z for AMS2CM / JSGME)
    crds = sorted(p.rglob("*.crd"), key=lambda x: x.as_posix().lower())
    if not crds:
        raise ModSwapError(
            f"No se encontró ningún archivo .crd dentro de '{p.name}'. "
            "Seleccioná la carpeta raíz del mod (la que contiene Vehicles/ o vehicles/)."
        )
    cars = [_inspect_single_crd(p, crd_p, source_kind="external") for crd_p in crds]
    warnings = []
    if not any(c["vhf_rel"] for c in cars):
        warnings.append("No se encontraron archivos .vhf sueltos en el mod; se generará un .vhf nuevo junto al .crd.")
    return {
        "source_kind": "external",
        "mod_dir": str(p),
        "mod_name": p.name,
        "cars": cars,
        "is_multi_car": len(cars) > 1,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ Preserve mod tyres & shadow nodes from original .vhf
def _extract_preserved_groups(vhf_text: str, keep_tyres: bool, new_hubs: dict, log=print) -> tuple[list, dict]:
    """Parse existing exterior `.vhf` and return `(preserved_groups, tyre_meb_by_corner)` in `kn5_vhf` format."""
    preserved = []
    tyre_mebs = {}
    if not vhf_text:
        return preserved, tyre_mebs

    try:
        root_el = ET.fromstring(vhf_text)
    except ET.ParseError as e:
        log(f"warning: could not parse original .vhf XML ({e}); skipping tyre preservation")
        return preserved, tyre_mebs

    hier = root_el.find("NODE")
    if hier is None:
        return preserved, tyre_mebs

    mats = {}
    for m_el in hier.findall("MATRIX"):
        mid = m_el.attrib.get("id", "")
        off = tuple(float(x) for x in m_el.attrib.get("Offset", "0 0 0").split()[:3])
        quat = tuple(float(x) for x in m_el.attrib.get("Orientation", "0 0 0 1").split()[:4])
        scale = float(m_el.attrib.get("Scale", "1"))
        mats[mid] = (off, quat, scale)

    def parse_sphere(el):
        sp = el.find("SPHERE")
        if sp is None:
            return (0.0, 0.0, 0.0, 0.4)
        c = [float(x) for x in sp.attrib.get("Centre", "0 0 0 1").split()[:3]]
        r = float(sp.attrib.get("Radius", "0.4"))
        return (c[0], c[1], c[2], r)

    for node in hier.findall("NODE"):
        ntype = node.attrib.get("type", "")
        nname = node.attrib.get("Name", "")
        mid = node.attrib.get("MatrixNumber", "0")
        orig_off, orig_quat, orig_scale = mats.get(mid, ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), 1.0))

        tm = _TIRE_RE.search(nname)
        is_shadow = "SHADOW" in nname.upper() and "AMBIENT" not in nname.upper()
        if not ((keep_tyres and tm) or is_shadow):
            continue

        corner = ""
        if tm:
            tok = tm.group(2).upper()
            corner = {"LF": "FL", "RF": "FR", "LR": "RL", "RR": "RR"}.get(tok, tok)

        lods = []
        uflags = 112
        if ntype == "LOD":
            for child in node.findall("NODE"):
                if child.attrib.get("type") == "OBJECT":
                    res = child.find("RESOURCE")
                    if res is not None and res.attrib.get("Filename"):
                        fn = res.attrib["Filename"]
                        uflags = int(child.attrib.get("userflags", uflags))
                        lods.append({"name": child.attrib.get("Name", nname), "filename": fn, "sphere": parse_sphere(child)})
                        if corner:
                            tyre_mebs.setdefault(corner, []).append(fn)
        elif ntype == "OBJECT":
            res = node.find("RESOURCE")
            if res is not None and res.attrib.get("Filename"):
                fn = res.attrib["Filename"]
                uflags = int(node.attrib.get("userflags", uflags))
                lods.append({"name": nname, "filename": fn, "sphere": parse_sphere(node)})
                if corner:
                    tyre_mebs.setdefault(corner, []).append(fn)

        if not lods:
            continue

        off = new_hubs.get(corner, orig_off) if corner else orig_off
        preserved.append({
            "name": nname,
            "offset": off,
            "quat": orig_quat,
            "scale": orig_scale,
            "userflags": uflags,
            "lods": lods,
            "_corner": corner,
            "_orig_offset": orig_off,
        })

    return preserved, tyre_mebs


def _copy_preserved_tyres_for_clone(src_root: Path, dst_car_dir: Path, dst_car_folder: str, preserved_groups: list, created_files: list):
    """Copy loose tyre `.meb`s into the cloned car folder and re-point `preserved_groups` to the copies so the original mod stays 100% untouched."""
    copied = {}
    for g in preserved_groups:
        if not g.get("_corner"):
            continue
        for ld in g["lods"]:
            fn = ld["filename"]
            low = fn.lower()
            if low in copied:
                ld["filename"] = copied[low]
                continue
            src_p = _find_ci(src_root, fn)
            if src_p and src_p.is_file():
                dst_p = dst_car_dir / src_p.name
                shutil.copy2(src_p, dst_p)
                created_files.append(dst_p)
                new_rel = f"vehicles\\{dst_car_folder}\\{src_p.name}"
                # Re-encrypt positions if format 20 and filename stayed same -> same key, copy2 is exact!
                copied[low] = new_rel
                ld["filename"] = new_rel


def _resize_loose_mod_tyres(
    root: Path, preserved_groups: list, plan: kn5_classify.ClassificationPlan,
    *, backup_cb=None, log=print,
) -> int:
    """Scale loose skinned tyre `.meb` files in `root` to match the KN5's tyre dimensions and hub offsets."""
    resized = 0
    seen_files = set()
    for g in preserved_groups:
        corner = g.get("_corner")
        if not corner or corner not in plan.tyre_dims:
            continue
        td = plan.tyre_dims[corner]
        target_outer = td["diameter_m"] * 0.5
        # Prefer exact measured KN5 rim outer radius so the tyre bead seats flush against the rim lip
        target_bead = float(td.get("rim_radius_m") or (td["rim_diameter_in"] * 0.0254 * 0.5))
        target_w = td["width_m"]
        new_off = g["offset"]

        for ld in g["lods"]:
            fn = ld["filename"]
            if fn.lower() in seen_files:
                continue
            p = _find_ci(root, fn)
            if not p or not p.is_file():
                continue
            try:
                m = R.parse(p.read_bytes(), p.name)
                if not m.has_bones:
                    continue
                o0, b0, w0 = tyres_mod.tyre_dims(m)
                if o0 <= 0.05 or w0 <= 0.05:
                    continue
                if backup_cb:
                    backup_cb(p)
                w_scale = float(np.clip(target_w / w0, 0.5, 2.0))
                bead = float(np.clip(target_bead, 0.12, target_outer - 0.025))
                m2 = tyres_mod.resize_tyre_meb(m, target_outer, bead, w_scale)
                # Align CARCASS bone directly to the new wheel hub (x, z) and design-ground height
                # (CARCASS.y = target_outer - 0.003 -> ROAD.y = -0.003, eliminating rim/tyre offset & distortion!)
                bones2 = tyres_mod.tyre_bones(m2)
                if "CARCASS" in bones2:
                    cx, cy, cz = bones2["CARCASS"]
                    want_x, want_y, want_z = float(new_off[0]), float(target_outer - 0.003), float(new_off[2])
                    dx, dy, dz = want_x - cx, want_y - cy, want_z - cz
                    xf = []
                    for x in m2.bone_xforms:
                        xl = list(x)
                        xl[9] += dx
                        xl[10] += dy
                        xl[11] += dz
                        xf.append(tuple(xl))
                    m2.bone_xforms = xf
                p.write_bytes(W.serialize(m2, p.name))
                ld["sphere"] = tuple(m2.sphere)
                seen_files.add(fn.lower())
                resized += 1
            except Exception as e:
                log(f"warning: no se pudo redimensionar neumático {p.name}: {e}")
    return resized


# ------------------------------------------------------------------ Wheel-only physics alignment
def _align_mod_wheels(
    root: Path, sdf_rel: str | None, cdf_rel: str | None, vdfm_rel: str | None,
    visual_dims: dict, plan: kn5_classify.ClassificationPlan,
    *, backup_cb=None, log=print,
) -> dict:
    """Update wheel positions & tyre sizes in `.sdfbin`, `.cdfbin`, and `.vdfm` directly from AC dimensions."""
    dims = plan.dimensions
    kn5_wb = dims.get("wheelbase_m")
    kn5_tf = dims.get("track_front_m")
    kn5_tr = dims.get("track_rear_m")
    if not (kn5_wb and kn5_tf and kn5_tr):
        log("alineación de ruedas omitida: no se pudieron medir las ruedas del .kn5")
        return {"aligned": False, "reason": "no KN5 wheel dimensions"}

    res = {"aligned": False, "updated_files": []}
    moves = None

    if sdf_rel:
        sdf_p = _find_ci(root, sdf_rel)
        if sdf_p and sdf_p.is_file():
            if backup_cb:
                backup_cb(sdf_p)
            sus = phys_mod.Suspension(sdf_p.read_bytes())
            phys_wb, (phys_tf, phys_tr) = sus.wheelbase, sus.tracks
            # Align suspension wheelbase & tracks directly to Assetto Corsa's exact dimensions
            moves = sus.set_geometry(kn5_wb, kn5_tf, kn5_tr)
            sdf_p.write_bytes(sus.to_bytes())
            res["updated_files"].append(_rel_posix(sdf_p, root))
            res["suspension_before"] = {"wheelbase_m": round(phys_wb, 4), "track_front_m": round(phys_tf, 4), "track_rear_m": round(phys_tr, 4)}
            res["suspension_after"] = {"wheelbase_m": round(sus.wheelbase, 4), "track_front_m": round(sus.tracks[0], 4), "track_rear_m": round(sus.tracks[1], 4)}
            log(f"ruedas (.sdfbin) alineadas a AC: wheelbase {phys_wb:.3f} -> {sus.wheelbase:.3f} m, trochas {phys_tf:.3f}/{phys_tr:.3f} -> {sus.tracks[0]:.3f}/{sus.tracks[1]:.3f} m")

            if cdf_rel:
                cdf_p = _find_ci(root, cdf_rel)
                if cdf_p and cdf_p.is_file():
                    if backup_cb:
                        backup_cb(cdf_p)
                    chs = phys_mod.Chassis(cdf_p.read_bytes())
                    chs.shift_axle_points(moves["FL"][1], moves["RL"][1])
                    cdf_p.write_bytes(chs.to_bytes())
                    res["updated_files"].append(_rel_posix(cdf_p, root))

    if vdfm_rel:
        vdfm_p = _find_ci(root, vdfm_rel)
        if vdfm_p and vdfm_p.is_file():
            if backup_cb:
                backup_cb(vdfm_p)
            vb = vdfm_p.read_bytes()
            sizes = None
            td = plan.tyre_dims or {}
            if td.get("FL") or dims.get("tyre_size_front"):
                try:
                    if td.get("FL"):
                        fl_d = td["FL"]
                        rl_d = td.get("RL") or fl_d
                        f_sz = tyres_mod.parse_size({"width": fl_d["width_m"], "diameter": fl_d["diameter_m"], "rim_in": fl_d.get("rim_diameter_in", 0)})
                        r_sz = tyres_mod.parse_size({"width": rl_d["width_m"], "diameter": rl_d["diameter_m"], "rim_in": rl_d.get("rim_diameter_in", 0)})
                        f_sz["text"] = f"{round(fl_d['width_m']*1000)}mm x {round(fl_d['diameter_m']*1000)}mm"
                        r_sz["text"] = f"{round(rl_d['width_m']*1000)}mm x {round(rl_d['diameter_m']*1000)}mm"
                    else:
                        f_sz = tyres_mod.parse_size(dims["tyre_size_front"])
                        r_sz = tyres_mod.parse_size(dims.get("tyre_size_rear") or dims["tyre_size_front"])
                    sizes = {"front": f_sz, "rear": r_sz}
                except Exception:
                    sizes = None
            abs_pos = plan.wheel_centres_ams2 if len(plan.wheel_centres_ams2 or {}) == 4 else None
            new_vb = tyres_mod.write_vdfm_wheels(vb, sizes=sizes, moves=moves, abs_pos=abs_pos)
            if phys_mod.serial_layout_ok(new_vb):
                vdfm_p.write_bytes(new_vb)
                res["updated_files"].append(_rel_posix(vdfm_p, root))
                if sizes:
                    res["tyre_sizes"] = {"front": sizes["front"]["text"], "rear": sizes["rear"]["text"]}
                log(f"neumáticos (.vdfm) alineados a AC: posiciones y medidas ({res.get('tyre_sizes', 'solo posiciones')})")

    res["aligned"] = bool(res["updated_files"])
    return res


def _extract_display_layout_from_meb(dm: R.Meb) -> dict | None:
    """Inspect a donor cockpit `.meb` to extract its Motec LCD UV rect, RPM LED patches, and warning LED patches."""
    return G.extract_display_layout_from_meb(dm)


def _extract_base_display_layout(src_root: Path, cpit_vhf_rel: str | None) -> dict | None:
    """Inspect the base mod's cockpit MEBs (dedicated `*_display*.meb` first, then wheel/interior) for LCD/LED UVs."""
    if not cpit_vhf_rel:
        return None
    cp_p = src_root / cpit_vhf_rel
    if not cp_p.is_file():
        return None
    try:
        root_el = ET.fromstring(cp_p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None

    meb_fns = []
    for node in root_el.iter("NODE"):
        if node.attrib.get("type") != "OBJECT":
            continue
        res = node.find("RESOURCE")
        if res is None or not res.attrib.get("Filename"):
            continue
        fn = res.attrib["Filename"]
        nm = node.attrib.get("Name", "")
        is_disp = ("display" in nm.lower() or "display" in fn.lower())
        meb_fns.append((0 if is_disp else 1, fn))
    meb_fns.sort(key=lambda t: t[0])

    for _, fn in meb_fns:
        p = _find_ci(src_root, fn)
        if p and p.is_file():
            lay = _extract_display_layout_from_meb(R.load(str(p)))
            if lay:
                return lay
    return None


def _ensure_display_and_telemetry(
    kn5,
    src_root: Path,
    source_kind: str,
    car_info: dict,
    plan,
    acd: dict,
    base_layout: dict | None,
    *,
    custom_hud_name: str | None = None,
    skin_dir=None,
    log=print,
) -> dict | None:
    """Build custom AC HUD `.bgui`/`.dds` or resolve donor/Universal MFD display + telemetry data."""
    layout = dict(base_layout) if base_layout else None

    # If vanilla donor keeps its LCD inside steeringwheel_cpit / interior2_cpit (Alpine GT4, Cupra TCR, Alfa 155),
    # extract layout from the car's `_Cockpit.bff` when `_extract_vanilla_display_layout` only checked `*_display*`.
    if layout is None and source_kind == "vanilla":
        pak_dir = _find_ci(src_root, "Pakfiles/Vehicles")
        if pak_dir and pak_dir.is_dir():
            for suf in ("_Cockpit", ""):
                bp = _find_ci(pak_dir, f"{car_info['name']}{suf}.bff") or _find_ci(pak_dir, f"{car_info['car_folder']}{suf}.bff")
                if bp and bp.is_file():
                    try:
                        with paks.PakReader(bp) as r:
                            cands = sorted(
                                [p for p in r.paths if p.lower().endswith(".meb")],
                                key=lambda x: (0 if "display" in x.lower() else (1 if "steeringwheel" in x.lower() else 2), x),
                            )
                            for mp in cands:
                                lay = _extract_display_layout_from_meb(R.parse(r.read(mp), mp.rsplit("\\", 1)[-1]))
                                if lay:
                                    layout = lay
                                    break
                    except Exception:
                        pass
                if layout:
                    break

    has_kn5_disp = bool(plan.by_role.get("DISPLAY_CPIT")) or any(
        kn5_classify.classify_display_node(kn5, a.node_idx, ac_data=acd)
        for a in plan.by_role.get("STEERINGWHEEL_CPIT", [])
    )

    if has_kn5_disp and custom_hud_name != "":
        hud_name = custom_hud_name
        if hud_name is None:
            cf = re.sub(r"[^a-z0-9_]+", "_", (car_info.get("car_folder") or car_info.get("name") or "kn5").lower()).strip("_") or "kn5"
            hud_name = f"display_{cf}"
        try:
            car_k = (car_info.get("car_folder") or car_info.get("name") or "").lower()
            hud = kn5_hud.build_custom_ac_hud(
                kn5, plan, hud_name, ac_data=acd, car_key=car_k, skin_dir=skin_dir,
            )
            if hud:
                layout = dict(hud)
                layout["custom_display_name"] = hud["display_name"]
                layout["ac_data"] = acd
                log(
                    f"HUD AC personalizado ({hud['display_name']}): "
                    f"{hud.get('panel_count', 1)} pantalla(s), "
                    f"{hud.get('widget_count', 0)} widgets, "
                    f"{len(hud.get('rpm_leds') or [])} LEDs RPM"
                )
                return layout
        except Exception as e:
            log(f"aviso: no se pudo generar HUD AC personalizado ({e}); usando MFD donante")

    if has_kn5_disp and layout is None:
        # Analog donor (e.g. ruf_ctr_yellowbird) or missing layout: use Porsche 992 GT3R MFD layout
        fallback_lay = None
        fallback_motec = None
        pak_dir = _find_ci(src_root, "Pakfiles/Vehicles")
        if pak_dir and pak_dir.is_dir():
            gt3_cp = _find_ci(pak_dir, "Porsche_992_GT3R_Cockpit.bff") or _find_ci(pak_dir, "BMW_M4_GT3_Cockpit.bff")
            if gt3_cp and gt3_cp.is_file():
                try:
                    with paks.PakReader(gt3_cp) as r:
                        for mp in r.paths:
                            if "display" in mp.lower() and mp.lower().endswith(".meb"):
                                fallback_lay = _extract_display_layout_from_meb(R.parse(r.read(mp), mp.rsplit("\\", 1)[-1]))
                                if fallback_lay:
                                    break
                except Exception:
                    pass
            hrdf = _find_ci(src_root, "Pakfiles/HRDFPERSISTENT.bff")
            if hrdf and hrdf.is_file():
                try:
                    with paks.PakReader(hrdf) as r:
                        for mp in ("vehicles\\porsche_992_gt3r\\motecdisplay.bin", "vehicles\\bmw_m4_gt3\\motecdisplay.bin"):
                            if mp in r:
                                fallback_motec = r.read(mp)
                                break
                except Exception:
                    pass
        layout = dict(fallback_lay or G.DEFAULT_MFD_LAYOUT)
        layout["fallback_display_name"] = "display_porsche_992_gt3r"
        if fallback_motec:
            layout["motec_bytes"] = fallback_motec
        log("display base no presente en el donante: usando MFD universal (display_porsche_992_gt3r)")

    if layout is not None:
        layout["ac_data"] = acd
    return layout


def _write_custom_hud_files(
    root_dir: Path,
    base_display_layout: dict | None,
    *,
    backup_cb=None,
    created_files: list | None = None,
    log=print,
) -> list[str]:
    """Write generated `GUI/display_<car>.bgui` and `.dds` into a mod or AMS 2 root."""
    if not base_display_layout or not base_display_layout.get("custom_display_name"):
        return []
    written = []
    for key in ("bgui", "dds"):
        rel = base_display_layout.get(f"{key}_rel")
        raw = base_display_layout.get(f"{key}_bytes")
        if not rel or not raw:
            continue
        dst = root_dir / rel.replace("\\", "/")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file():
            if backup_cb:
                backup_cb(dst)
        elif created_files is not None:
            created_files.append(dst)
        dst.write_bytes(raw)
        written.append(rel)
    if written:
        log(f"HUD AC escrito en GUI/: {', '.join(Path(w).name for w in written)}")
    return written


def _apply_cockpit_bin_upgrades(
    cbin_p: Path,
    plan,
    acd: dict,
    base_display_layout: dict | None,
    *,
    align_cockpit_cam: bool = True,
    backup_cb=None,
    created_files: list | None = None,
    log=print,
) -> bool:
    """Update `cockpit.bin` eye position, calibrate `eGauge_*` needle sweeps, and attach custom AC HUD or fallback MFD."""
    if not cbin_p or not cbin_p.is_file():
        return False
    eye_updated = False
    try:
        cb = cockpit_mod.parse(cbin_p.read_bytes())
        changed = False
        if align_cockpit_cam:
            cb.set_eye_position(plan.eye_ams2)
            eye_updated = True
            changed = True
            log(f"cámara cockpit actualizada ({cbin_p.name}): eye={tuple(round(x, 3) for x in plan.eye_ams2)}")

        needle_roles = [r for r in plan.by_role if r.startswith("NEEDLE_")]
        if needle_roles:
            rev_lim = float((acd or {}).get("specs", {}).get("rev_limit") or 0.0)
            cal = cockpit_mod.calibrate_gauges(
                cb, needle_roles, analog_specs=(acd or {}).get("analog_specs"), rev_limit=rev_lim,
            )
            if cal:
                changed = True
                log(f"agujas analógicas calibradas ({cbin_p.name}): {', '.join(cal)}")

        if base_display_layout:
            custom_name = (base_display_layout.get("custom_display_name") or "").strip()
            fallback_name = (base_display_layout.get("fallback_display_name") or "").strip()
            cur_disp = (cb.get_string(cockpit_mod.F_DISPLAY) or "").strip()
            if custom_name:
                if cur_disp.lower() != custom_name.lower():
                    cb.set_string(cockpit_mod.F_DISPLAY, custom_name)
                    changed = True
                    log(f"HUD AC asignado ({cbin_p.name}): {custom_name} (reemplaza '{cur_disp or 'ninguno'}')")
            elif fallback_name:
                if not cur_disp or cur_disp.lower() == "display_dummy_xxxx":
                    cb.set_string(cockpit_mod.F_DISPLAY, fallback_name)
                    changed = True
                    log(f"display MFD asignado ({cbin_p.name}): {fallback_name}")
            if custom_name or fallback_name:
                motec_b = base_display_layout.get("motec_bytes")
                if motec_b:
                    motec_p = cbin_p.parent / "motecdisplay.bin"
                    if motec_p.is_file():
                        if backup_cb:
                            backup_cb(motec_p)
                    elif created_files is not None:
                        created_files.append(motec_p)
                    motec_p.write_bytes(motec_b)

        if changed:
            if backup_cb:
                backup_cb(cbin_p)
            cbin_p.write_bytes(cb.to_bytes())
    except Exception as e:
        log(f"warning: no se pudo actualizar {cbin_p.name}: {e}")
    return eye_updated


# ------------------------------------------------------------------ Shared 3D emitter (used by replace, clone & export)
def _emit_kn5_3d_into_car(
    kn5: kn5_read.Kn5File,
    plan: kn5_classify.ClassificationPlan,
    dst_root: Path,
    car_dir: Path,
    tex_dir: Path,
    car_folder: str,
    car_vhf_tag: str,
    ext_vhf_path: Path,
    cpit_vhf_path: Path,
    shadow_path: Path,
    preserved_groups: list,
    using_mod_tyres: bool,
    *,
    mat_prefix: str,
    resolved_skin: str | None,
    all_skins: list | None = None,
    loaded_lods: list | None = None,
    compressed_dds: bool,
    max_tex_dim: int,
    bake_detail: bool,
    generate_lods: bool,
    shadow_width: float = 5.0,
    shadow_length: float = 7.0,
    base_display_layout: dict | None = None,
    created_files: list | None = None,
    log=print,
) -> dict:
    """Convert KN5 materials/textures/meshes and write `.vhf`, `_cockpit.vhf`, and `_ambsh.dds`."""
    def track(p: Path):
        if created_files is not None:
            created_files.append(p)

    log(f"convirtiendo materiales y texturas DDS (POT, bake_detail={bake_detail}, max={max_tex_dim}px)...")
    mat_res = kn5_materials.convert_materials(
        kn5, plan, car_folder,
        compressed_dds=compressed_dds, max_tex_dim=max_tex_dim,
        bake_detail=bake_detail, skin_dir=resolved_skin,
        all_skins=all_skins,
        extra_lods=loaded_lods,
        stem_prefix=f"{mat_prefix}_", log=log,
    )
    for rel, data in mat_res["mtx_files"].items():
        parts = rel.split("\\")
        dst = car_dir / parts[-1] if len(parts) == 3 else dst_root.joinpath(*parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        track(dst)
    for rel, data in mat_res["dds_files"].items():
        parts = rel.split("\\")
        if len(parts) >= 4 and parts[1].lower() == "textures":
            dst = tex_dir.joinpath(*parts[3:])
        else:
            dst = dst_root.joinpath(*parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        track(dst)

    mat_paths = mat_res["mat_paths"]
    mat_paths_nonlight = mat_res.get("mat_paths_nonlight") or {}
    mat_paths_redlight = mat_res.get("mat_paths_redlight") or {}
    mirror_mat_ids = mat_res.get("mirror_mat_ids") or set()
    mirror_nodes = set(getattr(plan, "mirror_nodes", None) or set())
    mirror_mtx_path = mat_res.get("mirror_mtx")
    mirror_node_mats = {ni: mirror_mtx_path for ni in mirror_nodes if mirror_mtx_path}
    node_z_nudges = dict(getattr(plan, "display_z_nudges", None) or {})
    mat_uv_scales = mat_res.get("mat_uv_scales") or {}
    mat_ao_maps = mat_res.get("mat_ao_maps") or {}
    meb_reports = {}
    ext_groups = list(preserved_groups)
    cpit_objs = []
    extra_lod_mats = mat_res.get("extra_lod_mats") or {}
    has_ac_lods = bool(loaded_lods)
    if has_ac_lods:
        log(f"usando {len(loaded_lods)} LOD(s) reales de AC ({', '.join(t.upper() for t, _, _ in loaded_lods)}) en lugar de decimar automáticamente")
    lod_body = (("loda", 1.0),) if (has_ac_lods or not generate_lods) else (("loda", 1.0), ("lodb", 0.55))
    lod_1 = (("loda", 1.0),)

    def _dedup_items(*lists):
        seen, out = set(), []
        for lst in lists:
            for a in (lst or []):
                if a.node_idx not in seen:
                    seen.add(a.node_idx)
                    out.append(a)
        return out

    def _body_items(p):
        return _dedup_items(p.by_role.get("BODY", []), p.by_role.get("WIPER", []))

    def _int_items(p):
        return _dedup_items(p.by_role.get("INTERIOR_CPIT", []), p.by_role.get("INTERIOR_LODA", []))

    def emit_ext(
        items, tag, rkind, lods_cfg, with_dmg=True,
        pivot_off=(0.0, 0.0, 0.0), pivot_quat=(0.0, 0.0, 0.0, 1.0),
        uflags=None, corner="", min_sphere_radius=0.0, vhf_name_prefix=None,
        lod_items_getter=None,
    ):
        if not items:
            return
        before = set(meb_reports.keys())
        grps = KB._emit_part_lods(
            kn5, items, mat_paths, f"{mat_prefix}_{tag}", car_folder, car_dir,
            role_kind=rkind, corner=corner, pivot_offset=pivot_off, pivot_quat=pivot_quat,
            lod_ratios=lods_cfg, with_dmg=with_dmg, encrypt_pos=False,
            mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
            mat_paths_nonlight=mat_paths_nonlight, mat_paths_redlight=mat_paths_redlight,
            mirror_mat_ids=mirror_mat_ids,
            mirror_nodes=mirror_nodes,
            node_z_nudges=node_z_nudges,
            node_force_materials=mirror_node_mats,
            min_sphere_radius=min_sphere_radius,
            meb_reports=meb_reports,
        )
        for k in set(meb_reports.keys()) - before:
            track(Path(meb_reports[k]["file"]))
        for gi, g in enumerate(grps):
            if uflags is not None:
                g["userflags"] = uflags
            if vhf_name_prefix:
                suf = "" if len(grps) == 1 else f"{gi + 1}"
                g["name"] = f"{vhf_name_prefix}{suf}_LOD0".upper()
        if has_ac_lods and lod_items_getter is not None:
            KB.append_ac_lod_mebs(
                grps, loaded_lods, extra_lod_mats, lod_items_getter,
                f"{mat_prefix}_{tag}", car_folder, car_dir,
                role_kind=rkind, corner=corner, pivot_offset=pivot_off, pivot_quat=pivot_quat,
                with_dmg=with_dmg, encrypt_pos=False, min_sphere_radius=min_sphere_radius,
                meb_reports=meb_reports, track=track,
            )
        ext_groups.extend(grps)

    body_all = _dedup_items(plan.by_role.get("BODY", []), plan.by_role.get("WIPER", []))
    # Combine INTERIOR_LODA + INTERIOR_CPIT so neither exterior nor cockpit drops door cards / window seals!
    int_all = _dedup_items(plan.by_role.get("INTERIOR_CPIT", []), plan.by_role.get("INTERIOR_LODA", []))
    # Match physical KN5 RPM_LED_* meshes to the base mod's Motec shift-light UV patches so LEDs sit in the right spot!
    display_uv_rect = base_display_layout.get("lcd_uv") if base_display_layout else None
    rpm_led_uvs = {}
    disp_items = list(plan.by_role.get("DISPLAY_CPIT", []))
    if base_display_layout and base_display_layout.get("rpm_leds") and disp_items:
        kn5_rpm_leds = [a for a in int_all if re.match(r"^RPM_LED_\d+$", a.node_name, re.I)]
        if kn5_rpm_leds:
            kn5_rpm_leds.sort(key=lambda a: -a.centroid_ac[0])  # +X left -> -X right
            base_leds = base_display_layout["rpm_leds"]
            n_src = len(kn5_rpm_leds)
            n_dst = len(base_leds)
            for idx, a in enumerate(kn5_rpm_leds):
                di = int(round(idx * (n_dst - 1) / max(1, n_src - 1))) if n_src > 1 else 0
                rpm_led_uvs[a.node_idx] = base_leds[di]
            led_ids = set(rpm_led_uvs.keys())
            int_all = [a for a in int_all if a.node_idx not in led_ids]
            disp_items = disp_items + kn5_rpm_leds

    # Use genuine AMS 2 exterior userflags (112 body/wheels/windows, 48 interior/lights, 32 disc/caliper/steer)!
    # NEVER set cockpit bit-31 (2147483760) on exterior meshes — it causes replay/external camera artifacts!
    emit_ext(body_all, "body", "body", lod_body, with_dmg=True, uflags=112, lod_items_getter=_body_items)
    emit_ext(plan.by_role.get("BONNET", []), "bonnet", "body", lod_1, with_dmg=True, uflags=112, lod_items_getter=lambda p: p.by_role.get("BONNET", []))
    emit_ext(plan.by_role.get("REARWING", []), "rearwing", "body", lod_1, with_dmg=True, uflags=112, lod_items_getter=lambda p: p.by_role.get("REARWING", []))
    emit_ext(plan.by_role.get("WINDOWS_LODA", []), "windows", "windows", lod_1, with_dmg=False, uflags=112, lod_items_getter=lambda p: p.by_role.get("WINDOWS_LODA", []))
    emit_ext(int_all, "interior", "interior", lod_1, with_dmg=False, uflags=48, lod_items_getter=_int_items)

    light_items = plan.by_role.get("LIGHTS", [])
    if light_items:
        emit_ext(light_items, "lights", "lights", lod_1, with_dmg=True, uflags=48, lod_items_getter=lambda p: p.by_role.get("LIGHTS", []))
        f_lamps, r_lamps = KB._build_lamp_flare_specs(kn5, light_items)
        for is_f, lamps, tag, quat in (
            (True, f_lamps, "lightglows_f", (-0.707107, 0.0, 0.0, 0.707107)),
            (False, r_lamps, "lightglows_r", (0.707107, 0.0, 0.0, 0.707107)),
        ):
            if not lamps:
                continue
            fname = f"{mat_prefix}_{tag}_loda.meb"
            gmeb = G.build_lightglows_meb(lamps, fname, f"{mat_prefix}_{tag}_loda".upper(), mat_res["flares_mtx"], is_front=is_f, encrypt_pos=False)
            if gmeb is not None:
                rel = f"vehicles\\{car_folder}\\{fname}"
                dst = car_dir / fname
                meb_reports[rel] = KB._write_meb_file(gmeb, dst)
                track(dst)
                ext_groups.append({
                    "name": f"{car_vhf_tag}_{tag}_LOD0".upper(),
                    "offset": (0.0, 0.0, 0.0), "quat": quat, "userflags": 4096,
                    "lods": [{"name": f"{car_vhf_tag}_{tag}_LODA".upper(), "filename": rel, "sphere": tuple(gmeb.sphere)}],
                })

    for corner, ams_c in CORNER_TO_AMS.items():
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        rim_items = list(plan.by_role.get(f"WHEEL_{corner}", []))
        tyre_items = list(plan.by_role.get(f"TYRE_{corner}", []))
        if not using_mod_tyres:
            rim_items += tyre_items
        blur_items = list(plan.by_role.get(f"WHEEL_BLUR_{corner}", []))
        if not blur_items:
            # AMS 2 hides WHEEL_*_LOD0 above ~11 km/h and switches to WHEEL_*_BLUR_LOD0!
            # Always emit WHEEL_*_BLUR_LOD0 so rims & KN5 tyres NEVER disappear when moving!
            blur_items = rim_items
        elif not using_mod_tyres:
            blur_items = blur_items + tyre_items
        # Single crisp full-detail LODA + >=0.42m culling sphere keeps rims sharp and stops brake disc popping!
        # Use car_vhf_tag prefix for wheel/disc/caliper nodes so AMS 2 animates spin & steering reliably.
        emit_ext(
            rim_items, f"wheel_{ams_c}", "wheel", lod_1, with_dmg=False, pivot_off=hub, uflags=112, corner=corner,
            min_sphere_radius=0.42, vhf_name_prefix=f"{car_vhf_tag}_WHEEL_{ams_c}",
            lod_items_getter=(lambda p, c=corner, umt=using_mod_tyres: list(p.by_role.get(f"WHEEL_{c}", [])) + ([] if umt else list(p.by_role.get(f"TYRE_{c}", [])))),
        )
        emit_ext(
            blur_items, f"wheel_{ams_c}_blur", "wheel", lod_1, with_dmg=False, pivot_off=hub, uflags=112, corner=corner,
            min_sphere_radius=0.42, vhf_name_prefix=f"{car_vhf_tag}_WHEEL_{ams_c}_BLUR",
            lod_items_getter=(lambda p, c=corner, umt=using_mod_tyres: (
                (list(p.by_role.get(f"WHEEL_BLUR_{c}", [])) or list(p.by_role.get(f"WHEEL_{c}", [])))
                + ([] if umt else list(p.by_role.get(f"TYRE_{c}", [])))
            )),
        )
        emit_ext(
            plan.by_role.get(f"DISC_{corner}", []), f"disc_{ams_c}", "disc", lod_1, with_dmg=False, pivot_off=hub,
            uflags=32, corner=corner, min_sphere_radius=0.42, vhf_name_prefix=f"{car_vhf_tag}_DISC_{ams_c}",
            lod_items_getter=lambda p, c=corner: p.by_role.get(f"DISC_{c}", []),
        )
        emit_ext(
            plan.by_role.get(f"CALIPER_{corner}", []), f"caliper_{ams_c}", "caliper", lod_1, with_dmg=False, pivot_off=hub,
            uflags=32, corner=corner, min_sphere_radius=0.42, vhf_name_prefix=f"{car_vhf_tag}_CALIPER_{ams_c}",
            lod_items_getter=lambda p, c=corner: p.by_role.get(f"CALIPER_{c}", []),
        )

    steer_off, steer_quat = ((0.34, 0.72, -0.30), (0.0, 0.0, 0.0, 1.0))
    if plan.steer_pivot_ac is not None:
        steer_off, steer_quat = G.ac_matrix_to_ams2_pose(plan.steer_pivot_ac)
    steer_ext = plan.by_role.get("STEERINGWHEEL_LODA") or plan.by_role.get("STEERINGWHEEL_CPIT", [])
    emit_ext(
        steer_ext, "steeringwheel", "steer", lod_1, with_dmg=False,
        pivot_off=steer_off, pivot_quat=steer_quat, uflags=32, vhf_name_prefix=f"{car_vhf_tag}_STEERINGWHEEL",
        lod_items_getter=lambda p: p.by_role.get("STEERINGWHEEL_LODA") or p.by_role.get("STEERINGWHEEL_CPIT", []),
    )

    def add_cpit(
        items, tag, rkind, offset=(0.0, 0.0, 0.0), quat=(0.0, 0.0, 0.0, 1.0),
        with_dmg=False, force_mat=None, disp_rect=None, disp_rects=None,
        planar_lcd=False, led_uvs=None, extra_node_mats=None, disp_kinds=None,
    ):
        if not items:
            return
        chunks = G.partition_assignments(items, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
        for ci, ch in enumerate(chunks, start=1):
            arrs0 = G._extract_group_arrays(
                kn5, ch, mat_paths, pivot_offset_ams2=offset, pivot_quat_xyzw=quat,
                force_material=force_mat, node_force_materials=extra_node_mats,
                mat_uv_scales=mat_uv_scales, mat_ao_maps=mat_ao_maps,
                mat_paths_nonlight=mat_paths_nonlight, mat_paths_redlight=mat_paths_redlight,
                mirror_mat_ids=mirror_mat_ids, mirror_nodes=mirror_nodes, node_z_nudges=node_z_nudges,
                display_uv_rect=disp_rect, display_uv_rects=disp_rects, planar_lcd_uvs=planar_lcd,
                rpm_led_uvs=led_uvs, display_node_kinds=disp_kinds,
            )
            if arrs0 is None:
                continue
            sub_list = G._split_arrays_by_verts(arrs0, max_verts=G.MAX_VERTS_PER_MEB, max_tris=G.MAX_TRIS_PER_MEB)
            for si, arrs in enumerate(sub_list, start=1):
                suf = "" if (len(chunks) == 1 and len(sub_list) == 1) else f"{ci}" if len(sub_list) == 1 else f"{ci}_{si}"
                fname = f"{mat_prefix}_{tag}{suf}_cpit.meb"
                meb = G.build_meb_from_arrays(arrs, fname, f"{mat_prefix}_{tag}{suf}_cpit".upper(), role_kind=rkind, encrypt_pos=False)
                rel = f"vehicles\\{car_folder}\\{fname}"
                dst = car_dir / fname
                meb_reports[rel] = KB._write_meb_file(meb, dst)
                track(dst)
                dmg_rel = None
                if with_dmg:
                    dfname = f"{mat_prefix}_{tag}{suf}_cpit_dmg.meb"
                    dmeb = BB.as_dmg(meb, dfname)
                    dmeb.name = f"{mat_prefix}_{tag}{suf}_cpit_dmg".upper()
                    dmg_rel = f"vehicles\\{car_folder}\\{dfname}"
                    ddst = car_dir / dfname
                    meb_reports[dmg_rel] = KB._write_meb_file(dmeb, ddst)
                    track(ddst)
                cpit_objs.append({
                    "name": f"{car_vhf_tag}_{tag}{suf}_cpit".upper() if tag == "steeringwheel" else f"{mat_prefix}_{tag}{suf}_cpit".upper(),
                    "filename": rel, "dmg_filename": dmg_rel,
                    "sphere": tuple(meb.sphere), "offset": offset, "quat": quat,
                    "userflags": 2147483680 if rkind == "needle" else 2147483696,
                })

    # Include non-lamp exterior window meshes (e.g. EXT_Sideglass) alongside WINDOWS_CPIT so side window frames never leave gaps!
    win_loda_cabin = [
        a for a in plan.by_role.get("WINDOWS_LODA", [])
        if not any(k in (a.node_name + " " + a.mat_name).lower() for k in ("light", "lamp", "headlight", "taillight"))
    ]
    win_cpit_all = _dedup_items(plan.by_role.get("WINDOWS_CPIT", []), win_loda_cabin)

    add_cpit(int_all, "interior", "interior", extra_node_mats=mirror_node_mats or None)
    sw_items = plan.by_role.get("STEERINGWHEEL_CPIT", [])
    sw_dm = G.resolve_display_mappings(
        kn5, sw_items, base_display_layout, mat_res,
        ac_data=(base_display_layout or {}).get("ac_data"),
    )
    sw_node_mats = {**mirror_node_mats, **sw_dm["node_force_materials"]}
    add_cpit(
        sw_items, "steeringwheel", "steer", offset=steer_off, quat=steer_quat,
        disp_rect=(sw_dm["display_uv_rect"] if (sw_node_mats or sw_dm.get("display_uv_rects")) else None),
        disp_rects=sw_dm.get("display_uv_rects"),
        planar_lcd=bool(sw_dm.get("custom_hud")),
        led_uvs=sw_dm["led_uv_map"],
        extra_node_mats=sw_node_mats,
        disp_kinds=sw_dm["display_node_kinds"],
    )
    dm_res = G.resolve_display_mappings(
        kn5, disp_items, base_display_layout, mat_res,
        ac_data=(base_display_layout or {}).get("ac_data"),
    )
    eff_led_uvs = dict(dm_res["led_uv_map"])
    for k, v in (rpm_led_uvs or {}).items():
        eff_led_uvs.setdefault(k, v)
    lcd_only = dm_res["lcd_items"]
    led_only = dm_res["led_items"]
    disp_rect_eff = dm_res["display_uv_rect"] if (display_uv_rect or dm_res.get("display_uv_rects")) else G.DEFAULT_MFD_LAYOUT["lcd_uv"]
    disp_rects_eff = dm_res.get("display_uv_rects")
    planar_lcd_eff = bool(dm_res.get("custom_hud"))
    if lcd_only:
        add_cpit(
            lcd_only, "display", "display",
            force_mat=mat_res["lcd_mtx"],
            disp_rect=disp_rect_eff,
            disp_rects=disp_rects_eff,
            planar_lcd=planar_lcd_eff,
            led_uvs=eff_led_uvs,
        )
    if led_only:
        add_cpit(
            led_only, "display_lights", "display",
            force_mat=mat_res.get("lcd_light_mtx") or mat_res["lcd_mtx"],
            disp_rect=disp_rect_eff,
            disp_rects=disp_rects_eff,
            planar_lcd=planar_lcd_eff,
            led_uvs=eff_led_uvs,
        )
    if not lcd_only and not led_only and disp_items:
        add_cpit(
            disp_items, "display", "display",
            force_mat=mat_res["lcd_mtx"],
            disp_rect=disp_rect_eff,
            disp_rects=disp_rects_eff,
            planar_lcd=planar_lcd_eff,
            led_uvs=eff_led_uvs,
        )
    add_cpit(win_cpit_all, "windows", "windows")
    add_cpit(body_all, "body", "body", with_dmg=True)
    add_cpit(plan.by_role.get("BONNET", []), "bonnet", "body", with_dmg=True)
    add_cpit(plan.by_role.get("REARWING", []), "rearwing", "body", with_dmg=True)

    # Emit cockpit wheels/discs/calipers so open-wheel cars (F1, etc.) show spinning & steering wheels from cockpit view!
    for corner, ams_c in CORNER_TO_AMS.items():
        hub = plan.wheel_centres_ams2.get(corner, (0.0, 0.33, 0.0))
        rim_cpit = list(plan.by_role.get(f"WHEEL_{corner}", []))
        if not using_mod_tyres:
            rim_cpit += list(plan.by_role.get(f"TYRE_{corner}", []))
        if rim_cpit:
            add_cpit(rim_cpit, f"wheel_{ams_c}", "wheel", offset=hub)
            # Ensure cockpit wheel node name uses car_vhf_tag for spin/steer binding
            if cpit_objs and cpit_objs[-1]["name"].endswith(f"WHEEL_{ams_c}_CPIT".upper()):
                cpit_objs[-1]["name"] = f"{car_vhf_tag}_WHEEL_{ams_c}_CPIT".upper()
        disc_cpit = list(plan.by_role.get(f"DISC_{corner}", []))
        if disc_cpit:
            add_cpit(disc_cpit, f"disc_{ams_c}", "disc", offset=hub)
            if cpit_objs and cpit_objs[-1]["name"].endswith(f"DISC_{ams_c}_CPIT".upper()):
                cpit_objs[-1]["name"] = f"{car_vhf_tag}_DISC_{ams_c}_CPIT".upper()
        cal_cpit = list(plan.by_role.get(f"CALIPER_{corner}", []))
        if cal_cpit:
            add_cpit(cal_cpit, f"caliper_{ams_c}", "caliper", offset=hub)
            if cpit_objs and cpit_objs[-1]["name"].endswith(f"CALIPER_{ams_c}_CPIT".upper()):
                cpit_objs[-1]["name"] = f"{car_vhf_tag}_CALIPER_{ams_c}_CPIT".upper()

    for role, items in sorted(plan.by_role.items()):
        if not role.startswith("NEEDLE_"):
            continue
        pm = plan.needle_pivots_ac.get(role)
        noff, nquat = G.resolve_needle_pivot_ams2(kn5, items, pm, sibling_pivots=plan.needle_pivots_ac)
        add_cpit(items, role[:-5].lower(), "needle", offset=noff, quat=nquat)

    # Write exterior & cockpit .vhf (delete stale .vhf.bml binary copies!)
    ext_vhf_path.write_text(kn5_vhf.build_exterior_vhf(car_vhf_tag, ext_groups), encoding="utf-8")
    bml_ext = Path(str(ext_vhf_path) + ".bml")
    if bml_ext.exists():
        bml_ext.unlink()

    cpit_vhf_path.write_text(kn5_vhf.build_cockpit_vhf(car_vhf_tag, cpit_objs), encoding="utf-8")
    bml_cpit = Path(str(cpit_vhf_path) + ".bml")
    if bml_cpit.exists():
        bml_cpit.unlink()

    # Ambient shadow DDS (AMS 2 native 8-bit L8 Luminance format: 0=no shadow outside, ~245=under car)
    shadow_path.write_bytes(G.build_ambient_shadow_dds(kn5, width_m=shadow_width, length_m=shadow_length))

    return {
        "mat_res": mat_res,
        "meb_reports": meb_reports,
        "ext_groups": ext_groups,
        "cpit_objs": cpit_objs,
    }


# ------------------------------------------------------------------ Backup & Restore (for mode="replace")
class _ModBackup:
    """Preserves original mod files on first swap and records newly created `kn5_*` files for 1-click restore."""

    def __init__(self, root: Path, car_dir: Path):
        self.root = root.resolve()
        self.car_dir = car_dir.resolve()
        self.bdir = self.car_dir / "_kn5_backup"
        self.files_dir = self.bdir / "files"
        self.manifest_path = self.bdir / "backup_manifest.json"
        if self.manifest_path.is_file():
            self.data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        else:
            self.data = {"root_dir": str(self.root), "backed_up": [], "added_files": []}

    def backup_file(self, path: Path):
        p = Path(path).resolve()
        if not p.is_file():
            return
        rel = _rel_posix(p, self.root)
        # Never overwrite an already-saved true original backup!
        if rel in self.data["backed_up"]:
            return
        dst = self.files_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        self.data["backed_up"].append(rel)

    def record_added(self, paths: list):
        existing = set(self.data["added_files"])
        backed = set(self.data["backed_up"])
        for p in paths:
            pr = Path(p).resolve()
            if pr.is_file():
                rel = _rel_posix(pr, self.root)
                if rel not in backed and rel not in existing:
                    self.data["added_files"].append(rel)
                    existing.add(rel)

    def save(self):
        self.bdir.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(self.data, indent=1), encoding="utf-8")


def restore_mod_3d(root_dir, car_dir_rel: str, log=print) -> dict:
    """Restore an installed mod's original 3D & wheel geometry from `_kn5_backup/`."""
    root = Path(root_dir).resolve()
    car_dir = (root / car_dir_rel).resolve()
    bdir = car_dir / "_kn5_backup"
    mpath = bdir / "backup_manifest.json"
    if not mpath.is_file():
        raise ModSwapError("Este mod no tiene un backup previo para restaurar.")

    data = json.loads(mpath.read_text(encoding="utf-8"))
    files_dir = bdir / "files"

    removed = 0
    for rel in data.get("added_files", []):
        p = root / rel
        if p.is_file():
            p.unlink()
            removed += 1

    restored = 0
    for rel in data.get("backed_up", []):
        src = files_dir / rel
        dst = root / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored += 1

    # Remove swap report if present
    rep = car_dir / "kn5_swap_report.json"
    if rep.is_file():
        rep.unlink()

    shutil.rmtree(bdir, ignore_errors=True)
    log(f"3D original restaurado: {restored} archivos restaurados, {removed} archivos kn5_* eliminados.")
    return {"restored": restored, "removed": removed, "car_dir": str(car_dir)}


def _extract_tyre_replaces(rcf_src: str) -> list[tuple[str, str]]:
    """Extract `<REPLACE>` tyre texture entries from an existing `.rcf` XML string."""
    tyre_replaces: list[tuple[str, str]] = []
    if not rcf_src:
        return tyre_replaces
    cm = re.search(r'<CONDITION\s+LIVERY="[^"]+">(.*?)</CONDITION>', rcf_src, re.I | re.S)
    if cm:
        for rm in re.finditer(r'<REPLACE\s+TEXTURE="([^"]+)"\s+NEWTEXTURE="([^"]+)"', cm.group(1), re.I):
            if re.search(r"(tire|tyre)", rm.group(1), re.I):
                tyre_replaces.append((rm.group(1), rm.group(2)))
    return tyre_replaces


def _build_livery_preview_dds(preview_path: str | Path, width: int = 1024, height: int = 512) -> bytes | None:
    """Convert an AC skin `preview.jpg`/`livery.png` to an AMS 2 menu thumbnail `.dds` (DXT5)."""
    try:
        from PIL import Image
        from .. import textures as ams_tex
        with Image.open(preview_path) as im:
            im = im.convert("RGBA")
            # Aspect-fit inside (width x height) leaving transparent padding on sides if narrower
            scale = min(width / max(1, im.width), height / max(1, im.height))
            nw = max(4, int(round(im.width * scale)))
            nh = max(4, int(round(im.height * scale)))
            resized = im.resize((nw, nh), Image.LANCZOS)
            canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            canvas.paste(resized, ((width - nw) // 2, (height - nh) // 2))
            return ams_tex.dds_dxt5(np.asarray(canvas, dtype=np.uint8))
    except Exception:
        return None


def _emit_livery_previews(
    dst_vi: Path,
    key_prefix: str,
    liveries: list,
    fallback_img: Path | None = None,
    created_files: list | None = None,
    backup_cb=None,
):
    """Write `<key_prefix>_livery_<id>.dds` GUI menu thumbnails for all imported liveries."""
    if not liveries:
        return
    dst_vi.mkdir(parents=True, exist_ok=True)
    for liv in liveries:
        lid = int(liv["id"])
        out_p = dst_vi / f"{key_prefix}_livery_{lid}.dds"
        if backup_cb is not None and out_p.exists():
            backup_cb(out_p)
        dds_b = _build_livery_preview_dds(liv["preview"]) if liv.get("preview") else None
        if dds_b:
            out_p.write_bytes(dds_b)
            if created_files is not None:
                created_files.append(out_p)
        elif fallback_img and fallback_img.is_file():
            shutil.copy2(fallback_img, out_p)
            if created_files is not None:
                created_files.append(out_p)


# ------------------------------------------------------------------ Independent Clone Helpers (for mode="clone")
def _next_free_xlastid(game_root: Path) -> int:
    mx = 560
    umods = game_root / "UserData" / "Mods"
    if umods.is_dir():
        for vlist in umods.glob("*/vehiclelist.lst"):
            for ln in vlist.read_text(errors="replace").splitlines():
                rel = _clean_vehiclelist_crd(ln)
                if not rel:
                    continue
                cp = _find_ci(game_root, rel)
                if cp and cp.is_file():
                    m = re.search(r'<prop\s+name="XLASTID"\s+data="(\d+)"', cp.read_text(errors="replace"))
                    if m:
                        mx = max(mx, int(m.group(1)))
    return mx + 1


def _reposition_driver_bab(bab_bytes: bytes, delta_xyz: tuple[float, float, float]) -> bytes:
    """Shift the driver skeleton root (`translation_main`) in a `.bab` file by `(dx, dy, dz)` in AMS 2 space."""
    dx, dy, dz = (float(delta_xyz[0]), float(delta_xyz[1]), float(delta_xyz[2]))
    if not bab_bytes or (abs(dx) + abs(dy) + abs(dz) < 1e-4):
        return bab_bytes
    buf = bytearray(bab_bytes)
    tok = b"translation_main"
    i = 0
    while True:
        i = buf.find(tok, i)
        if i < 0:
            break
        if i >= 4 and struct.unpack_from("<I", buf, i - 4)[0] == 16 and i + 44 <= len(buf):
            px, py, pz = struct.unpack_from("<3f", buf, i + 32)
            if all(abs(v) < 5.0 for v in (px, py, pz)):
                struct.pack_into("<3f", buf, i + 32, px + dx, py + dy, pz + dz)
        i += 16
    return bytes(buf)


def _build_clone_crd(donor_crd_text: str, new_name: str, new_display: str, new_key: str,
                     cockpit_bin_name: str, xlastid: int, new_class: str = "",
                     driver_char: str = "") -> str:
    props = {
        "Name": new_name,
        "Vehicle Name": new_display,
        "ShortVehicleName": new_display,
        "XLASTID": str(xlastid),
        "Vehicle Render Model": f"{new_name}.vhf",
        "Vehicle Physics Model": new_key,
        "Vehicle Properties": new_name,
        "Shadow Texture": f"{new_name}_ambsh.dds",
    }
    if driver_char:
        props["Driver Character"] = driver_char
    if cockpit_bin_name:
        props["Cockpit properties"] = cockpit_bin_name
    if new_class:
        props["Vehicle Class"] = new_class

    head, data = donor_crd_text.split('<data class="VehicleDetails"', 1)
    out = []
    for line in data.splitlines():
        m = re.search(r'<prop name="([^"]+)" data="[^"]*"', line)
        if m and m.group(1) in props:
            val = str(props[m.group(1)]).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
            line = line[:m.start()] + f'<prop name="{m.group(1)}" data="{val}"' + line[m.end():]
        out.append(line)
    return head + '<data class="VehicleDetails"' + "\r\n".join(out) + "\r\n"


def _resolve_mod_driveline_record(game_root: Path, car_info: dict, vdfm_bytes: bytes | None, log=print) -> str:
    """Extract the source mod's driveline record from its `UserData/Mods/<Mod>/driveline.rg`, else vanilla `PHYSICSPERSISTENT.bff`."""
    car_dict = {"name": car_info["name"], "physics": car_info["physics_model"]}
    umod = car_info.get("user_mod_name")
    if umod:
        rg_p = _find_ci(game_root / "UserData" / "Mods" / umod, "driveline.rg")
        if rg_p and rg_p.is_file():
            rg_txt = rg_p.read_text(encoding="latin-1", errors="replace")
            try:
                return donor_mod._find_driveline_record(rg_txt, car_dict, vdfm_bytes, log=log)
            except KeyError:
                # Fallback: grab first l_driveline record in the mod's own driveline.rg
                m = re.search(r"^RECORD\s+\S+\s+l_driveline\b.*?(?=\n\S|\Z)", rg_txt.replace("\r\n", "\n"), re.M | re.S)
                if m:
                    return m.group(0).rstrip() + "\n"
    # Fallback to vanilla PHYSICSPERSISTENT.bff
    pp_p = game_root / "Pakfiles" / "PHYSICSPERSISTENT.bff"
    if pp_p.is_file():
        with paks.PakReader(pp_p) as pp:
            rg_txt = pp.read(donor_mod.DRIVELINE).decode("latin-1")
            try:
                return donor_mod._find_driveline_record(rg_txt, car_dict, vdfm_bytes, log=log)
            except KeyError:
                pass
    # Last-resort safe RWD GT driveline record
    return (
        "RECORD RWD_KN5_CLONE l_driveline\n"
        f'\tname "{car_info["name"].upper()}"\n'
        "\tcontents RWD_MODERN_SEQUENTIAL_2_FLEX_v3\n"
        "\tdl:minhz\t3000\n"
    )


def uninstall_clone(mod_name: str, gamedir=None, log=print) -> dict:
    """Cleanly uninstall a cloned vehicle previously created by `swap_mod_3d(..., target_mode='clone')`."""
    g = Path(gamedir).resolve() if gamedir else game.find_game()
    if not g:
        raise ModSwapError("No se encontró la carpeta de Automobilista 2.")
    mdir = (g / "UserData" / "Mods" / mod_name).resolve()
    meta_p = mdir / "_kn5_clone.json"
    if not meta_p.is_file():
        raise ModSwapError(f"'{mod_name}' no fue creado como clon por esta herramienta; no se eliminará.")

    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    removed_files = 0
    for rel in meta.get("created_files", []):
        p = g / rel
        if p.is_file():
            p.unlink()
            removed_files += 1
    removed_dirs = 0
    for rel in meta.get("created_dirs", []):
        d = g / rel
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            removed_dirs += 1
    if mdir.is_dir():
        shutil.rmtree(mdir, ignore_errors=True)
        removed_dirs += 1
    log(f"Clon '{mod_name}' desinstalado: {removed_files} archivos y {removed_dirs} carpetas eliminados.")
    return {"mod_name": mod_name, "removed_files": removed_files, "removed_dirs": removed_dirs}


def export_clone_zip(mod_name: str, out_zip_path=None, gamedir=None, log=print) -> dict:
    """Package a cloned vehicle (`UserData/Mods/<mod_name>`) into a self-contained AMS2CM `.zip` archive."""
    import zipfile

    g = Path(gamedir).resolve() if gamedir else game.find_game()
    if not g:
        raise ModSwapError("No se encontró la carpeta de Automobilista 2.")
    mdir = (g / "UserData" / "Mods" / mod_name).resolve()
    meta_p = mdir / "_kn5_clone.json"
    if not meta_p.is_file():
        raise ModSwapError(f"'{mod_name}' no fue creado como clon por esta herramienta o falta _kn5_clone.json.")

    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    if out_zip_path:
        out_p = Path(out_zip_path).resolve()
    else:
        out_p = g / "UserData" / "Mods" / f"{mod_name}_AMS2CM.zip"
    if out_p.suffix.lower() != ".zip":
        out_p = out_p.with_suffix(".zip")
    out_p.parent.mkdir(parents=True, exist_ok=True)

    # Collect every file belonging to the clone (deduplicated by lowercase archive path)
    to_pack: dict[str, Path] = {}

    def add_file(fp: Path):
        if fp.is_file():
            rel = fp.resolve().relative_to(g.resolve()).as_posix()
            to_pack[rel.lower()] = fp

    # 1. Created dirs (Vehicles/<key>, Vehicles/Textures/<key>, GUI/VehicleImages/..., Animation/Driver/...)
    for rel_dir in meta.get("created_dirs", []):
        d = g / rel_dir
        if d.is_dir():
            for fp in sorted(d.rglob("*")):
                if fp.is_file():
                    add_file(fp)

    # 2. Created individual files (physics .cdfbin/.sdfbin/.vdfm/.mrdf, Pakfiles/Vehicles/*.bff, .bab, etc.)
    for rel_file in meta.get("created_files", []):
        add_file(g / rel_file)

    # 3. UserData/Mods/<mod_name>/ registration files
    if mdir.is_dir():
        for fp in sorted(mdir.rglob("*")):
            if fp.is_file():
                add_file(fp)

    # 4. Self-containment pass: include any loose custom textures referenced by cloned .rcf/.mtx (e.g. mod tyres)
    scan_exts = (".rcf", ".mtx")
    for rel_dir in meta.get("created_dirs", []):
        d = g / rel_dir
        if not d.is_dir() or not rel_dir.lower().startswith("vehicles/"):
            continue
        for fp in d.iterdir():
            if fp.is_file() and fp.suffix.lower() in scan_exts:
                txt = fp.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r'(?:TEXTURE|NEWTEXTURE)="([^"]+\.dds)"|v="([^"]+\.dds)"', txt, re.I):
                    t_rel = (m.group(1) or m.group(2) or "").replace("\\", "/").lstrip("/")
                    if not t_rel:
                        continue
                    fname = t_rel.rsplit("/", 1)[-1].lower()
                    if fname.startswith("common_"):
                        continue
                    cand = _find_ci(g, t_rel)
                    if cand and cand.is_file():
                        add_file(cand)

    if not to_pack:
        raise ModSwapError(f"No se encontraron archivos para empaquetar del clon '{mod_name}'.")

    tmp = out_p.with_suffix(".zip.part")
    count = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for _, fp in sorted(to_pack.items()):
            arc = fp.resolve().relative_to(g.resolve()).as_posix()
            z.write(fp, arcname=arc)
            count += 1
    if out_p.exists():
        out_p.unlink()
    tmp.replace(out_p)
    size_mb = round(out_p.stat().st_size / 1e6, 2)
    log(f"ZIP AMS2CM exportado: {out_p} ({count} archivos, {size_mb} MB)")
    return {"zip_path": str(out_p), "mod_name": mod_name, "file_count": count, "size_mb": size_mb}


# ------------------------------------------------------------------ Live Shader Editor (without rebuilding 3D)
_EDITABLE_SCALAR_PARAMS = (
    "fresnelFactor",
    "globalSpecularFactor",
    "globalEMapFactor",
    "maxSpecPower",
    "minSpecPower",
    "globalSelfIlluminationFactor",
    "emissionStrength",
    "dirtiness",
    "specularConstantAlpha",
    "rainTileScale",
)

_TEX_SLOT_TO_KEY = {
    "diffuseTexture": "diff",
    "specularTexture": "spec",
    "normalTexture": "norm",
    "emissiveTexture": "glow",
    "blurredDiffuseTexture": "blur_diff",
    "blurredSpecularTexture": "blur_spec",
    "dirtTexture": "dirt",
    "extraDirtTexture": "extra_dirt",
    "reflectionTexture": "reflection",
    "orangePeelNormalTexture": "orange_peel",
    "rainControlTexture": "rain",
    "vinylsTexture": "vinyls",
}


def _infer_shader_preset(shader_path: str, technique: str, defines: list[str], params: dict | None = None) -> str:
    sh = (shader_path or "").lower()
    tech = (technique or "").lower()
    defs = {d.upper() for d in (defines or [])}
    p = params or {}
    if "bodywork2.fx" in sh:
        return "bodywork2"
    if "bodywork_carbon_cpit.fx" in sh:
        return "bodywork_carbon_cpit"
    if "bodywork_carbon.fx" in sh:
        return "bodywork_plastic" if ("MATTE" in defs and "ORANGE_PEEL" not in defs) else "bodywork_carbon"
    if "lightglow_billboard.fx" in sh:
        return "lightglow_billboard"
    if "dashboard_glass.fx" in sh:
        return "dashboard_glass"
    if "glass.fx" in sh:
        return "glass_windscreen" if tech == "glass_windscreen" else "glass"
    if "hud_solid.fx" in sh:
        return "mirror" if tech == "hud" else "hud_solid"
    if "wheels_translucent.fx" in sh:
        return "wheels_translucent"
    if "wheels.fx" in sh:
        return "wheels_disc" if "USE_LIGHT_CONTROL" in defs else "wheels"
    if "vehicles_basic_alphatest.fx" in sh:
        return "vehicles_basic_alphatest"
    if "vehicles_basic_translucent.fx" in sh:
        return "vehicles_basic_translucent"
    if "vehicles_basic.fx" in sh:
        if "USE_LIGHT_CONTROL" in defs:
            return "vehicles_basic_lights"
        if "ALCANTARA" in defs:
            return "vehicles_basic_alcantara"
        if "SPECULAR_CONSTANT" in defs:
            sca = float(p.get("specularConstantAlpha", 0.19) or 0.0)
            return "vehicles_basic_chrome" if sca >= 0.8 else "vehicles_basic_plastic"
        return "vehicles_basic"
    return "vehicles_basic"


def _parse_mtx_file(mtx_path: Path) -> dict:
    root = ET.fromstring(mtx_path.read_text(encoding="utf-8", errors="replace"))
    defines = [d.attrib.get("name", "") for d in root.findall("define") if d.attrib.get("name")]
    shader_path = root.attrib.get("shader", "")
    technique = root.attrib.get("technique", "")
    textures = {}
    params = {}
    for sp in root.findall("shaderparam"):
        pname = sp.attrib.get("name", "")
        ptype = sp.attrib.get("type", "")
        val_el = sp.find("value")
        raw_v = val_el.attrib.get("v", "") if val_el is not None else ""
        if ptype == "EPT_TEXTURE":
            textures[pname] = raw_v
        elif ptype == "EPT_F32" and pname in _EDITABLE_SCALAR_PARAMS:
            try:
                params[pname] = float(raw_v)
            except ValueError:
                pass
        elif ptype == "EPT_BOOL" and pname in ("raceCarPaint",):
            params[pname] = raw_v.lower() == "true"
    shader_key = _infer_shader_preset(shader_path, technique, defines, params)
    return {
        "filename": mtx_path.name,
        "name": root.attrib.get("name", mtx_path.stem.upper()),
        "shader_key": shader_key,
        "shader": shader_path,
        "technique": technique,
        "cull": root.attrib.get("cull", "EBFCT_ANTICLOCKWISE"),
        "textures": textures,
        "params": params,
        "defines": defines,
    }


def _resolve_shader_car_dir(root_dir, car_dir_rel: str = "") -> tuple[Path, Path, list[dict]]:
    """Resolve `(effective_root, car_dir, available_car_dirs)` from any picked mod/vehicle/UserData folder."""
    root = Path(root_dir).resolve()
    if not root.exists():
        raise ModSwapError(f"Carpeta no encontrada: {root}")

    if car_dir_rel:
        car_dir = (root / car_dir_rel).resolve()
        if not car_dir.is_dir():
            raise ModSwapError(f"Carpeta del vehículo no encontrada: {car_dir}")
        return root, car_dir, [{"label": car_dir.name, "car_dir_rel": _rel_posix(car_dir, root)}]

    # Case 1: Picked folder directly contains .mtx files (e.g. Vehicles/<car> or standalone folder)
    direct_mtx = [p for p in root.glob("*.mtx") if p.is_file()]
    if direct_mtx:
        parent_game = _find_parent_ams2_root(root)
        eff_root = parent_game if parent_game is not None else root.parent
        rel = _rel_posix(root, eff_root)
        return eff_root, root, [{"label": root.name, "car_dir_rel": rel}]

    # Case 2: Picked folder is a UserData/Mods/<mod_name> folder -> read vehiclelist.lst
    parent_game = _find_parent_ams2_root(root)
    vlist = _find_ci(root, "vehiclelist.lst")
    if parent_game is not None and vlist and vlist.is_file():
        dirs = []
        seen = set()
        for raw_ln in vlist.read_text(encoding="utf-8", errors="replace").splitlines():
            rel = _clean_vehiclelist_crd(raw_ln)
            if not rel:
                continue
            crd_p = _find_ci(parent_game, rel)
            if crd_p and crd_p.is_file():
                cd = crd_p.parent.resolve()
                k = str(cd).lower()
                if k not in seen and any(cd.glob("*.mtx")):
                    seen.add(k)
                    dirs.append({"label": f"{cd.name} ({_rel_posix(cd, parent_game)})", "car_dir_rel": _rel_posix(cd, parent_game)})
        if dirs:
            return parent_game, (parent_game / dirs[0]["car_dir_rel"]).resolve(), dirs

    # Case 3: Picked the AMS 2 root folder itself -> list installed MOD cars with .mtx
    if _is_ams2_game_root(root):
        inst = list_installed_mods(root)
        dirs = [
            {"label": f"{c['display']} ({c['car_dir_rel']})", "car_dir_rel": c["car_dir_rel"]}
            for c in inst.get("cars", [])
            if c.get("car_dir_rel") and (root / c["car_dir_rel"]).is_dir() and any((root / c["car_dir_rel"]).glob("*.mtx"))
        ]
        if dirs:
            return root, (root / dirs[0]["car_dir_rel"]).resolve(), dirs
        raise ModSwapError("No se encontraron vehículos MOD con archivos .mtx sueltos en Automobilista 2.")

    # Case 4: External mod pack / subfolder containing Vehicles/<car>/*.mtx or nested *.mtx
    found_dirs = []
    seen = set()
    for mp in sorted(root.rglob("*.mtx"), key=lambda x: x.as_posix().lower()):
        if "_kn5_backup" in {part.lower() for part in mp.parts}:
            continue
        cd = mp.parent.resolve()
        k = str(cd).lower()
        if k not in seen:
            seen.add(k)
            rel = _rel_posix(cd, root)
            found_dirs.append({"label": f"{cd.name} ({rel})", "car_dir_rel": rel})
    if found_dirs:
        return root, (root / found_dirs[0]["car_dir_rel"]).resolve(), found_dirs

    raise ModSwapError(f"No se encontraron archivos .mtx dentro de '{root.name}'. Elegí la carpeta del mod o del vehículo.")


def list_car_shaders(root_dir, car_dir_rel: str = "") -> dict:
    """List all `.mtx` materials of an already cloned/modified AMS 2 vehicle for instant shader editing."""
    root, car_dir, car_dirs = _resolve_shader_car_dir(root_dir, car_dir_rel)
    mtx_files = sorted(car_dir.glob("*.mtx"), key=lambda p: (0 if p.name.lower().startswith("kn5_") else 1, p.name.lower()))
    mats = []
    for mp in mtx_files:
        try:
            mats.append(_parse_mtx_file(mp))
        except Exception:
            continue
    return {
        "root_dir": str(root),
        "car_dir": str(car_dir),
        "car_dir_rel": _rel_posix(car_dir, root),
        "car_dirs": car_dirs,
        "materials": mats,
    }


def update_car_shaders(root_dir, car_dir_rel: str, updates: list[dict], *, log=print) -> dict:
    """Apply shader preset, cull mode, and scalar parameter changes directly to existing `.mtx` files."""
    root = Path(root_dir).resolve()
    car_dir = (root / car_dir_rel).resolve()
    if not car_dir.is_dir():
        raise ModSwapError(f"Carpeta del vehículo no encontrada: {car_dir}")

    # Preserve originals in _kn5_backup if this is a replace-in-place mod
    backup = _ModBackup(root, car_dir) if (car_dir / "_kn5_backup" / "backup_manifest.json").is_file() else None
    updated = []
    for upd in (updates or []):
        fname = Path(str(upd.get("filename", ""))).name
        if not fname.lower().endswith(".mtx"):
            continue
        mp = car_dir / fname
        if not mp.is_file():
            continue
        cur = _parse_mtx_file(mp)
        new_sh = (upd.get("shader_key") or cur["shader_key"]).strip()
        new_cull = (upd.get("cull") or cur["cull"] or "EBFCT_ANTICLOCKWISE").strip()
        merged_params = dict(cur["params"])
        for k, v in (upd.get("params") or {}).items():
            if v is not None:
                merged_params[k] = v

        if backup:
            backup.backup_file(mp)

        cur_defs = {d.upper() for d in cur.get("defines", [])}
        stale_defines = (
            (new_sh == "bodywork_carbon" and "ORANGE_PEEL" in cur_defs and "USE_CRUMPLE_MAP" not in cur_defs)
            or (new_sh == "glass_windscreen" and "ALLOW_VINYLS" not in cur_defs)
            or (new_sh == "glass" and ("EXTRA_DIRT" in cur_defs or "GECKO_CRACKS" in cur_defs))
        )
        if new_sh != cur["shader_key"] or stale_defines:
            # Rebuild full .mtx XML cleanly from the preset while keeping existing DDS paths
            tex_paths = {}
            for slot, path_val in cur["textures"].items():
                tk = _TEX_SLOT_TO_KEY.get(slot)
                if tk and path_val:
                    tex_paths[tk] = path_val
            xml = mats_mod.build_mtx_xml(cur["name"], new_sh, tex_paths, params=merged_params, cull=new_cull)
            mp.write_text(xml, encoding="utf-8")
        else:
            # Update cull and modified <shaderparam> values in-place
            xml_root = ET.fromstring(mp.read_text(encoding="utf-8", errors="replace"))
            xml_root.set("cull", new_cull)
            for sp in xml_root.findall("shaderparam"):
                pname = sp.attrib.get("name", "")
                if pname in merged_params:
                    val_el = sp.find("value")
                    if val_el is not None:
                        val = merged_params[pname]
                        if sp.attrib.get("type") == "EPT_BOOL":
                            val_el.set("v", "true" if val else "false")
                        elif isinstance(val, (int, float)):
                            val_el.set("v", f"{float(val):.6g}")
            xml_str = '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(xml_root, encoding="unicode") + "\n"
            mp.write_text(xml_str, encoding="utf-8")
        updated.append(fname)

    if backup and updated:
        backup.save()
    log(f"shaders actualizados sin rearmar: {len(updated)} archivo(s) .mtx en {car_dir.name}")
    return {"ok": True, "updated": updated, "count": len(updated)}


# ------------------------------------------------------------------ Vanilla AMS 2 Base Car Support (Clone-only)
def _inspect_vanilla_car(root: Path, car_name: str) -> dict:
    """Build a virtual `car_info` descriptor for a vanilla AMS 2 car from its encrypted `.bff` paks."""
    car = next((c for c in game.list_cars(root) if c["name"].lower() == car_name.lower()), None)
    if car is None:
        raise ModSwapError(f"Vehículo vanilla '{car_name}' no encontrado en Automobilista 2.")
    with paks.PakReader(root / "Pakfiles" / "BOOTFLOW.bff") as boot:
        crd_txt = boot.read(car["crd"]).decode("utf-8", "replace")
    props = game.crd_props(crd_txt)
    name = props.get("Name") or car["name"]
    display = props.get("Vehicle Name") or car["display"]
    render_model = props.get("Vehicle Render Model") or f"{name}.vhf"
    phys_model = props.get("Vehicle Physics Model") or car["physics"] or name
    cockpit_bin_name = props.get("Cockpit properties") or ""
    driver_char = props.get("Driver Character") or name
    folder = car["crd"].rsplit("\\", 1)[0].lower()
    folder_name = folder.rsplit("\\", 1)[-1]
    try:
        sw = float(props.get("Shadow Width") or 5.0)
    except ValueError:
        sw = 5.0
    try:
        sl = float(props.get("Shadow Length") or 7.0)
    except ValueError:
        sl = 7.0
    return {
        "source_kind": "vanilla",
        "root_dir": str(root),
        "user_mod_name": "",
        "crd_rel": f"vanilla:{name}",
        "vanilla_car": car,
        "vanilla_crd_txt": crd_txt,
        "vanilla_folder": folder,
        "name": name,
        "display": display,
        "manufacturer": props.get("VehicleManufacturer", car.get("manufacturer", "")),
        "cls": props.get("Vehicle Class", car.get("cls", "")),
        "car_folder": folder_name,
        "car_dir_rel": folder.replace("\\", "/"),
        "render_model": render_model,
        "cockpit_bin_name": cockpit_bin_name,
        "cockpit_vhf_name": f"{name}_cockpit.vhf",
        "shadow_tex": props.get("Shadow Texture") or f"{name}_ambsh.dds",
        "shadow_width": sw,
        "shadow_length": sl,
        "driver_char": driver_char,
        "physics_model": phys_model,
        "can_align_wheels": True,
        "has_mod_tyres": True,
        "is_vanilla": True,
    }


def _extract_vanilla_display_layout(root: Path, car_info: dict) -> dict | None:
    """Extract LCD UV and RPM LED layout from a vanilla car's `<Car>_Cockpit.bff`."""
    car = car_info.get("vanilla_car") or {}
    cpit_pak = car.get("cockpit")
    if not cpit_pak:
        return None
    pak_path = root / "Pakfiles" / "Vehicles" / cpit_pak
    if not pak_path.is_file():
        return None
    folder = (car_info.get("vanilla_folder") or "").lower()
    try:
        with paks.PakReader(pak_path) as pak:
            hits = [n for n in pak.paths if n.lower().endswith("_display_cpit.meb")]
            target = next((n for n in hits if folder and n.lower().startswith(folder + "\\")), hits[0] if hits else None)
            if not target:
                return None
            dm = R.Meb.parse(pak.read(target))
            return _extract_display_layout_from_meb(dm)
    except Exception:
        return None


def _unpack_vanilla_clone_assets(root: Path, car_info: dict, new_car_dir: Path, new_key: str, *, log=print) -> dict:
    """Extract physics, anims, cockpit.bin, rcf, vhf, and driveline from vanilla `.bff` paks into `new_car_dir`."""
    car = car_info["vanilla_car"]
    folder = car_info["vanilla_folder"].lower()
    phys = (car_info.get("physics_model") or car.get("physics") or car["name"]).lower()
    pak_path = root / "Pakfiles" / "Vehicles" / car["pak"]
    if not pak_path.is_file():
        raise ModSwapError(f"No se encontró el paquete vanilla: {pak_path}")

    created_files: list[Path] = []
    created_dirs: list[Path] = []
    anims_dir = new_car_dir / "anims"
    anims_dir.mkdir(parents=True, exist_ok=True)
    created_dirs.append(anims_dir)

    orig_vhf_text = ""
    orig_rcf_text = ""
    orig_cbin = b""
    orig_vdfm_bytes = b""
    orig_cdf_bytes = b""
    orig_sdf_bytes = b""
    orig_mrdf_bytes = b""
    driver_bab_bytes = b""
    pak_mebs: dict[str, bytes] = {}

    with paks.PakReader(pak_path) as cpak:
        all_names = cpak.paths
        by_lower = {n.lower(): n for n in all_names}

        # Anims
        anim_prefix = folder + "\\anims\\"
        for n in all_names:
            nl = n.lower()
            if nl.startswith(anim_prefix):
                rel_sub = n[len(anim_prefix):].replace("\\", "/")
                if not rel_sub:
                    continue
                dst = anims_dir / rel_sub
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(cpak.read(n))
                created_files.append(dst)
            elif nl.startswith(folder + "\\") and nl.endswith(".csdbin"):
                dst = new_car_dir / f"{new_key}.csdbin"
                dst.write_bytes(cpak.read(n))
                created_files.append(dst)
            elif nl.startswith(folder + "\\") and nl.endswith(".meb"):
                pak_mebs[nl] = cpak.read(n)
            elif nl.startswith("animation\\driver\\") and nl.endswith(".bab"):
                if not driver_bab_bytes or (car_info.get("driver_char") or "").lower() in nl:
                    driver_bab_bytes = cpak.read(n)

        # Render VHF
        vhf_key = f"{folder}\\{car_info['render_model']}".lower()
        if vhf_key in by_lower:
            orig_vhf_text = cpak.read(by_lower[vhf_key]).decode("utf-8", "replace")
        else:
            vhf_hits = [n for n in all_names if n.lower().startswith(folder + "\\") and n.lower().endswith(".vhf") and "_cockpit" not in n.lower()]
            if vhf_hits:
                orig_vhf_text = cpak.read(vhf_hits[0]).decode("utf-8", "replace")

        # RCF
        rcf_hits = [n for n in all_names if n.lower().startswith(folder + "\\") and n.lower().endswith(".rcf")]
        if rcf_hits:
            orig_rcf_text = cpak.read(rcf_hits[0]).decode("utf-8", "replace")

        # Physics inside car pak
        for key_cand, attr in [
            (f"vehicles\\physics\\chassis\\{phys}.cdfbin", "cdf"),
            (f"vehicles\\physics\\suspension\\{phys}.sdfbin", "sdf"),
            (f"vehicles\\physics\\vehicles\\{phys}.vdfm", "vdfm"),
            (f"vehicles\\physics\\statistics\\{phys}.mrdf", "mrdf"),
        ]:
            if key_cand in by_lower:
                data = cpak.read(by_lower[key_cand])
                if attr == "cdf":
                    orig_cdf_bytes = data
                elif attr == "sdf":
                    orig_sdf_bytes = data
                elif attr == "vdfm":
                    orig_vdfm_bytes = data
                elif attr == "mrdf":
                    orig_mrdf_bytes = data

    # HRDFPERSISTENT.bff: cockpit.bin, motecdisplay.bin, pitcontroller.bin, cdp/cdv/cgp/vdp, configanim.bin
    hrdf_path = root / "Pakfiles" / "HRDFPERSISTENT.bff"
    if hrdf_path.is_file():
        with paks.PakReader(hrdf_path) as hrdf:
            cbin_target = (car_info.get("cockpit_bin_name") or "").lower()
            for n in hrdf.paths:
                nl = n.lower()
                if not nl.startswith(folder + "\\"):
                    continue
                fname = nl.rsplit("\\", 1)[-1]
                if fname == cbin_target or (not cbin_target and fname.endswith("cockpit.bin")):
                    orig_cbin = hrdf.read(n)
                elif nl.startswith(folder + "\\anims\\"):
                    rel_sub = n[len(folder + "\\anims\\"):].replace("\\", "/")
                    if rel_sub:
                        dst = anims_dir / rel_sub
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(hrdf.read(n))
                        created_files.append(dst)
                elif fname in ("motecdisplay.bin", "pitcontroller.bin") or fname.endswith((".cdp", ".cdv", ".cgp", ".vdp")):
                    dst = new_car_dir / fname
                    dst.write_bytes(hrdf.read(n))
                    created_files.append(dst)

    # PHYSICSPERSISTENT.bff: vdfm, mrdf, driveline.rg
    phys_pak = root / "Pakfiles" / "PHYSICSPERSISTENT.bff"
    dl_src = ""
    if phys_pak.is_file():
        with paks.PakReader(phys_pak) as pp:
            p_by_lower = {n.lower(): n for n in pp.paths}
            if not orig_vdfm_bytes:
                vk = f"vehicles\\physics\\vehicles\\{phys}.vdfm"
                if vk in p_by_lower:
                    orig_vdfm_bytes = pp.read(p_by_lower[vk])
            if not orig_mrdf_bytes:
                mk = f"vehicles\\physics\\statistics\\{phys}.mrdf"
                if mk in p_by_lower:
                    orig_mrdf_bytes = pp.read(p_by_lower[mk])
            if not orig_cdf_bytes:
                ck = f"vehicles\\physics\\chassis\\{phys}.cdfbin"
                if ck in p_by_lower:
                    orig_cdf_bytes = pp.read(p_by_lower[ck])
            if not orig_sdf_bytes:
                sk = f"vehicles\\physics\\suspension\\{phys}.sdfbin"
                if sk in p_by_lower:
                    orig_sdf_bytes = pp.read(p_by_lower[sk])
            if "vehicles\\physics\\driveline\\driveline.rg" in p_by_lower:
                rg_text = pp.read(p_by_lower["vehicles\\physics\\driveline\\driveline.rg"]).decode("latin-1", "replace")
                dl_src = donor_mod._find_driveline_record(rg_text, car, orig_vdfm_bytes or None, log=log)

    return {
        "created_files": created_files,
        "created_dirs": created_dirs,
        "orig_vhf_text": orig_vhf_text,
        "orig_rcf_text": orig_rcf_text,
        "orig_cbin": orig_cbin,
        "orig_vdfm_bytes": orig_vdfm_bytes,
        "orig_cdf_bytes": orig_cdf_bytes,
        "orig_sdf_bytes": orig_sdf_bytes,
        "orig_mrdf_bytes": orig_mrdf_bytes,
        "dl_src": dl_src,
        "driver_bab_bytes": driver_bab_bytes,
        "pak_mebs": pak_mebs,
    }


# ------------------------------------------------------------------ Main Entry Point
def swap_mod_3d(
    mod_dir,
    kn5_path,
    out_dir=None,
    *,
    target_mode: str = "auto",        # "auto" | "replace" | "clone" | "export"
    car_crd_rel: str = None,
    clone_name: str = "",
    clone_display: str = "",
    clone_class: str = "",
    ac_dir=None,
    skin_dir="auto",
    import_all_skins: bool = True,
    overrides: dict = None,
    compressed_dds: bool = True,
    max_tex_dim: int = 2048,
    bake_detail: bool = True,
    keep_mod_tyres: bool = False,
    align_wheels: bool = True,
    align_cockpit_cam: bool = True,
    generate_lods: bool = True,
    log=print,
) -> dict:
    """Replace or clone an AMS 2 MOD vehicle's 3D model using an Assetto Corsa `.kn5`."""
    kp = Path(kn5_path).resolve()
    if not kp.is_file():
        raise ModSwapError(f"Archivo .kn5 no encontrado: {kp}")

    # Resolve source mod (handles installed AMS 2 mod via game_root + car_crd_rel, installed subfolder, or external mod root)
    src_path = Path(mod_dir).resolve()
    if _is_ams2_game_root(src_path):
        if car_crd_rel and car_crd_rel.startswith("vanilla:"):
            vanilla_name = car_crd_rel.split(":", 1)[1].strip()
            car_info = _inspect_vanilla_car(src_path, vanilla_name)
            source_kind = "vanilla"
        else:
            # Allowed ONLY when targeting an already-registered installed MOD via `car_crd_rel`!
            inst = list_installed_mods(src_path)
            car_info = next((c for c in inst["cars"] if car_crd_rel and c["crd_rel"].lower() == car_crd_rel.lower()), None)
            if car_info is None:
                raise ModSwapError("Seleccioná un vehículo MOD instalado válido o un vehículo vanilla.")
            source_kind = "installed"
    else:
        mod_info = inspect_mod(src_path)
        source_kind = mod_info["source_kind"]
        car_info = None
        if car_crd_rel:
            car_info = next((c for c in mod_info["cars"] if c["crd_rel"].lower() == car_crd_rel.lower()), None)
        if car_info is None:
            car_info = mod_info["cars"][0]

    src_root = Path(car_info["root_dir"]).resolve()
    mode = target_mode
    if mode == "auto":
        mode = "clone" if source_kind == "vanilla" else ("replace" if source_kind == "installed" else "export")
    if source_kind == "vanilla" and mode != "clone":
        raise ModSwapError("Los vehículos vanilla solo se pueden usar en modo 'clone' (nunca se modifican archivos originales).")
    if mode in ("replace", "clone") and source_kind not in ("installed", "vanilla"):
        raise ModSwapError(f"El modo '{mode}' requiere un mod ya instalado o un vehículo vanilla de Automobilista 2.")

    kn5_tag = re.sub(r"[^a-z0-9_]+", "_", kp.stem.lower()).strip("_")[:24] or "kn5"
    mat_prefix = f"kn5_{kn5_tag[:12]}"

    # 1. Parse & classify KN5 FIRST (fail fast if encrypted!)
    log(f"leyendo KN5: {kp.name}")
    kn5 = kn5_read.parse_kn5(kp)
    ac_root = Path(ac_dir).resolve() if ac_dir else kp.parent
    acd = ac_mod.load_ac_data(ac_root)
    if acd["found_files"]:
        log(f"datos AC detectados: {', '.join(acd['found_files'])}")

    all_skins_raw = ac_mod.list_ac_skins(ac_root, [t.name for t in kn5.textures])
    resolved_skin = None
    if skin_dir == "auto":
        hit = next((s for s in all_skins_raw if s["overrides"]), all_skins_raw[0] if all_skins_raw else None)
        if hit:
            resolved_skin = hit["path"]
            log(f"skin AC seleccionada automáticamente: {hit['label']} ({', '.join(hit['overrides'][:5])})")
    elif skin_dir:
        resolved_skin = str(skin_dir)

    active_all_skins = None
    if import_all_skins and all_skins_raw:
        # Put user-chosen/auto-selected skin first as Livery #51, then all remaining skins from AC skins/
        if resolved_skin:
            rp = str(Path(resolved_skin).resolve())
            chosen = next((s for s in all_skins_raw if str(Path(s["path"]).resolve()) == rp), None)
            rest = [s for s in all_skins_raw if str(Path(s["path"]).resolve()) != rp]
            if chosen is None:
                chosen = {"name": Path(resolved_skin).name, "display_name": Path(resolved_skin).name, "path": resolved_skin, "preview": None, "overrides": []}
            active_all_skins = [chosen] + rest
        else:
            active_all_skins = list(all_skins_raw)
        log(f"se importarán {len(active_all_skins)} skins/liveries de AC para el selector de AMS 2")

    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides)
    if abs(plan.ground_y_offset) > 1e-4:
        log(f"altura KN5 normalizada al suelo AMS 2 ({plan.ground_y_offset:+.3f} m)")
    log(f"clasificado: {len(plan.assignments)} mallas · {plan.drive_side} · dims={plan.dimensions}")
    loaded_lods = KB.load_ac_lods(kp, ac_root, overrides=overrides, ac_data=acd, ground_y_offset=plan.ground_y_offset, log=log)
    new_name = new_key = new_display = ""
    if mode == "clone":
        raw_name = (clone_name or f"{car_info['name']}_{kn5_tag[:12]}").strip()
        new_name = re.sub(r"[^A-Za-z0-9_]+", "_", raw_name).strip("_")[:38]
        if not new_name or not new_name[0].isalpha():
            new_name = "mod_" + new_name
        new_key = new_name.lower()
        new_display = (clone_display or f"{car_info['display']} ({kp.stem})").strip()
        custom_hud_name = f"display_{new_key}"
    else:
        cf_tag = re.sub(r"[^a-z0-9_]+", "_", (car_info.get("car_folder") or car_info.get("name") or kn5_tag).lower()).strip("_") or kn5_tag
        custom_hud_name = f"display_{cf_tag}"

    raw_display_layout = (
        _extract_vanilla_display_layout(src_root, car_info)
        if source_kind == "vanilla"
        else _extract_base_display_layout(src_root, car_info.get("cockpit_vhf_rel"))
    )
    base_display_layout = _ensure_display_and_telemetry(
        kn5, src_root, source_kind, car_info, plan, acd, raw_display_layout,
        custom_hud_name=custom_hud_name, skin_dir=resolved_skin, log=log,
    )
    if base_display_layout:
        log(f"display base detectado: LCD UV={tuple(round(x, 3) for x in base_display_layout['lcd_uv'])}, {len(base_display_layout['rpm_leds'])} LEDs RPM, {len(base_display_layout.get('warn_leds', []))} alertas")

    # ========================================================================= MODE 1: REPLACE IN-PLACE (WITH BACKUP)
    if mode == "replace":
        car_dir = (src_root / car_info["car_dir_rel"]).resolve()
        car_folder = car_info["car_folder"]
        veh_root = car_dir.parent
        tex_root = _find_ci(veh_root, "Textures") or (veh_root / "Textures")
        tex_dir = tex_root / car_folder
        tex_dir.mkdir(parents=True, exist_ok=True)

        backup = _ModBackup(src_root, car_dir)
        log(f"reemplazando 3D directamente en mod instalado '{car_info['display']}' (backup en _kn5_backup/)...")

        orig_vhf_path = (src_root / car_info["vhf_rel"]) if car_info.get("vhf_rel") else (car_dir / car_info["render_model"])
        cpit_vhf_path = (src_root / car_info["cockpit_vhf_rel"]) if car_info.get("cockpit_vhf_rel") else (car_dir / car_info["cockpit_vhf_name"])
        shadow_p = _find_ci(car_dir, car_info["shadow_tex"]) or (car_dir / car_info["shadow_tex"])

        for fp in (orig_vhf_path, Path(str(orig_vhf_path) + ".bml"), cpit_vhf_path, Path(str(cpit_vhf_path) + ".bml"), shadow_p):
            backup.backup_file(fp)

        # Read original (or backed-up true original!) .vhf for tyre & shadow preservation
        orig_vhf_backup = backup.files_dir / _rel_posix(orig_vhf_path, src_root) if orig_vhf_path.exists() else None
        src_vhf_file = orig_vhf_backup if (orig_vhf_backup and orig_vhf_backup.is_file()) else orig_vhf_path
        orig_vhf_text = src_vhf_file.read_text(encoding="utf-8", errors="replace") if src_vhf_file.is_file() else ""

        preserved_groups, preserved_tyre_mebs = _extract_preserved_groups(
            orig_vhf_text, keep_tyres=keep_mod_tyres, new_hubs=plan.wheel_centres_ams2, log=log,
        )
        using_mod_tyres = keep_mod_tyres and len(preserved_tyre_mebs) == 4
        if using_mod_tyres and align_wheels:
            n_res = _resize_loose_mod_tyres(src_root, preserved_groups, plan, backup_cb=backup.backup_file, log=log)
            if n_res:
                log(f"neumáticos del mod redimensionados al tamaño del KN5: {n_res} archivos .meb")

        created = []
        em = _emit_kn5_3d_into_car(
            kn5, plan, src_root, car_dir, tex_dir, car_folder, car_info["name"],
            orig_vhf_path, cpit_vhf_path, shadow_p, preserved_groups, using_mod_tyres,
            mat_prefix=mat_prefix, resolved_skin=resolved_skin,
            all_skins=active_all_skins,
            loaded_lods=loaded_lods,
            compressed_dds=compressed_dds, max_tex_dim=max_tex_dim,
            bake_detail=bake_detail, generate_lods=generate_lods,
            shadow_width=car_info.get("shadow_width", 5.0),
            shadow_length=car_info.get("shadow_length", 7.0),
            base_display_layout=base_display_layout,
            created_files=created, log=log,
        )

        # Update .rcf / _hr.rcf so all imported AC liveries appear in AMS 2 menu (backing up originals first)
        liveries = em["mat_res"].get("liveries") or []
        if liveries:
            rcf_p = _find_ci(car_dir, f"{car_info['name']}.rcf") or (car_dir / f"{car_info['name'].lower()}.rcf")
            hr_rcf_p = _find_ci(car_dir, f"{car_info['name']}_hr.rcf") or (car_dir / f"{car_info['name'].lower()}_hr.rcf")
            tyre_replaces = []
            if using_mod_tyres and rcf_p.is_file():
                tyre_replaces = _extract_tyre_replaces(rcf_p.read_text(encoding="utf-8", errors="replace"))
            for rp_f in (rcf_p, hr_rcf_p):
                if rp_f.is_file():
                    backup.backup_file(rp_f)
                else:
                    created.append(rp_f)
            rcf_xml = kn5_vhf.build_rcf(
                car_folder, car_info["display"], em["mat_res"]["paint_mats"],
                extra_replaces=tyre_replaces, liveries=liveries,
            )
            rcf_p.write_text(rcf_xml, encoding="utf-8")
            hr_rcf_p.write_text(rcf_xml, encoding="utf-8")
            gui_vi = (
                _find_ci(src_root, f"GUI/VehicleImages/vehicleimages_{car_info['name'].lower()}")
                or _find_ci(src_root, f"GUI/VehicleImages/vehicleimages_{car_folder.lower()}")
            )
            if gui_vi and gui_vi.is_dir():
                dds_imgs = sorted(gui_vi.glob("*.dds"))
                pick_img = next((im for im in dds_imgs if im.stem.lower().endswith("_51")), dds_imgs[0] if dds_imgs else None)
                key_pref = pick_img.stem.rsplit("_livery_", 1)[0] if (pick_img and "_livery_" in pick_img.stem.lower()) else car_folder.lower()
                _emit_livery_previews(gui_vi, key_pref, liveries, fallback_img=pick_img, created_files=created, backup_cb=backup.backup_file)

        wheel_res = {"aligned": False}
        if align_wheels:
            wheel_res = _align_mod_wheels(
                src_root, car_info.get("sdf_rel"), car_info.get("cdf_rel"), car_info.get("vdfm_rel"),
                car_info.get("visual_dims") or {}, plan, backup_cb=backup.backup_file, log=log,
            )

        _write_custom_hud_files(
            src_root, base_display_layout,
            backup_cb=backup.backup_file, created_files=created, log=log,
        )

        eye_updated = False
        if car_info.get("cockpit_bin_rel"):
            cbin_p = src_root / car_info["cockpit_bin_rel"]
            if cbin_p.is_file():
                backup.backup_file(cbin_p)
                eye_updated = _apply_cockpit_bin_upgrades(
                    cbin_p, plan, acd, base_display_layout,
                    align_cockpit_cam=align_cockpit_cam,
                    backup_cb=backup.backup_file, created_files=created, log=log,
                )

        backup.record_added(created)
        backup.save()

        report = {
            "mode": "replace",
            "target_car": car_info["display"],
            "target_crd": car_info["crd_rel"],
            "source_kn5": str(kp),
            "skin_used": resolved_skin,
            "out_dir": str(car_dir),
            "vhf_written": _rel_posix(orig_vhf_path, src_root),
            "cockpit_vhf_written": _rel_posix(cpit_vhf_path, src_root),
            "using_mod_tyres": using_mod_tyres,
            "meb_count": len(em["meb_reports"]),
            "mtx_count": len(em["mat_res"]["mtx_files"]),
            "dds_count": len(em["mat_res"]["dds_files"]) + 1,
            "liveries_count": len(em["mat_res"].get("liveries") or []) or 1,
            "ac_lods_used": [t for t, _, _ in loaded_lods],
            "wheel_alignment": wheel_res,
            "cockpit_eye_updated": eye_updated,
            "has_backup": True,
            "ground_y_offset": round(plan.ground_y_offset, 4),
            "drive_side": plan.drive_side,
            "warnings": list(plan.warnings),
        }
        (car_dir / "kn5_swap_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
        log(f"¡Listo! 3D reemplazado en '{car_info['display']}' ({len(em['meb_reports'])} .meb, {len(em['mat_res']['mtx_files'])} .mtx, {len(em['mat_res']['dds_files']) + 1} .dds). Abrí AMS 2 y elegilo en el menú.")
        return report

    # ========================================================================= MODE 2: CLONE AS INDEPENDENT NEW CAR IN AMS 2
    if mode == "clone":
        orig_key = car_info["name"].lower()
        orig_car_dir = (src_root / car_info["car_dir_rel"]).resolve()
        veh_root = (src_root / "Vehicles") if source_kind == "vanilla" else orig_car_dir.parent
        new_car_dir = veh_root / new_key
        tex_root = _find_ci(veh_root, "Textures") or (veh_root / "Textures")
        new_tex_dir = tex_root / new_key
        new_umod_dir = src_root / "UserData" / "Mods" / new_name

        if new_key == orig_key or new_key == car_info["car_folder"].lower():
            raise ModSwapError("El nombre interno del clon debe ser distinto al del mod original.")
        if new_car_dir.exists() and not (new_umod_dir / "_kn5_clone.json").is_file():
            raise ModSwapError(f"Ya existe una carpeta '{new_car_dir.name}' en Vehicles\\. Elegí otro nombre interno para el clon.")
        if new_umod_dir.exists() and not (new_umod_dir / "_kn5_clone.json").is_file():
            raise ModSwapError(f"Ya existe un mod '{new_name}' en UserData\\Mods\\. Elegí otro nombre interno para el clon.")
        # If re-generating an existing KN5 clone of the same name, uninstall the previous clone cleanly first
        if (new_umod_dir / "_kn5_clone.json").is_file():
            uninstall_clone(new_name, src_root, log=log)

        log(f"clonando '{car_info['display']}' -> nuevo vehículo independiente '{new_display}' ({new_name})...")
        created_files = []
        created_dirs = [new_car_dir, new_tex_dir]
        new_car_dir.mkdir(parents=True, exist_ok=True)
        vdata = (
            _unpack_vanilla_clone_assets(src_root, car_info, new_car_dir, new_key, log=log)
            if source_kind == "vanilla"
            else None
        )
        if vdata:
            created_files.extend(vdata["created_files"])
            created_dirs.extend(vdata["created_dirs"])
        new_tex_dir.mkdir(parents=True, exist_ok=True)

        # 2a. Copy & rename support files (anims, cameras .cdp/.cdv/.cgp/.vdp, sound .csdbin, motec/pit bins)
        orig_anims = _find_ci(orig_car_dir, "anims")
        if orig_anims and orig_anims.is_dir():
            dst_anims = new_car_dir / "anims"
            dst_anims.mkdir(parents=True, exist_ok=True)
            for af in orig_anims.iterdir():
                if not af.is_file():
                    continue
                low = af.name.lower()
                if orig_key in low:
                    new_an = re.sub(re.escape(orig_key), new_key, af.name, flags=re.I)
                    shutil.copy2(af, dst_anims / new_an)
                else:
                    shutil.copy2(af, dst_anims / af.name)
        for shared_bin in ("motecdisplay.bin", "pitcontroller.bin"):
            sb = _find_ci(orig_car_dir, shared_bin)
            if sb and sb.is_file():
                shutil.copy2(sb, new_car_dir / sb.name)
        has_local_driver = False
        src_driver_stem = car_info.get("driver_char") or car_info["name"]
        for ext in (".cdp", ".cdv", ".cgp", ".vdp"):
            sf = _find_ci(orig_car_dir, f"{src_driver_stem}{ext}") or _find_ci(orig_car_dir, f"{car_info['name']}{ext}")
            if sf and sf.is_file():
                shutil.copy2(sf, new_car_dir / f"{new_key}{ext}")
                has_local_driver = True
        sf_csd = _find_ci(orig_car_dir, f"{car_info['name']}.csdbin")
        if sf_csd and sf_csd.is_file():
            shutil.copy2(sf_csd, new_car_dir / f"{new_key}.csdbin")

        # 2b. Retarget cockpit.bin -> <new_name>_Cockpit.bin pointing to <new_name>_Cockpit.vhf
        new_cbin_name = ""
        new_cpit_vhf_name = f"{new_name}_Cockpit.vhf"
        eye_updated = False
        orig_cbin_bytes = vdata["orig_cbin"] if (vdata and vdata.get("orig_cbin")) else None
        if orig_cbin_bytes is None and car_info.get("cockpit_bin_rel"):
            orig_cbin = src_root / car_info["cockpit_bin_rel"]
            if orig_cbin.is_file():
                orig_cbin_bytes = orig_cbin.read_bytes()
        repositioned_driver_char = ""
        if orig_cbin_bytes:
            orig_eye = None
            try:
                _cb_orig = cockpit_mod.CockpitBin(orig_cbin_bytes)
                if len(_cb_orig.data) >= cockpit_mod.F_EYE_POS + 12:
                    orig_eye = struct.unpack_from("<3f", _cb_orig.data, cockpit_mod.F_EYE_POS)
            except Exception:
                orig_eye = None
            new_cbin_name = f"{new_name}_Cockpit.bin"
            cbin_bytes = cockpit_mod.retarget_cockpit_bin(
                orig_cbin_bytes, orig_key, new_key, new_name,
                resource_path=f"vehicles\\{new_key}\\{new_cbin_name.lower()}",
                vhf_name=new_cpit_vhf_name,
                eye_position=plan.eye_ams2 if align_cockpit_cam else None,
            )
            (new_car_dir / new_cbin_name).write_bytes(cbin_bytes)
            eye_updated = bool(align_cockpit_cam)
            log(f"cockpit.bin clonado y redirigido -> {new_cpit_vhf_name}")

            if orig_eye is not None and plan.eye_ams2 is not None:
                delta_eye = (
                    plan.eye_ams2[0] - orig_eye[0],
                    plan.eye_ams2[1] - orig_eye[1],
                    plan.eye_ams2[2] - orig_eye[2],
                )
            else:
                delta_eye = (0.0, 0.0, 0.0)
            drv_bab = vdata.get("driver_bab_bytes") if vdata else b""
            if not drv_bab:
                bab_p = _find_ci(src_root, f"Animation/Driver/{src_driver_stem}/{src_driver_stem}.bab")
                if bab_p and bab_p.is_file():
                    drv_bab = bab_p.read_bytes()
            if drv_bab and (sum(abs(x) for x in delta_eye) > 1e-4 or source_kind == "installed"):
                drv_dir = src_root / "Animation" / "Driver" / new_key
                drv_dir.mkdir(parents=True, exist_ok=True)
                created_dirs.append(drv_dir)
                drv_dst = drv_dir / f"{new_key}.bab"
                drv_dst.write_bytes(_reposition_driver_bab(drv_bab, delta_eye))
                created_files.append(drv_dst)
                repositioned_driver_char = new_key
                if sum(abs(x) for x in delta_eye) > 1e-4:
                    log(f"piloto reposicionado a AC (Δ={tuple(round(v, 3) for v in delta_eye)}) -> {drv_dst.name}")

        # 2c. Preserve & copy loose mod tyres into new_car_dir so resizing never touches the original mod
        orig_vhf_path = (src_root / car_info["vhf_rel"]) if car_info.get("vhf_rel") else None
        orig_vhf_text = (
            vdata["orig_vhf_text"]
            if vdata is not None
            else (orig_vhf_path.read_text(encoding="utf-8", errors="replace") if (orig_vhf_path and orig_vhf_path.is_file()) else "")
        )
        preserved_groups, preserved_tyre_mebs = _extract_preserved_groups(
            orig_vhf_text, keep_tyres=keep_mod_tyres, new_hubs=plan.wheel_centres_ams2, log=log,
        )
        using_mod_tyres = keep_mod_tyres and len(preserved_tyre_mebs) == 4
        if using_mod_tyres and vdata is not None:
            # Extract preserved tyre .meb files from vanilla pak into new_car_dir
            pak_mebs = vdata.get("pak_mebs") or {}
            meb_by_name = {k.rsplit("\\", 1)[-1].lower(): v for k, v in pak_mebs.items()}
            for m_rel in preserved_tyre_mebs:
                m_fname = m_rel.replace("\\", "/").rsplit("/", 1)[-1]
                raw_meb = meb_by_name.get(m_fname.lower())
                if raw_meb:
                    dst_meb = new_car_dir / m_fname
                    dst_meb.write_bytes(raw_meb)
                    created_files.append(dst_meb)
            for grp_info in preserved_groups.values():
                for obj in grp_info.get("objects", []):
                    obj["meb"] = f"vehicles\\{new_key}\\{obj['meb'].replace(chr(92), '/').rsplit('/', 1)[-1]}"
            if align_wheels:
                n_res = _resize_loose_mod_tyres(src_root, preserved_groups, plan, log=log)
                if n_res:
                    log(f"neumáticos vanilla redimensionados: {n_res} archivos .meb")
        elif using_mod_tyres:
            _copy_preserved_tyres_for_clone(src_root, new_car_dir, new_key, preserved_groups, [])
            if align_wheels:
                n_res = _resize_loose_mod_tyres(src_root, preserved_groups, plan, log=log)
                if n_res:
                    log(f"neumáticos clonados y redimensionados: {n_res} archivos .meb")

        # 2d. Emit all KN5 3D meshes, materials, DDS textures, .vhf, _Cockpit.vhf, _ambsh.dds
        new_ext_vhf = new_car_dir / f"{new_name}.vhf"
        new_cpit_vhf = new_car_dir / new_cpit_vhf_name
        new_shadow = new_car_dir / f"{new_name}_ambsh.dds"
        em = _emit_kn5_3d_into_car(
            kn5, plan, src_root, new_car_dir, new_tex_dir, new_key, new_name,
            new_ext_vhf, new_cpit_vhf, new_shadow, preserved_groups, using_mod_tyres,
            mat_prefix=mat_prefix, resolved_skin=resolved_skin,
            all_skins=active_all_skins,
            loaded_lods=loaded_lods,
            compressed_dds=compressed_dds, max_tex_dim=max_tex_dim,
            bake_detail=bake_detail, generate_lods=generate_lods,
            shadow_width=car_info.get("shadow_width", 5.0),
            shadow_length=car_info.get("shadow_length", 7.0),
            base_display_layout=base_display_layout,
            log=log,
        )

        # Calibrate cloned cockpit.bin gauges & custom AC HUD / fallback MFD + motecdisplay.bin
        _write_custom_hud_files(src_root, base_display_layout, created_files=created_files, log=log)
        for cbin_cand in sorted(new_car_dir.glob("*_cockpit.bin")):
            _apply_cockpit_bin_upgrades(
                cbin_cand, plan, acd, base_display_layout,
                align_cockpit_cam=False, created_files=created_files, log=log,
            )

        # Clean .rcf / _hr.rcf pointing to all KN5 liveries (and preserving source mod tyre texture swaps!)
        tyre_replaces = []
        if using_mod_tyres:
            rcf_src = vdata.get("orig_rcf_text", "") if vdata is not None else ""
            if not rcf_src:
                orig_rcf = _find_ci(orig_car_dir, f"{car_info['name']}.rcf")
                if orig_rcf and orig_rcf.is_file():
                    rcf_src = orig_rcf.read_text(encoding="utf-8", errors="replace")
            tyre_replaces = _extract_tyre_replaces(rcf_src)
        liveries = em["mat_res"].get("liveries") or []
        rcf_xml = kn5_vhf.build_rcf(
            new_key, new_display, em["mat_res"]["paint_mats"],
            extra_replaces=tyre_replaces, liveries=liveries,
        )
        (new_car_dir / f"{new_key}.rcf").write_text(rcf_xml, encoding="utf-8")
        (new_car_dir / f"{new_key}_hr.rcf").write_text(rcf_xml, encoding="utf-8")

        # 2e. Clone physics files cleanly (identical engine/gearbox/tyres/aero; own vdfm/mrdf/cdfbin + own sdfbin for wheel alignment!)
        phys_root = _find_ci(veh_root, "physics") or (veh_root / "physics")
        new_vdfm_rel = None
        new_sdf_rel = None
        new_cdf_rel = None
        orig_vdfm_bytes = vdata.get("orig_vdfm_bytes") or None if vdata is not None else None
        if orig_vdfm_bytes is None and car_info.get("vdfm_rel"):
            orig_vdfm_p = src_root / car_info["vdfm_rel"]
            if orig_vdfm_p.is_file():
                orig_vdfm_bytes = orig_vdfm_p.read_bytes()
        if orig_vdfm_bytes:
            renames = {}
            cdf_bytes = vdata.get("orig_cdf_bytes") or None if vdata is not None else None
            if cdf_bytes is None and car_info.get("cdf_rel"):
                orig_cdf = src_root / car_info["cdf_rel"]
                if orig_cdf.is_file():
                    cdf_bytes = orig_cdf.read_bytes()
            if cdf_bytes:
                dst_cdf = phys_root / "chassis" / f"{new_key}.cdfbin"
                dst_cdf.parent.mkdir(parents=True, exist_ok=True)
                dst_cdf.write_bytes(cdf_bytes)
                created_files.append(dst_cdf)
                new_cdf_rel = _rel_posix(dst_cdf, src_root)
                renames[buildphys.VDFM_CHASSIS] = new_key
            if align_wheels:
                sdf_bytes = vdata.get("orig_sdf_bytes") or None if vdata is not None else None
                if sdf_bytes is None and car_info.get("sdf_rel"):
                    orig_sdf = src_root / car_info["sdf_rel"]
                    if orig_sdf.is_file():
                        sdf_bytes = orig_sdf.read_bytes()
                if sdf_bytes:
                    dst_sdf = phys_root / "suspension" / f"{new_key}.sdfbin"
                    dst_sdf.parent.mkdir(parents=True, exist_ok=True)
                    dst_sdf.write_bytes(sdf_bytes)
                    created_files.append(dst_sdf)
                    new_sdf_rel = _rel_posix(dst_sdf, src_root)
                    renames[buildphys.VDFM_SUSPENSION] = new_key
            new_vb = buildphys.write_vdfm_in_place(orig_vdfm_bytes, renames)
            dst_vdfm = phys_root / "vehicles" / f"{new_key}.vdfm"
            dst_vdfm.parent.mkdir(parents=True, exist_ok=True)
            dst_vdfm.write_bytes(new_vb)
            created_files.append(dst_vdfm)
            new_vdfm_rel = _rel_posix(dst_vdfm, src_root)

        mrdf_bytes = vdata.get("orig_mrdf_bytes") or None if vdata is not None else None
        if mrdf_bytes is None and car_info.get("mrdf_rel"):
            orig_mrdf = src_root / car_info["mrdf_rel"]
            if orig_mrdf.is_file():
                mrdf_bytes = orig_mrdf.read_bytes()
        if mrdf_bytes:
            dst_mrdf = phys_root / "statistics" / f"{new_key}.mrdf"
            dst_mrdf.parent.mkdir(parents=True, exist_ok=True)
            dst_mrdf.write_bytes(mrdf_bytes)
            created_files.append(dst_mrdf)

        wheel_res = {"aligned": False}
        if align_wheels and (new_sdf_rel or new_vdfm_rel):
            wheel_res = _align_mod_wheels(
                src_root, new_sdf_rel, new_cdf_rel, new_vdfm_rel,
                car_info.get("visual_dims") or {}, plan, log=log,
            )

        # 2f. Copy Pakfiles/Vehicles/<orig>.bff & _Cockpit.bff -> <new_name>.bff & _Cockpit.bff
        paks_veh = _find_ci(src_root, "Pakfiles/Vehicles")
        if paks_veh and paks_veh.is_dir():
            for suf in ("", "_Cockpit"):
                src_bff = _find_ci(paks_veh, f"{car_info['name']}{suf}.bff") or _find_ci(paks_veh, f"{car_info['car_folder']}{suf}.bff")
                if src_bff and src_bff.is_file():
                    dst_bff = paks_veh / f"{new_name}{suf}.bff"
                    shutil.copy2(src_bff, dst_bff)
                    created_files.append(dst_bff)
                    log(f"pak base clonado: Pakfiles\\Vehicles\\{dst_bff.name}")

        # 2g. Generate per-livery GUI menu thumbnails (AC preview.jpg or cloned donor thumbnail fallback)
        gui_vi = (
            _find_ci(src_root, f"GUI/VehicleImages/vehicleimages_{orig_key}")
            or _find_ci(src_root, f"GUI/VehicleImages/vehicleimages_{car_info['car_folder'].lower()}")
        )
        pick_img = None
        if gui_vi and gui_vi.is_dir():
            dds_imgs = sorted(gui_vi.glob("*.dds"))
            if dds_imgs:
                pick_img = next((im for im in dds_imgs if im.stem.lower().endswith("_51")), dds_imgs[0])
        has_any_preview = bool(pick_img) or any(liv.get("preview") for liv in (liveries or []))
        if has_any_preview:
            dst_vi = (gui_vi.parent if gui_vi and gui_vi.is_dir() else (src_root / "GUI" / "VehicleImages")) / f"vehicleimages_{new_key}"
            dst_vi.mkdir(parents=True, exist_ok=True)
            created_dirs.append(dst_vi)
            if liveries:
                _emit_livery_previews(dst_vi, new_key, liveries, fallback_img=pick_img)
            elif pick_img and pick_img.is_file():
                shutil.copy2(pick_img, dst_vi / f"{new_key}_livery_51.dds")

        # 2h. Build <new_key>.crd & register in UserData/Mods/<new_name>/
        orig_crd_txt = (
            car_info["vanilla_crd_txt"]
            if source_kind == "vanilla"
            else (src_root / car_info["crd_rel"]).read_text(encoding="utf-8", errors="replace")
        )
        xlastid = _next_free_xlastid(src_root)
        new_crd_txt = _build_clone_crd(
            orig_crd_txt, new_name, new_display, new_key, new_cbin_name, xlastid,
            new_class=(clone_class or "").strip(),
            driver_char=repositioned_driver_char or (new_name if has_local_driver else ""),
        )
        new_crd_path = new_car_dir / f"{new_key}.crd"
        new_crd_path.write_text(new_crd_txt, encoding="utf-8")

        new_umod_dir.mkdir(parents=True, exist_ok=True)
        (new_umod_dir / f"{new_name}.xml").write_text(
            crd_mod.MOD_XML.format(name=new_name, display=new_display.replace("&", "&amp;").replace('"', "&quot;")),
            encoding="utf-8",
        )
        (new_umod_dir / "vehiclelist.lst").write_text(f"vehicles\\{new_key}\\{new_key}.crd\n", encoding="utf-8")

        dl_src = (
            vdata["dl_src"]
            if source_kind == "vanilla" and vdata and vdata.get("dl_src")
            else _resolve_mod_driveline_record(src_root, car_info, orig_vdfm_bytes, log=log)
        )
        dl_new = re.sub(r"^RECORD\s+\S+", f"RECORD {new_key.upper()}_DRIVELINE_01", dl_src, count=1, flags=re.M)
        dl_new = re.sub(r'(^\s*name\s+)"[^"]*"', rf'\1"{new_key.upper()}"', dl_new, count=1, flags=re.M | re.I)
        (new_umod_dir / "driveline.rg").write_text(dl_new, encoding="latin-1")

        clone_manifest = {
            "mod_name": new_name,
            "display_name": new_display,
            "source_car": car_info["display"],
            "source_kn5": str(kp),
            "created_files": [_rel_posix(p, src_root) for p in created_files],
            "created_dirs": [_rel_posix(d, src_root) for d in created_dirs],
        }
        (new_umod_dir / "_kn5_clone.json").write_text(json.dumps(clone_manifest, indent=1), encoding="utf-8")

        report = {
            "mode": "clone",
            "target_car": new_display,
            "clone_name": new_name,
            "target_crd": _rel_posix(new_crd_path, src_root),
            "source_kn5": str(kp),
            "skin_used": resolved_skin,
            "out_dir": str(new_car_dir),
            "user_mod_dir": str(new_umod_dir),
            "vhf_written": _rel_posix(new_ext_vhf, src_root),
            "cockpit_vhf_written": _rel_posix(new_cpit_vhf, src_root),
            "using_mod_tyres": using_mod_tyres,
            "meb_count": len(em["meb_reports"]),
            "mtx_count": len(em["mat_res"]["mtx_files"]),
            "dds_count": len(em["mat_res"]["dds_files"]) + 1,
            "liveries_count": len(em["mat_res"].get("liveries") or []) or 1,
            "ac_lods_used": [t for t, _, _ in loaded_lods],
            "wheel_alignment": wheel_res,
            "cockpit_eye_updated": eye_updated,
            "ground_y_offset": round(plan.ground_y_offset, 4),
            "drive_side": plan.drive_side,
            "warnings": list(plan.warnings),
        }
        (new_car_dir / "kn5_swap_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
        log(f"¡Listo! Vehículo nuevo '{new_display}' creado y registrado en UserData\\Mods\\{new_name}. Ya aparece en el menú de AMS 2 junto al mod original.")
        return report

    # ========================================================================= MODE 3: EXTERNAL MOD EXPORT (CLONE FOLDER)
    dst_mod = Path(out_dir).resolve() if out_dir else (src_root.parent / f"{src_root.name}_{kn5_tag}")
    if _is_ams2_game_root(dst_mod):
        raise ModSwapError("La carpeta de salida no puede ser la instalación vanilla de Automobilista 2.")
    if dst_mod == src_root:
        raise ModSwapError("La carpeta de salida debe ser distinta a la carpeta del mod original.")
    if src_root in dst_mod.parents:
        raise ModSwapError("La carpeta de salida no puede estar dentro de la carpeta del mod original.")

    log(f"clonando mod externo '{src_root.name}' -> {dst_mod}")
    if dst_mod.exists():
        shutil.rmtree(dst_mod)
    shutil.copytree(src_root, dst_mod)

    car_dir = dst_mod / car_info["car_dir_rel"]
    car_dir.mkdir(parents=True, exist_ok=True)
    car_folder = car_info["car_folder"]
    veh_root = car_dir.parent
    tex_root = _find_ci(veh_root, "Textures") or (veh_root / "Textures")
    tex_dir = tex_root / car_folder
    tex_dir.mkdir(parents=True, exist_ok=True)

    orig_vhf_path = (dst_mod / car_info["vhf_rel"]) if car_info.get("vhf_rel") else (car_dir / car_info["render_model"])
    cpit_vhf_path = (dst_mod / car_info["cockpit_vhf_rel"]) if car_info.get("cockpit_vhf_rel") else (car_dir / car_info["cockpit_vhf_name"])
    shadow_p = _find_ci(car_dir, car_info["shadow_tex"]) or (car_dir / car_info["shadow_tex"])
    orig_vhf_text = orig_vhf_path.read_text(encoding="utf-8", errors="replace") if orig_vhf_path.is_file() else ""

    preserved_groups, preserved_tyre_mebs = _extract_preserved_groups(
        orig_vhf_text, keep_tyres=keep_mod_tyres, new_hubs=plan.wheel_centres_ams2, log=log,
    )
    using_mod_tyres = keep_mod_tyres and len(preserved_tyre_mebs) == 4
    if using_mod_tyres and align_wheels:
        n_res = _resize_loose_mod_tyres(dst_mod, preserved_groups, plan, log=log)
        if n_res:
            log(f"neumáticos del mod redimensionados: {n_res} archivos .meb")

    em = _emit_kn5_3d_into_car(
        kn5, plan, dst_mod, car_dir, tex_dir, car_folder, car_info["name"],
        orig_vhf_path, cpit_vhf_path, shadow_p, preserved_groups, using_mod_tyres,
        mat_prefix=mat_prefix, resolved_skin=resolved_skin,
        all_skins=active_all_skins,
        loaded_lods=loaded_lods,
        compressed_dds=compressed_dds, max_tex_dim=max_tex_dim,
        bake_detail=bake_detail, generate_lods=generate_lods,
        shadow_width=car_info.get("shadow_width", 5.0),
        shadow_length=car_info.get("shadow_length", 7.0),
        base_display_layout=base_display_layout,
        log=log,
    )

    liveries = em["mat_res"].get("liveries") or []
    if liveries:
        rcf_p = _find_ci(car_dir, f"{car_info['name']}.rcf") or (car_dir / f"{car_folder.lower()}.rcf")
        hr_rcf_p = _find_ci(car_dir, f"{car_info['name']}_hr.rcf") or (car_dir / f"{car_folder.lower()}_hr.rcf")
        tyre_replaces = _extract_tyre_replaces(rcf_p.read_text(encoding="utf-8", errors="replace")) if (using_mod_tyres and rcf_p.is_file()) else []
        rcf_xml = kn5_vhf.build_rcf(
            car_folder, car_info["display"], em["mat_res"]["paint_mats"],
            extra_replaces=tyre_replaces, liveries=liveries,
        )
        rcf_p.write_text(rcf_xml, encoding="utf-8")
        hr_rcf_p.write_text(rcf_xml, encoding="utf-8")
        gui_vi = (
            _find_ci(dst_mod, f"GUI/VehicleImages/vehicleimages_{car_info['name'].lower()}")
            or _find_ci(dst_mod, f"GUI/VehicleImages/vehicleimages_{car_folder.lower()}")
        )
        if gui_vi and gui_vi.is_dir():
            dds_imgs = sorted(gui_vi.glob("*.dds"))
            pick_img = next((im for im in dds_imgs if im.stem.lower().endswith("_51")), dds_imgs[0] if dds_imgs else None)
            key_pref = pick_img.stem.rsplit("_livery_", 1)[0] if (pick_img and "_livery_" in pick_img.stem.lower()) else car_folder.lower()
            _emit_livery_previews(gui_vi, key_pref, liveries, fallback_img=pick_img)

    wheel_res = {"aligned": False}
    if align_wheels:
        wheel_res = _align_mod_wheels(
            dst_mod, car_info.get("sdf_rel"), car_info.get("cdf_rel"), car_info.get("vdfm_rel"),
            car_info.get("visual_dims") or {}, plan, log=log,
        )

    _write_custom_hud_files(dst_mod, base_display_layout, log=log)

    eye_updated = False
    if car_info.get("cockpit_bin_rel"):
        cbin_p = dst_mod / car_info["cockpit_bin_rel"]
        if cbin_p.is_file():
            eye_updated = _apply_cockpit_bin_upgrades(
                cbin_p, plan, acd, base_display_layout,
                align_cockpit_cam=align_cockpit_cam, log=log,
            )

    report = {
        "mode": "export",
        "source_mod": str(src_root),
        "target_car": car_info["display"],
        "target_crd": car_info["crd_rel"],
        "source_kn5": str(kp),
        "skin_used": resolved_skin,
        "out_dir": str(dst_mod),
        "vhf_written": _rel_posix(orig_vhf_path, dst_mod),
        "cockpit_vhf_written": _rel_posix(cpit_vhf_path, dst_mod),
        "using_mod_tyres": using_mod_tyres,
        "meb_count": len(em["meb_reports"]),
        "mtx_count": len(em["mat_res"]["mtx_files"]),
        "dds_count": len(em["mat_res"]["dds_files"]) + 1,
        "liveries_count": len(em["mat_res"].get("liveries") or []) or 1,
        "ac_lods_used": [t for t, _, _ in loaded_lods],
        "wheel_alignment": wheel_res,
        "cockpit_eye_updated": eye_updated,
        "ground_y_offset": round(plan.ground_y_offset, 4),
        "drive_side": plan.drive_side,
        "warnings": list(plan.warnings),
    }
    (dst_mod / "kn5_swap_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    log(f"¡Listo! Paquete mod generado en {dst_mod} ({len(em['meb_reports'])} .meb, {len(em['mat_res']['mtx_files'])} .mtx, {len(em['mat_res']['dds_files']) + 1} .dds).")
    return report
