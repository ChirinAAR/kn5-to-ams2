"""What the UI and CLI can do. Each job function takes a `log` callable and returns a JSON-able result."""
import json, os, subprocess
from pathlib import Path

from . import art, build, doctor, donor, game, install, project as project_mod, sound, testing


def _game():
    g = game.find_game()
    if not g:
        raise FileNotFoundError("Automobilista 2 not found: set the game folder in Setup")
    return g


def state(projects_root, projects):
    g = game.find_game()
    b = game.find_blender()
    return {
        "game": str(g) if g else None, "blender": str(b) if b else None,
        "steam_appid": testing.steam_appid(g) if g else False,
        "projects_root": str(projects_root), "projects": projects,
        "installed": install.installed(), "data_dir": str(game.DATA_DIR),
        "vgmstream": str(sound.find_vgmstream() or "") or None,
    }


def save_settings(body):
    cfg = game.load_config()
    for k in ("game", "blender", "projects", "vgmstream"):
        if body.get(k):
            cfg[k] = body[k]
    game.save_config(cfg)
    if "steam_appid" in body and game.find_game():
        testing.steam_appid(game.find_game(), bool(body["steam_appid"]))
    return {"ok": True}


def donors(refresh=False):
    cars = game.list_cars(_game(), refresh=refresh)
    groups_file = game.DATA_DIR / "driveline_groups.json"
    if refresh or not groups_file.exists():
        from . import paks
        with paks.PakReader(Path(_game()) / "Pakfiles" / "PHYSICSPERSISTENT.bff") as r:
            groups_file.write_text(json.dumps(donor.driveline_groups(r.read(donor.DRIVELINE).decode("latin-1"))), encoding="utf-8")
    groups = json.loads(groups_file.read_text(encoding="utf-8"))
    return {"cars": cars, "classes": game.car_classes(cars), "drivelines": groups}


def _files(d, pattern):
    return sorted(str(p) for p in Path(d).glob(pattern)) if Path(d).exists() else []


def project_info(path):
    pr = project_mod.Project(path)
    blend = pr.root / pr.cfg["model"]["blend"]
    tests = pr.build_dir / "tests"
    info = {
        "path": str(pr.root), "cfg": pr.cfg, "errors": pr.validate(),
        "donor_unpacked": (pr.donor_dir / "donor.json").exists(),
        "donor": donor.info(pr) if (pr.donor_dir / "donor.json").exists() else None,
        "donor_blend": _files(pr.model_dir, "donor_*.blend"),
        "car_blend": str(blend) if blend.exists() else None,
        "meshes_built": (pr.build_dir / "meshes" / "pak_manifest.json").exists(),
        "kn5_built": (pr.build_dir / "meshes" / "kn5_extras.json").exists(),
        "kn5_extras": json.loads((pr.build_dir / "meshes" / "kn5_extras.json").read_text(encoding="utf-8"))
                      if (pr.build_dir / "meshes" / "kn5_extras.json").exists() else None,
        "built": (pr.build_dir / "build.json").exists(),
        "build": json.loads((pr.build_dir / "build.json").read_text()) if (pr.build_dir / "build.json").exists() else None,
        "previews": _files(pr.art_dir, "preview_*.png"),
        "art_sources": _files(pr.art_dir, "*.png"),
        "liveries": art.colours(pr) if (pr.donor_dir / "donor.json").exists() else {},
        "test_results": [json.loads(Path(f).read_text()) for f in _files(tests, "*.json")][-5:],
        "shots": _files(tests, "*.png")[-6:],
        "installed": any(r["name"] == pr.name for r in install.installed()),
        "share_zip": str(pr.build_dir / "share" / f"{pr.name}.zip") if (pr.build_dir / "share" / f"{pr.name}.zip").exists() else None,
    }
    return info


def save_project(path, cfg):
    pr = project_mod.Project(path)
    pr.cfg = project_mod._merge(project_mod.DEFAULTS, cfg)
    pr.save()
    return {"ok": True, "errors": pr.validate()}


