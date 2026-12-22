"""Pure-stdlib vanilla AMS 2 vehicle cloner (creates an editable, independent MOD without replacing 3D/physics)."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .. import buildphys, cockpit as cockpit_mod, crd as crd_mod, donor as donor_mod, game, liveries as liveries_mod, paks


def is_ams2_game_root(path: Path) -> bool:
    p = Path(path).resolve()
    if (p / "AMS2AVX.exe").exists():
        return True
    if (p / "Pakfiles" / "BOOTFLOW.bff").exists() and (p / "Pakfiles" / "PHYSICSPERSISTENT.bff").exists():
        return True
    return False


def find_ci(root: Path, rel_path: str) -> Path | None:
    """Resolve `rel_path` case-insensitively under `root`."""
    cur = Path(root)
    parts = [pt for pt in str(rel_path).replace("\\", "/").split("/") if pt and pt != "."]
    for pt in parts:
        exact = cur / pt
        if exact.exists():
            cur = exact
            continue
        if not cur.is_dir():
            return None
        pt_l = pt.lower()
        hit = next((c for c in cur.iterdir() if c.name.lower() == pt_l), None)
        if hit is None:
            return None
        cur = hit
    return cur


def rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def clean_vehiclelist_crd(line: str) -> str:
    """Clean one line of `vehiclelist.lst` (strips comments and leading `@` loose-file marker on filename)."""
    s = line.strip().strip('"').strip("'")
    if not s or s.startswith(("#", "//", ";")):
        return ""
    parts = re.split(r"[\\/]+", s.lstrip("/\\"))
    if parts and parts[-1].startswith("@"):
        parts[-1] = parts[-1][1:]
    return "/".join(parts)


def next_free_xlastid(game_root: Path) -> int:
    mx = 560
    umods = game_root / "UserData" / "Mods"
    if umods.is_dir():
        for vlist in umods.glob("*/vehiclelist.lst"):
            for ln in vlist.read_text(errors="replace").splitlines():
                rel = clean_vehiclelist_crd(ln)
                if not rel:
                    continue
                cp = find_ci(game_root, rel)
                if cp and cp.is_file():
                    m = re.search(r'<prop\s+name="XLASTID"\s+data="(\d+)"', cp.read_text(errors="replace"))
                    if m:
                        mx = max(mx, int(m.group(1)))
    return mx + 1


def build_clone_crd(
    donor_crd_text: str,
    new_name: str,
    new_display: str,
    new_key: str,
    cockpit_bin_name: str,
    xlastid: int,
    new_class: str = "",
    driver_char: str = "",
    imsa_cockpit_bin_name: str = "",
    keep_exhaust: bool = False,
    clear_variants: bool | None = None,
) -> str:
    """Retarget a `.crd` XML file for an independent clone mod."""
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
        props["IMSA Cockpit properties"] = imsa_cockpit_bin_name or cockpit_bin_name
    if new_class:
        props["Vehicle Class"] = new_class
    if (not keep_exhaust) if clear_variants is None else bool(clear_variants):
        for var_prop in (
            "Vehicle Variant Oval",
            "Vehicle Variant Short Oval",
            "Vehicle Variant Short Track",
            "Vehicle Variant Speedway",
            "Vehicle Variant Super Speedway",
            "Vehicle Variant High Downforce Track",
        ):
            props[var_prop] = ""

    drop_props = {"DLC ID"} if keep_exhaust else crd_mod.DROP
    head, data = donor_crd_text.split('<data class="VehicleDetails"', 1)
    head = "".join(
        ln for ln in head.splitlines(keepends=True)
        if not any(f'<prop name="{x}" type=' in ln for x in drop_props)
    )
    out = []
    for line in data.splitlines():
        m = re.search(r'<prop name="([^"]+)" data="[^"]*"', line)
        if m and m.group(1) in drop_props:
            continue
        if m and m.group(1) in props:
            val = str(props[m.group(1)]).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
            line = line[:m.start()] + f'<prop name="{m.group(1)}" data="{val}"' + line[m.end():]
        out.append(line)
    return head + '<data class="VehicleDetails"' + "\r\n".join(out) + "\r\n"


def inspect_vanilla_car(root: Path, car_name: str) -> dict:
    """Build a virtual `car_info` descriptor for a vanilla AMS 2 car from its `.bff` paks."""
    clean_name = car_name.split(":", 1)[1].strip() if str(car_name).lower().startswith("vanilla:") else str(car_name).strip()
    vehicles_dir = root / "Pakfiles" / "Vehicles"
    boot_path = root / "Pakfiles" / "BOOTFLOW.bff"
    if not boot_path.is_file():
        raise ValueError(f"No se encontró BOOTFLOW.bff en {root}.")

    car = None
    try:
        fg = game.find_game()
        if fg and Path(fg).resolve() == Path(root).resolve():
            car = next((c for c in game.list_cars(root) if c["name"].lower() == clean_name.lower()), None)
    except Exception:
        car = None

    with paks.PakReader(boot_path) as boot:
        if car is None:
            pak_map = {p.stem.lower(): p.name for p in vehicles_dir.glob("*.bff")} if vehicles_dir.is_dir() else {}
            for f in boot.paths:
                low = f.lower()
                if not (low.startswith("vehicles\\") and low.endswith(".crd")):
                    continue
                p_map = game.crd_props(boot.read(f).decode("utf-8", "replace"))
                nm = p_map.get("Name", "")
                if nm.lower() == clean_name.lower():
                    pk = pak_map.get(nm.lower())
                    if pk:
                        car = {
                            "name": nm,
                            "display": p_map.get("Vehicle Name", nm),
                            "manufacturer": p_map.get("VehicleManufacturer", ""),
                            "cls": p_map.get("Vehicle Class", ""),
                            "year": p_map.get("Vehicle Year", ""),
                            "pak": pk,
                            "physics": p_map.get("Vehicle Physics Model", nm),
                            "crd": f,
                            "cockpit": pak_map.get(nm.lower() + "_cockpit"),
                            "livery": pak_map.get(nm.lower() + "_livery"),
                        }
                    break
        if car is None:
            raise ValueError(f"Vehículo vanilla '{clean_name}' no encontrado en Automobilista 2.")
        crd_txt = boot.read(car["crd"]).decode("utf-8", "replace")
    props = game.crd_props(crd_txt)
    name = props.get("Name") or car["name"]
    display = props.get("Vehicle Name") or car["display"]
    render_model = props.get("Vehicle Render Model") or f"{name}.vhf"
    phys_model = props.get("Vehicle Physics Model") or car["physics"] or name
    cockpit_bin_name = props.get("Cockpit properties") or ""
    imsa_cockpit_bin_name = props.get("IMSA Cockpit properties") or ""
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
        "imsa_cockpit_bin_name": imsa_cockpit_bin_name,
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


def _rewrite_vhf_for_clone(vhf_text: str, orig_folder_name: str, new_key: str, orig_key: str, new_name: str) -> str:
    """Redirect `<RESOURCE Filename="vehicles\\<orig_folder>\\..." />` to `vehicles\\<new_key>\\...` and `<CAR Name=...>`."""
    pat = re.compile(r'(<RESOURCE\b[^>]*\bFilename=")vehicles\\' + re.escape(orig_folder_name) + r'\\([^"]*")', re.I)
    out = pat.sub(lambda m: f'{m.group(1)}vehicles\\{new_key}\\{m.group(2)}', vhf_text)
    out = re.sub(
        r'(<CAR\b[^>]*\bName=")([^"]*)(")',
        lambda m: m.group(1) + re.sub(re.escape(orig_key), new_name, m.group(2), flags=re.I) + m.group(3),
        out,
        count=1,
    )
    return out


def _rewrite_rcf_for_clone(rcf_text: str, orig_folder_name: str, new_key: str) -> str:
    """Redirect CustomLiveries Overrides path & texture paths in cloned `.rcf` to `new_key`."""
    pat_ov = re.compile(r'(Vehicles\\Textures\\CustomLiveries\\Overrides\\)' + re.escape(orig_folder_name) + r'\\([^"]*)', re.I)
    out = pat_ov.sub(lambda m: f'{m.group(1)}{new_key}\\{new_key}.xml', rcf_text)
    pat_tex = re.compile(r'(vehicles\\textures\\)' + re.escape(orig_folder_name) + r'\\', re.I)
    out = pat_tex.sub(lambda m: f'{m.group(1)}{new_key}\\', out)
    return out


def _extract_vanilla_previews(
    src_root: Path,
    orig_keys: list[str],
    new_key: str,
    created_files: list[Path],
    created_dirs: list[Path],
) -> int:
    """Extract vanilla menu thumbnails from loose GUI or `GUIVEHICLEIMAGES.bff` into `GUI/VehicleImages/vehicleimages_<new_key>`."""
    dst_vi = src_root / "GUI" / "VehicleImages" / f"vehicleimages_{new_key}"
    seen_out: dict[str, bytes] = {}
    key_cands = []
    for k in orig_keys:
        kl = (k or "").strip().lower()
        if kl and kl not in key_cands:
            key_cands.append(kl)

    # 1. Loose GUI folder first
    for kc in key_cands:
        loose_dir = find_ci(src_root, f"GUI/VehicleImages/vehicleimages_{kc}")
        if loose_dir and loose_dir.is_dir():
            for fp in sorted(loose_dir.glob("*.dds")):
                new_fn = re.sub(rf"^{re.escape(kc)}", new_key, fp.name, flags=re.I)
                seen_out.setdefault(new_fn.lower(), fp.read_bytes())

    # 2. GUIVEHICLEIMAGES.bff fallback
    vi_bff = find_ci(src_root, "Pakfiles/GUIVEHICLEIMAGES.bff")
    if vi_bff and vi_bff.is_file() and not seen_out:
        try:
            with paks.PakReader(vi_bff) as r:
                prefixes = [(f"gui\\vehicleimages\\vehicleimages_{kc}\\", kc) for kc in key_cands]
                for p in r.paths:
                    pl = p.lower()
                    for pref, kc in prefixes:
                        if pl.startswith(pref) and pl.endswith(".dds"):
                            fname = p[len(pref):].rsplit("\\", 1)[-1]
                            new_fn = re.sub(rf"^{re.escape(kc)}", new_key, fname, flags=re.I)
                            seen_out.setdefault(new_fn.lower(), r.read(p))
                            break
        except Exception:
            pass

    if not seen_out:
        return 0
    dst_vi.mkdir(parents=True, exist_ok=True)
    created_dirs.append(dst_vi)
    for fn, raw in seen_out.items():
        dst = dst_vi / fn
        dst.write_bytes(raw)
        created_files.append(dst)
    return len(seen_out)


def _uninstall_existing_clone(new_name: str, src_root: Path):
    mdir = (src_root / "UserData" / "Mods" / new_name).resolve()
    meta_p = mdir / "_kn5_clone.json"
    if not meta_p.is_file():
        return
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    for rel in meta.get("created_files", []):
        p = src_root / rel
        if p.is_file():
            p.unlink()
    for rel in meta.get("created_dirs", []):
        d = src_root / rel
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    if mdir.is_dir():
        shutil.rmtree(mdir, ignore_errors=True)


def clone_vanilla_car(
    mod_dir,
    vanilla_car_name: str,
    *,
    clone_name: str = "",
    clone_display: str = "",
    clone_class: str = "",
    keep_exhaust: bool = True,
    log=print,
) -> dict:
    """Clone a vanilla AMS 2 car into a standalone, editable MOD without replacing its 3D model, textures, or physics."""
    src_root = Path(mod_dir).resolve() if mod_dir else game.find_game()
    if not src_root or not is_ams2_game_root(src_root):
        raise ValueError("Seleccioná una instalación válida de Automobilista 2 para clonar vehículos vanilla.")

    car_info = inspect_vanilla_car(src_root, vanilla_car_name)
    car = car_info["vanilla_car"]
    orig_key = car_info["name"].lower()
    orig_folder = car_info["vanilla_folder"].lower()   # e.g. vehicles\arc_camaro
    orig_folder_name = orig_folder.rsplit("\\", 1)[-1]
    phys = (car_info.get("physics_model") or car.get("physics") or car["name"]).lower()

    raw_name = (clone_name or f"{car_info['name']}_mod").strip()
    new_name = re.sub(r"[^A-Za-z0-9_]+", "_", raw_name).strip("_")[:38]
    if not new_name or not new_name[0].isalpha():
        new_name = "mod_" + new_name
    new_key = new_name.lower()
    new_display = (clone_display or f"{car_info['display']} (Mod)").strip()

    if new_key in (orig_key, orig_folder_name.lower()):
        raise ValueError("El nombre interno del clon debe ser distinto al del vehículo vanilla original.")

    veh_root = src_root / "Vehicles"
    new_car_dir = veh_root / new_key
    new_tex_dir = veh_root / "Textures" / new_key
    new_umod_dir = src_root / "UserData" / "Mods" / new_name

    if new_car_dir.exists() and not (new_umod_dir / "_kn5_clone.json").is_file():
        raise ValueError(f"Ya existe una carpeta '{new_car_dir.name}' en Vehicles\\. Elegí otro nombre interno.")
    if new_umod_dir.exists() and not (new_umod_dir / "_kn5_clone.json").is_file():
        raise ValueError(f"Ya existe un mod '{new_name}' en UserData\\Mods\\. Elegí otro nombre interno.")
    if (new_umod_dir / "_kn5_clone.json").is_file():
        log(f"limpiando clon previo '{new_name}' antes de regenerar...")
        _uninstall_existing_clone(new_name, src_root)

    log(f"clonando vehículo vanilla '{car_info['display']}' -> mod independiente '{new_display}' ({new_name})...")

    created_files: list[Path] = []
    created_dirs: list[Path] = [new_car_dir, new_tex_dir]
    anims_dir = new_car_dir / "anims"
    new_car_dir.mkdir(parents=True, exist_ok=True)
    new_tex_dir.mkdir(parents=True, exist_ok=True)
    anims_dir.mkdir(parents=True, exist_ok=True)

    # 1. Read vanilla paks & extract loose editable files (keeping original vanilla .bff untouched)
    pak_entries_by_lower: dict[str, bytes] = {}
    vhf_raw_by_lower: dict[str, bytes] = {}
    rcf_raw_by_lower: dict[str, bytes] = {}
    pak_physics_by_lower: dict[str, bytes] = {}
    driver_bab_bytes = b""
    meb_count = 0
    bmt_count = 0
    dds_count = 0

    folder_pref = orig_folder + "\\"
    tex_pref = f"vehicles\\textures\\{orig_folder_name}\\"

    def _scan_pak(pak_rel_name: str):
        nonlocal driver_bab_bytes, meb_count, bmt_count, dds_count
        p_path = find_ci(src_root, f"Pakfiles/Vehicles/{pak_rel_name}")
        if not p_path or not p_path.is_file():
            return
        with paks.PakReader(p_path) as pk:
            for entry_path in pk.paths:
                nl = entry_path.lower()
                if nl.startswith(folder_pref + "anims\\"):
                    rel_sub = entry_path[len(folder_pref + "anims\\"):].replace("\\", "/")
                    if not rel_sub:
                        continue
                    data = pk.read(entry_path)
                    dst = anims_dir / rel_sub
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(data)
                    created_files.append(dst)
                    if orig_key in dst.name.lower():
                        ren = dst.with_name(re.sub(re.escape(orig_key), new_key, dst.name, flags=re.I))
                        if ren != dst:
                            ren.write_bytes(data)
                            created_files.append(ren)
                elif nl.startswith(folder_pref):
                    fname = entry_path[len(folder_pref):]
                    if "\\" in fname:
                        # Subfolder inside vehicles\<car>\
                        sub_dst = new_car_dir.joinpath(*fname.split("\\"))
                        sub_dst.parent.mkdir(parents=True, exist_ok=True)
                        sub_dst.write_bytes(pk.read(entry_path))
                        created_files.append(sub_dst)
                        continue
                    low_f = fname.lower()
                    if low_f.endswith(".vhf"):
                        vhf_raw_by_lower.setdefault(low_f, pk.read(entry_path))
                    elif low_f.endswith(".vhf.bml"):
                        continue  # Omit binary .vhf.bml so loose text .vhf edits always apply immediately
                    elif low_f.endswith(".rcf"):
                        rcf_raw_by_lower.setdefault(low_f, pk.read(entry_path))
                    elif low_f.endswith(".csdbin"):
                        dst = new_car_dir / f"{new_key}.csdbin"
                        dst.write_bytes(pk.read(entry_path))
                        created_files.append(dst)
                    elif low_f.endswith("_ambsh.dds") or low_f == (car_info.get("shadow_tex") or "").lower():
                        dst = new_car_dir / f"{new_name}_ambsh.dds"
                        dst.write_bytes(pk.read(entry_path))
                        created_files.append(dst)
                    elif low_f.endswith(".crd") or low_f.endswith("_cockpit.bin"):
                        continue  # Rebuilt explicitly for the cloned identity below
                    else:
                        if low_f not in pak_entries_by_lower:
                            data = pk.read(entry_path)
                            pak_entries_by_lower[low_f] = data
                            dst = new_car_dir / fname
                            dst.write_bytes(data)
                            created_files.append(dst)
                            if low_f.endswith(".meb"):
                                meb_count += 1
                            elif low_f.endswith((".bmt", ".mtx")):
                                bmt_count += 1
                elif nl.startswith(tex_pref):
                    rel_tex = entry_path[len(tex_pref):].replace("\\", "/")
                    if not rel_tex:
                        continue
                    tdst = new_tex_dir / rel_tex
                    if not tdst.exists():
                        tdst.parent.mkdir(parents=True, exist_ok=True)
                        tdst.write_bytes(pk.read(entry_path))
                        created_files.append(tdst)
                        if rel_tex.lower().endswith(".dds"):
                            dds_count += 1
                elif nl.startswith("vehicles\\physics\\"):
                    pak_physics_by_lower.setdefault(nl, pk.read(entry_path))
                elif nl.startswith("animation\\driver\\") and nl.endswith(".bab"):
                    if not driver_bab_bytes or (car_info.get("driver_char") or "").lower() in nl:
                        driver_bab_bytes = pk.read(entry_path)

    _scan_pak(car["pak"])
    if car.get("cockpit"):
        _scan_pak(car["cockpit"])
    if car.get("livery"):
        _scan_pak(car["livery"])

    # 2. Extract global HRDFPERSISTENT.bff entries (cockpit bins, cameras, pit/motec bins, configanim)
    orig_cbin_bytes = b""
    orig_imsa_cbin_bytes = b""
    hrdf_path = find_ci(src_root, "Pakfiles/HRDFPERSISTENT.bff")
    cbin_target = (car_info.get("cockpit_bin_name") or "").lower()
    imsa_target = (car_info.get("imsa_cockpit_bin_name") or "").lower()
    if hrdf_path and hrdf_path.is_file():
        with paks.PakReader(hrdf_path) as hrdf:
            for n in hrdf.paths:
                nl = n.lower()
                if not nl.startswith(folder_pref):
                    continue
                fname = nl.rsplit("\\", 1)[-1]
                if fname == cbin_target or (not cbin_target and not orig_cbin_bytes and fname.endswith("cockpit.bin")):
                    orig_cbin_bytes = hrdf.read(n)
                elif imsa_target and imsa_target != cbin_target and fname == imsa_target:
                    orig_imsa_cbin_bytes = hrdf.read(n)
                elif nl.startswith(folder_pref + "anims\\"):
                    rel_sub = n[len(folder_pref + "anims\\"):].replace("\\", "/")
                    if rel_sub:
                        dst = anims_dir / rel_sub
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(hrdf.read(n))
                        created_files.append(dst)
                elif fname in ("motecdisplay.bin", "pitcontroller.bin"):
                    dst = new_car_dir / fname
                    dst.write_bytes(hrdf.read(n))
                    created_files.append(dst)
                elif fname.endswith((".cdp", ".cdv", ".cgp", ".vdp")):
                    ext = Path(fname).suffix
                    dst = new_car_dir / f"{new_key}{ext}"
                    dst.write_bytes(hrdf.read(n))
                    created_files.append(dst)

    # 3. Retarget cockpit property binaries + rewrite exterior & cockpit VHF files
    new_cbin_name = ""
    new_imsa_cbin_name = ""
    orig_cpit_vhf_name = car_info["cockpit_vhf_name"]
    new_cpit_vhf_name = f"{new_name}_Cockpit.vhf"
    if orig_cbin_bytes:
        try:
            detected_cv = cockpit_mod.parse(orig_cbin_bytes).get_string(cockpit_mod.F_COCKPIT_VHF)
            if detected_cv:
                orig_cpit_vhf_name = detected_cv
        except Exception:
            pass
        new_cbin_name = f"{new_name}_Cockpit.bin"
        retargeted_cbin = cockpit_mod.retarget_cockpit_bin(
            orig_cbin_bytes, orig_key, new_key, new_name,
            resource_path=f"vehicles\\{new_key}\\{new_cbin_name.lower()}",
            vhf_name=new_cpit_vhf_name,
            ensure_seat_limits=True,
        )
        cbin_dst = new_car_dir / new_cbin_name
        cbin_dst.write_bytes(retargeted_cbin)
        created_files.append(cbin_dst)

    if orig_imsa_cbin_bytes:
        imsa_vhf_name = f"{new_name}_Cockpit_IMSA.vhf"
        try:
            orig_imsa_vhf = cockpit_mod.parse(orig_imsa_cbin_bytes).get_string(cockpit_mod.F_COCKPIT_VHF) or ""
        except Exception:
            orig_imsa_vhf = ""
        if orig_imsa_vhf and orig_imsa_vhf.lower() == orig_cpit_vhf_name.lower():
            imsa_vhf_name = new_cpit_vhf_name
        elif orig_imsa_vhf and orig_imsa_vhf.lower() in vhf_raw_by_lower:
            imsa_txt = vhf_raw_by_lower[orig_imsa_vhf.lower()].decode("utf-8", "replace")
            imsa_dst = new_car_dir / imsa_vhf_name
            imsa_dst.write_text(_rewrite_vhf_for_clone(imsa_txt, orig_folder_name, new_key, orig_key, new_name), encoding="utf-8")
            created_files.append(imsa_dst)
        new_imsa_cbin_name = f"{new_name}_Cockpit_IMSA.bin"
        imsa_cbin_bytes = cockpit_mod.retarget_cockpit_bin(
            orig_imsa_cbin_bytes, orig_key, new_key, new_name,
            resource_path=f"vehicles\\{new_key}\\{new_imsa_cbin_name.lower()}",
            vhf_name=imsa_vhf_name,
            ensure_seat_limits=True,
        )
        (new_car_dir / new_imsa_cbin_name).write_bytes(imsa_cbin_bytes)
        created_files.append(new_car_dir / new_imsa_cbin_name)

    ext_vhf_key = (car_info.get("render_model") or f"{orig_key}.vhf").lower()
    ext_raw = vhf_raw_by_lower.get(ext_vhf_key) or next(
        (v for k, v in vhf_raw_by_lower.items() if "_cockpit" not in k), b"",
    )
    if ext_raw:
        ext_txt = _rewrite_vhf_for_clone(ext_raw.decode("utf-8", "replace"), orig_folder_name, new_key, orig_key, new_name)
        ext_vhf_dst = new_car_dir / f"{new_name}.vhf"
        ext_vhf_dst.write_text(ext_txt, encoding="utf-8")
        created_files.append(ext_vhf_dst)

    cpit_raw = vhf_raw_by_lower.get(orig_cpit_vhf_name.lower()) or next(
        (v for k, v in vhf_raw_by_lower.items() if "_cockpit" in k), b"",
    )
    if cpit_raw:
        cp_txt = _rewrite_vhf_for_clone(cpit_raw.decode("utf-8", "replace"), orig_folder_name, new_key, orig_key, new_name)
        cp_vhf_dst = new_car_dir / new_cpit_vhf_name
        cp_vhf_dst.write_text(cp_txt, encoding="utf-8")
        created_files.append(cp_vhf_dst)

    # 4. Write loose .rcf / _hr.rcf + CustomLiveries Overrides XML
    hr_rcf_raw = next((v for k, v in rcf_raw_by_lower.items() if k.endswith("_hr.rcf")), b"")
    main_rcf_raw = next((v for k, v in rcf_raw_by_lower.items() if not k.endswith("_hr.rcf")), b"") or hr_rcf_raw
    if main_rcf_raw:
        rcf_txt = _rewrite_rcf_for_clone(main_rcf_raw.decode("utf-8", "replace"), orig_folder_name, new_key)
        rcf_dst = new_car_dir / f"{new_key}.rcf"
        rcf_dst.write_text(rcf_txt, encoding="utf-8")
        created_files.append(rcf_dst)
        hr_src = hr_rcf_raw or main_rcf_raw
        hr_txt = _rewrite_rcf_for_clone(hr_src.decode("utf-8", "replace"), orig_folder_name, new_key)
        hr_dst = new_car_dir / f"{new_key}_hr.rcf"
        hr_dst.write_text(hr_txt, encoding="utf-8")
        created_files.append(hr_dst)

    ov_dst = src_root / "Vehicles" / "Textures" / "CustomLiveries" / "Overrides" / new_key / f"{new_key}.xml"
    ov_dst.parent.mkdir(parents=True, exist_ok=True)
    ov_dst.write_text(liveries_mod.build_overrides_xml(new_key, []), encoding="utf-8")
    created_dirs.append(ov_dst.parent)
    created_files.append(ov_dst)

    # 5. Extract & clone independent physics files (Vehicles/physics/...) + driveline.rg
    phys_root = veh_root / "physics"
    orig_vdfm_bytes = pak_physics_by_lower.get(f"vehicles\\physics\\vehicles\\{phys}.vdfm", b"")
    orig_mrdf_bytes = pak_physics_by_lower.get(f"vehicles\\physics\\statistics\\{phys}.mrdf", b"")
    dl_src = ""
    phys_files_count = 0

    phys_pak = find_ci(src_root, "Pakfiles/PHYSICSPERSISTENT.bff")
    if phys_pak and phys_pak.is_file():
        with paks.PakReader(phys_pak) as pp:
            p_by_lower = {n.lower(): n for n in pp.paths}
            if not orig_vdfm_bytes and f"vehicles\\physics\\vehicles\\{phys}.vdfm" in p_by_lower:
                orig_vdfm_bytes = pp.read(p_by_lower[f"vehicles\\physics\\vehicles\\{phys}.vdfm"])
            if not orig_mrdf_bytes and f"vehicles\\physics\\statistics\\{phys}.mrdf" in p_by_lower:
                orig_mrdf_bytes = pp.read(p_by_lower[f"vehicles\\physics\\statistics\\{phys}.mrdf"])
            for pak_p in pp.paths:
                pl = pak_p.lower()
                if pl.startswith("vehicles\\physics\\"):
                    pak_physics_by_lower.setdefault(pl, pp.read(pak_p))
            if "vehicles\\physics\\driveline\\driveline.rg" in p_by_lower:
                rg_text = pp.read(p_by_lower["vehicles\\physics\\driveline\\driveline.rg"]).decode("latin-1", "replace")
                try:
                    dl_src = donor_mod._find_driveline_record(rg_text, car, orig_vdfm_bytes or None, log=log)
                except KeyError:
                    dl_src = ""

    if orig_vdfm_bytes:
        renames = {}
        try:
            vf_fields = buildphys.vdfm_fields(orig_vdfm_bytes)
        except Exception:
            vf_fields = {}
        ch_base = (vf_fields.get(buildphys.VDFM_CHASSIS) or phys).lower()
        su_base = (vf_fields.get(buildphys.VDFM_SUSPENSION) or phys).lower()
        en_base = (vf_fields.get(buildphys.VDFM_ENGINE) or phys).lower()
        gb_base = (vf_fields.get(buildphys.VDFM_GEARBOX) or phys).lower()
        co_base = (vf_fields.get(buildphys.VDFM_COLLISION) or phys).lower()

        for field_off, sub_dir, ext, src_stem in (
            (buildphys.VDFM_CHASSIS, "chassis", ".cdfbin", ch_base),
            (buildphys.VDFM_SUSPENSION, "suspension", ".sdfbin", su_base),
            (buildphys.VDFM_ENGINE, "engines", ".edfbin", en_base),
            (buildphys.VDFM_GEARBOX, "gearbox", ".gdfbin", gb_base),
        ):
            raw_b = pak_physics_by_lower.get(f"vehicles\\physics\\{sub_dir}\\{src_stem}{ext}")
            if raw_b:
                dst_p = phys_root / sub_dir / f"{new_key}{ext}"
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                dst_p.write_bytes(raw_b)
                created_files.append(dst_p)
                renames[field_off] = new_key
                phys_files_count += 1

        col_copied = False
        for c_ext in (".xml", ".joi.xml", ".sys.xml"):
            raw_c = pak_physics_by_lower.get(f"vehicles\\physics\\collision\\{co_base}{c_ext}")
            if raw_c:
                dst_c = phys_root / "collision" / f"{new_key}{c_ext}"
                dst_c.parent.mkdir(parents=True, exist_ok=True)
                dst_c.write_bytes(buildphys.retarget_collision(raw_c, co_base, new_key))
                created_files.append(dst_c)
                phys_files_count += 1
                col_copied = True
        if col_copied:
            renames[buildphys.VDFM_COLLISION] = new_key

        new_vb = buildphys.write_vdfm_in_place(orig_vdfm_bytes, renames)
        dst_vdfm = phys_root / "vehicles" / f"{new_key}.vdfm"
        dst_vdfm.parent.mkdir(parents=True, exist_ok=True)
        dst_vdfm.write_bytes(new_vb)
        created_files.append(dst_vdfm)
        phys_files_count += 1

    if orig_mrdf_bytes:
        dst_mrdf = phys_root / "statistics" / f"{new_key}.mrdf"
        dst_mrdf.parent.mkdir(parents=True, exist_ok=True)
        dst_mrdf.write_bytes(orig_mrdf_bytes)
        created_files.append(dst_mrdf)
        phys_files_count += 1

    # 6. Copy driver skeleton animation if available cleanly
    driver_char_out = ""
    if driver_bab_bytes:
        drv_dir = src_root / "Animation" / "Driver" / new_key
        drv_dir.mkdir(parents=True, exist_ok=True)
        created_dirs.append(drv_dir)
        drv_dst = drv_dir / f"{new_key}.bab"
        drv_dst.write_bytes(driver_bab_bytes)
        created_files.append(drv_dst)
        driver_char_out = new_key

    # 7. Copy Pakfiles/Vehicles/<orig>*.bff -> <new_name>*.bff for shared material/data resolution
    paks_veh = find_ci(src_root, "Pakfiles/Vehicles")
    if paks_veh and paks_veh.is_dir():
        for suf in ("", "_Cockpit", "_Livery"):
            src_bff = find_ci(paks_veh, f"{car_info['name']}{suf}.bff") or find_ci(paks_veh, f"{car_info['car_folder']}{suf}.bff")
            if src_bff and src_bff.is_file():
                dst_bff = paks_veh / f"{new_name}{suf}.bff"
                shutil.copy2(src_bff, dst_bff)
                created_files.append(dst_bff)
                log(f"pak base clonado: Pakfiles\\Vehicles\\{dst_bff.name}")

    # 8. Extract vanilla menu previews into GUI/VehicleImages/vehicleimages_<new_key>
    preview_count = _extract_vanilla_previews(
        src_root, [orig_key, orig_folder_name], new_key, created_files, created_dirs,
    )

    # 9. Build <new_key>.crd and register UserData/Mods/<new_name>/
    xlastid = next_free_xlastid(src_root)
    new_crd_txt = build_clone_crd(
        car_info["vanilla_crd_txt"],
        new_name,
        new_display,
        new_key,
        new_cbin_name,
        xlastid,
        new_class=(clone_class or "").strip(),
        driver_char=driver_char_out,
        imsa_cockpit_bin_name=new_imsa_cbin_name,
        keep_exhaust=keep_exhaust,
    )
    new_crd_path = new_car_dir / f"{new_key}.crd"
    new_crd_path.write_text(new_crd_txt, encoding="utf-8")
    created_files.append(new_crd_path)

    crd_issues: list[str] = []
    if new_cbin_name and (new_car_dir / new_cbin_name).is_file():
        crd_issues = crd_mod.validate_crd_cockpit_link(
            new_crd_txt, (new_car_dir / new_cbin_name).read_bytes(), new_key,
        )
        if crd_issues:
            log(f"aviso validación .crd/cockpit: {', '.join(crd_issues)}")

    new_umod_dir.mkdir(parents=True, exist_ok=True)
    (new_umod_dir / f"{new_name}.xml").write_text(
        crd_mod.MOD_XML.format(name=new_name, display=new_display.replace("&", "&amp;").replace('"', "&quot;")),
        encoding="utf-8",
    )
    (new_umod_dir / "vehiclelist.lst").write_text(f"vehicles\\{new_key}\\{new_key}.crd\n", encoding="utf-8")

    if not dl_src:
        dl_src = (
            "RECORD RWD_VANILLA_CLONE l_driveline\n"
            f'\tname "{orig_key.upper()}"\n'
            "\tcontents RWD_MODERN_SEQUENTIAL_2_FLEX_v3\n"
            "\tdl:minhz\t3000\n"
        )
    dl_new = re.sub(r"^RECORD\s+\S+", f"RECORD {new_key.upper()}_DRIVELINE_01", dl_src, count=1, flags=re.M)
    dl_new = re.sub(r'(^\s*name\s+)"[^"]*"', rf'\1"{new_key.upper()}"', dl_new, count=1, flags=re.M | re.I)
    (new_umod_dir / "driveline.rg").write_text(dl_new, encoding="latin-1")

    clone_manifest = {
        "clone_kind": "vanilla",
        "mod_name": new_name,
        "display_name": new_display,
        "source_car": car_info["display"],
        "source_vanilla": car_info["name"],
        "created_files": [rel_posix(p, src_root) for p in created_files],
        "created_dirs": [rel_posix(d, src_root) for d in created_dirs],
    }
    (new_umod_dir / "_kn5_clone.json").write_text(json.dumps(clone_manifest, indent=1), encoding="utf-8")

    report = {
        "mode": "clone_vanilla",
        "clone_kind": "vanilla",
        "source_car": car_info["display"],
        "source_vanilla": car_info["name"],
        "target_car": new_display,
        "clone_name": new_name,
        "target_crd": rel_posix(new_crd_path, src_root),
        "out_dir": str(new_car_dir),
        "user_mod_dir": str(new_umod_dir),
        "vhf_written": rel_posix(new_car_dir / f"{new_name}.vhf", src_root) if ext_raw else "",
        "cockpit_vhf_written": rel_posix(new_car_dir / new_cpit_vhf_name, src_root) if cpit_raw else "",
        "meb_count": meb_count,
        "bmt_count": bmt_count,
        "dds_count": dds_count,
        "preview_count": preview_count,
        "physics_files": phys_files_count,
        "crd_validation": crd_issues,
        "warnings": [f"crd_cockpit: {iss}" for iss in crd_issues],
    }
    (new_car_dir / "vanilla_clone_report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    log(
        f"¡Listo! Vehículo vanilla '{car_info['display']}' clonado como mod independiente '{new_display}' "
        f"({meb_count} .meb, {bmt_count} .bmt, {dds_count} .dds, {phys_files_count} físicas, {preview_count} previews) -> UserData\\Mods\\{new_name}"
    )
    return report