def physics_fields(path):
    """Physics page: every donor physics field with the built value and the project's override."""
    from . import buildphys
    pr = project_mod.Project(path)
    if not (pr.donor_dir / "donor.json").exists():
        return {"rows": [], "error": "Donor not unpacked yet."}
    try:
        curves = buildphys.physics_curves(pr)
    except Exception as e:      # the field table still works without the curve editors
        curves = {"error": str(e)}
    return {"rows": buildphys.physics_table(pr), "built": (pr.build_dir / "install").exists(), "curves": curves}


def sound_kits(refresh=False):
    return {"kits": sound.kits(_game(), refresh=refresh)}


def sound_info(path):
    """Sound page: the kit, its extracted samples (sound/kit.json) and which ones have a replacement."""
    pr = project_mod.Project(path)
    info = sound.kit_info(pr)
    reps = sound.replacements(pr)
    root = sound.sound_dir(pr)
    if info:
        for short, b in info["banks"].items():
            for r in b["samples"]:
                o = root / "original" / short / r["file"]
                r["original"] = str(o) if o.exists() else None
                hit = reps.get(short, {}).get(r["name"])
                r["replacement"] = str(hit[1]) if hit else None
    return {"kit": sound.kit_name(pr), "extracted": info, "stale": bool(info) and info["kit"].lower() != sound.kit_name(pr).lower(),
            "dir": str(root), "replaced": sum(len(v) for v in reps.values()), "vgmstream": bool(sound.find_vgmstream())}


def remove_replacement(path, bank, file):
    pr = project_mod.Project(path)
    folder = (sound.sound_dir(pr) / "replace" / Path(bank).name).resolve()
    f = (folder / Path(file).name).resolve()
    if f.parent == folder and f.suffix.lower() == ".wav" and f.exists():
        f.unlink()
    return {"ok": True}


def inspect_kn5(kn5_path, ac_dir=None):
    from .kn5 import kn5_read
    return kn5_read.inspect_kn5(kn5_path, ac_dir=ac_dir or None)


def inspect_mod(mod_dir):
    from .kn5 import mod_swap
    return mod_swap.inspect_mod(mod_dir)


def installed_mods():
    from .kn5 import mod_swap
    return mod_swap.list_installed_mods()


def restore_mod(root_dir, car_dir_rel):
    from .kn5 import mod_swap
    return mod_swap.restore_mod_3d(root_dir, car_dir_rel)


def uninstall_mod_clone(mod_name):
    from .kn5 import mod_swap
    return mod_swap.uninstall_clone(mod_name)


def export_clone_zip(mod_name, out_zip_path=None):
    from .kn5 import mod_swap
    return mod_swap.export_clone_zip(mod_name, out_zip_path=out_zip_path, gamedir=_game())


def car_shaders(root_dir, car_dir_rel):
    from .kn5 import mod_swap
    return mod_swap.list_car_shaders(root_dir or _game(), car_dir_rel)


def save_car_shaders(root_dir, car_dir_rel, updates):
    from .kn5 import mod_swap
    return mod_swap.update_car_shaders(root_dir or _game(), car_dir_rel, updates)


def apply_kn5_specs(project_path, kn5_path, ac_dir=None):
    from .kn5 import ac_data, kn5_build, kn5_classify, kn5_read
    pr = project_mod.Project(project_path)
    kf = kn5_read.parse_kn5(kn5_path)
    acd = ac_data.load_ac_data(ac_dir or Path(kn5_path).parent)
    plan = kn5_classify.classify_kn5(kf, ac_data=acd)
    updated = kn5_build.apply_kn5_specs_to_project(pr, plan, log=lambda *a: None)
    return {"ok": True, "updated": updated, "cfg": pr.cfg}


def pick_path(kind="kn5", initial_dir=None, default_name=""):
    """Open a native OS file/folder picker in an isolated subprocess (safe from HTTP worker threads)."""
    import sys
    init = ""
    if initial_dir:
        p = Path(initial_dir)
        init = str(p if p.is_dir() else p.parent) if p.exists() else ""
    titles = {
        "kn5": "Seleccionar archivo .kn5 de Assetto Corsa",
        "save_zip": "Guardar paquete .zip para AMS2 Content Manager",
        "mod_dir": "Seleccionar carpeta del vehículo MOD de AMS 2",
        "shader_mod_dir": "Seleccionar carpeta del mod o vehículo (.mtx)",
        "out_dir": "Seleccionar carpeta de salida del MOD",
        "ac_dir": "Seleccionar carpeta del auto en Assetto Corsa (data/ y skins/)",
        "dir": "Seleccionar carpeta",
    }
    title = titles.get(kind, titles["dir"])
    mode = "save_zip" if kind == "save_zip" else ("file" if kind == "kn5" else "dir")
    code = (
        "import json, os, sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "if sys.platform == 'win32':\n"
        "    try:\n"
        "        import ctypes\n"
        "        ctypes.windll.shcore.SetProcessDpiAwareness(1)\n"
        "    except Exception:\n"
        "        pass\n"
        "mode, title, init, def_name = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "root.update()\n"
        "if mode == 'dir':\n"
        "    res = filedialog.askdirectory(parent=root, title=title, initialdir=init or None)\n"
        "elif mode == 'save_zip':\n"
        "    res = filedialog.asksaveasfilename(parent=root, title=title, initialdir=init or None, "
        "initialfile=def_name or None, defaultextension='.zip', filetypes=[('AMS2 Content Manager Zip', '*.zip'), ('All files', '*.*')])\n"
        "else:\n"
        "    res = filedialog.askopenfilename(parent=root, title=title, initialdir=init or None, "
        "filetypes=[('Assetto Corsa KN5', '*.kn5'), ('All files', '*.*')])\n"
        "root.destroy()\n"
        "print(json.dumps({'path': os.path.normpath(res) if res else ''}))\n"
    )
    kw = {"capture_output": True, "text": True, "timeout": 600}
    if game.WINDOWS and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    p = subprocess.run([sys.executable, "-c", code, mode, title, init, default_name or ""], **kw)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "Failed to open file dialog")
    lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else {"path": ""}


def open_path(path, with_app=None):
    p = Path(path)
    if with_app == "blender":
        subprocess.Popen([str(game.find_blender()), str(p)])
    else:
        folder = p if p.is_dir() else p.parent
        if game.WINDOWS:
            os.startfile(folder)
        else:
            subprocess.Popen(["open" if game.MACOS else "xdg-open", str(folder)])
    return {"ok": True}


def _bridge():
    from .mesh import blend_bridge
    return blend_bridge


def _mesh_files(pr):
    """{pak path: bytes} of every donor .meb (main + cockpit paks)."""
    info = donor.info(pr)
    out = {}
    from . import paks
    for kind in ("pak", "cockpit"):
        if info.get(kind):
            with paks.PakReader(pr.donor_dir / "paks" / info[kind]) as r:
                out.update({p: r.read(p) for p in r.paths if p.lower().endswith(".meb")})
    # [chassis] tyre_size: the .blend (and the fit tool's rim radius, rim_fit "tyre") see the resized tyres
    if info.get("physics_key"):
        from . import tyres
        vdfm_path = donor.file(pr, "vehicles\\physics\\vehicles\\" + info["physics_key"] + ".vdfm")
        if vdfm_path.exists():
            out, _ = tyres.resize_mesh_files(pr, out, vdfm_path.read_bytes())
    return out


def unpack_vehicle_files(target_path, out_dir=None):
    """Unpack one binary file or all supported OMVT binaries in a vehicle folder to readable text."""
    from . import omvt

    p = Path(target_path)
    if p.is_dir():
        return {"files": omvt.unpack_vehicle_dir(p, out_dir=out_dir)}
    out_p = omvt.unpack_file(p, dst=out_dir)
    return {"file": str(out_p)}


def pack_vehicle_files(target_path, out_dir=None, kind=None):
    """Pack one readable OMVT text file or all OMVT texts in a folder back into Madness binaries."""
    from . import omvt

    p = Path(target_path)
    if p.is_dir():
        return {"files": omvt.pack_vehicle_dir(p, out_dir=out_dir)}
    out_p = omvt.pack_file(p, dst=out_dir, kind=kind)
    return {"file": str(out_p)}


def job(action, body):
    """Return fn(log) for a background job."""
    path = body.get("path")

    if action == "omvt_unpack":
        return lambda log: unpack_vehicle_files(body["target_path"], out_dir=body.get("out_dir") or None)

    if action == "omvt_pack":
        return lambda log: pack_vehicle_files(
            body["target_path"], out_dir=body.get("out_dir") or None, kind=body.get("kind") or None,
        )

    if action == "clone_vanilla":
        def fn(log):
            from .kn5 import vanilla_clone
            return vanilla_clone.clone_vanilla_car(
                body.get("mod_dir") or _game(),
                body["vanilla_car"],
                clone_name=body.get("clone_name") or "",
                clone_display=body.get("clone_display") or "",
                clone_class=body.get("clone_class") or "",
                log=log,
            )
        return fn

    if action == "swap_mod_3d":
        def fn(log):
            from .kn5 import mod_swap
            return mod_swap.swap_mod_3d(
                body["mod_dir"],
                body["kn5"],
                out_dir=body.get("out_dir") or None,
                target_mode=body.get("target_mode") or "auto",
                car_crd_rel=body.get("car_crd_rel") or None,
                clone_name=body.get("clone_name") or "",
                clone_display=body.get("clone_display") or "",
                clone_class=body.get("clone_class") or "",
                ac_dir=body.get("ac_dir") or None,
                skin_dir=body.get("skin_dir") if "skin_dir" in body else "auto",
                import_all_skins=bool(body.get("import_all_skins", True)),
                skin_slots=body.get("skin_slots") or None,
                overrides=body.get("overrides") or None,
                hud_overrides=body.get("hud_overrides") or None,
                compressed_dds=bool(body.get("compressed_dds", True)),
                max_tex_dim=int(body.get("max_tex_dim", 2048)),
                bake_detail=bool(body.get("bake_detail", True)),
                keep_mod_tyres=bool(body.get("keep_mod_tyres", False)),
                align_wheels=bool(body.get("align_wheels", True)),
                align_cockpit_cam=bool(body.get("align_cockpit_cam", True)),
                generate_lods=bool(body.get("generate_lods", True)),
                log=log,
            )
        return fn

    if action == "new_project":
        def fn(log):
            root = Path(body.get("root") or "") / body["name"]
            if (root / "car.toml").exists():
                raise FileExistsError(f"a project already exists at {root}")
            pr = project_mod.new_project(root, body["name"], body["donor"], display_name=body.get("display_name", ""),
                                         manufacturer=body.get("manufacturer", ""), **{"class": body.get("cls") or "Street"})
            donor.unpack(pr, _game(), log)
            return {"path": str(pr.root)}
        return fn

    pr = project_mod.Project(path)

    def need_donor():
        if not (pr.donor_dir / "donor.json").exists():
            raise RuntimeError("donor not unpacked")

    if action == "unpack":
        return lambda log: donor.unpack(pr, _game(), log)
    if action == "export_blend":
        def fn(log):
            need_donor()
            from . import buildphys
            info = donor.info(pr)
            out = pr.model_dir / f"donor_{info['key']}.blend"
            log("exporting donor meshes to Blender (this takes a minute)...")
            res = _bridge().export_donor_blend(_mesh_files(pr), out, **_bridge_extras(pr))
            log(f"wrote {out}")
            return {"blend": str(out), "detail": res}
        return fn
    if action == "build_meshes":
        def fn(log):
            need_donor()
            blend = pr.root / pr.cfg["model"]["blend"]
            if not blend.exists():
                raise FileNotFoundError(f"save your model as {blend} first")
            log("building game meshes from", blend)
            manifest = _bridge().build_from_blend(blend, _mesh_files(pr), pr.build_dir / "meshes")
            (pr.build_dir / "meshes" / "pak_manifest.json").write_text(json.dumps(
                {p: str(Path(f).relative_to(pr.build_dir / "meshes")).replace("\\", "/") for p, f in manifest.items()}, indent=1))
            log(f"{len(manifest)} meshes")
            return {"meshes": len(manifest)}
        return fn
    if action == "import_kn5_direct":
        def fn(log):
            need_donor()
            from .kn5 import kn5_build
            kcfg = pr.cfg.get("kn5") or {}
            kn5_path = body.get("kn5") or kcfg.get("source")
            if not kn5_path:
                raise FileNotFoundError("choose a .kn5 file first")
            ac_dir = body.get("ac_dir") or kcfg.get("ac_dir") or None
            overrides = body.get("overrides") or kcfg.get("overrides") or None
            return kn5_build.build_for_project(
                pr, kn5_path, ac_dir=ac_dir, overrides=overrides,
                compressed_dds=bool(body.get("compressed_dds", kcfg.get("compressed_dds", True))),
                max_tex_dim=int(body.get("max_tex_dim", kcfg.get("max_tex_dim", 2048))),
                bake_detail=bool(body.get("bake_detail", kcfg.get("bake_detail", False))),
                apply_specs=bool(body.get("apply_specs", False)),
                log=log,
            )
        return fn
    if action == "import_kn5_blend":
        def fn(log):
            from .kn5 import kn5_to_blend
            kcfg = pr.cfg.get("kn5") or {}
            kn5_path = body.get("kn5") or kcfg.get("source")
            if not kn5_path:
                raise FileNotFoundError("choose a .kn5 file first")
            out_blend = pr.model_dir / f"{pr.key}_kn5_src.blend"
            return kn5_to_blend.export_kn5_to_blend(
                kn5_path, out_blend, ac_dir=body.get("ac_dir") or kcfg.get("ac_dir") or None,
                overrides=body.get("overrides") or kcfg.get("overrides") or None, log=log,
            )
        return fn
    if action == "sound_extract":
        return lambda log: {"banks": list(sound.extract(pr, _game(), log)["banks"])}
    if action == "sound_kits":
        return lambda log: {"kits": len(sound.kits(_game(), refresh=True, log=log))}
    if action == "render":
        return lambda log: {"dir": str(art.render(pr, log=log))}
    if action == "art":
        return lambda log: art.build(pr, _game(), log)
    if action == "build":
        return lambda log: build.build(pr, log)
    if action == "doctor":
        return lambda log: doctor.check(pr, _game())
    if action == "install":
        return lambda log: install.install(pr, _game(), log)
    if action == "share":
        def fn(log):
            from . import share
            return share.share(pr, game.find_game(), log)
        return fn
    if action == "uninstall":
        return lambda log: install.uninstall(pr.name, _game(), log)
    if action == "test":
        def fn(log):
            res = testing.track_run(_game(), pr.build_dir / "tests", f"run_{int(__import__('time').time())}",
                                    seconds=float(body.get("seconds", 120)), log=log,
                                    expect_car=pr.cfg["car"]["display_name"])
            (pr.build_dir / "tests" / f"{res['name']}.json").write_text(json.dumps(res, indent=1))
            return res
        return fn
    if action == "menu":
        def fn(log):
            res = testing.menu_check(_game(), pr.build_dir / "tests", f"menu_{int(__import__('time').time())}", log=log)
            return res
        return fn
    raise ValueError(f"unknown action {action}")


def _bridge_extras(pr):
    """Donor export extras: the vhf texts (main + cockpit) and the wheel centres of the NEW car's
    geometry (Specs wheelbase/track), so the .blend's WHEEL_* markers show where the wheels will be."""
    from . import buildphys, paks, physics as P
    info = donor.info(pr)
    texts = []
    for kind in ("pak", "cockpit"):
        if info.get(kind):
            with paks.PakReader(pr.donor_dir / "paks" / info[kind]) as r:
                texts += [r.read(f).decode("utf-8", "replace") for f in r.paths if f.lower().endswith(".vhf")]
    vdfm = donor.file(pr, f"vehicles\\physics\\vehicles\\{info['physics_key']}.vdfm").read_bytes()
    susp_name = buildphys.vdfm_fields(vdfm)[buildphys.VDFM_SUSPENSION]
    susp = P.Suspension(donor.file(pr, f"vehicles\\physics\\suspension\\{susp_name}.sdfbin").read_bytes())
    before = susp.wheel_centres()
    target = buildphys.geometry_targets(pr, susp)
    if target:
        susp.set_geometry(*target)
    # markers in the visual (vhf) frame: the donor's hubs moved by the geometry change, which is exactly
    # where build.vhf_move_wheels puts the wheels (some donors' physics frame is offset, e.g. Camaro SS)
    wheels = _bridge().visual_wheel_centres(texts, before, susp.wheel_centres())
    return {"vhf_text": texts, "wheel_centres": wheels, "donor_name": info["display"]}
