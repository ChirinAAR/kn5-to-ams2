"""Standalone CLI for Assetto Corsa `.kn5` -> Automobilista 2 direct conversion.

Usage:
  python -m ams2kit.kn5 inspect <file.kn5> [--ac-dir <dir>]
  python -m ams2kit.kn5 convert <file.kn5> <out_dir> [--name <car_key>] [--ac-dir <dir>] [--uncompressed] [--no-lods] [--encrypt-pos]
  python -m ams2kit.kn5 import  <ams2kit_project_dir> <file.kn5> [--ac-dir <dir>] [--apply-specs]
"""
import argparse
import json
import sys

from . import kn5_build, kn5_read, mod_swap


def _load_hud_overrides(raw_val):
    if not raw_val:
        return None
    from pathlib import Path
    p = Path(raw_val)
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(raw_val)


def main(argv=None):
    p = argparse.ArgumentParser(prog="kn5_to_ams2", description="Direct Assetto Corsa .kn5 -> Automobilista 2 Mod 3D Swapper (no Blender required)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_swap = sub.add_parser("swap", help="Swap the 3D model of an existing AMS 2 mod folder with a .kn5")
    p_swap.add_argument("mod_dir", help="Path to source AMS 2 vehicle mod folder (must not be vanilla game)")
    p_swap.add_argument("kn5", help="Path to .kn5 file")
    p_swap.add_argument("--out", default=None, help="Output folder for cloned mod (default: <mod_dir>_<kn5>)")
    p_swap.add_argument("--car", default=None, help="Relative .crd path inside mod (for multi-car packs)")
    p_swap.add_argument("--ac-dir", default=None, help="Optional AC car folder (data/ and skins/)")
    p_swap.add_argument("--skin", default="auto", help="AC skin folder path, 'auto', or '' for embedded textures only")
    p_swap.add_argument("--max-tex", type=int, default=2048, help="Max DDS texture dimension (default 2048, 0 = unlimited)")
    p_swap.add_argument("--no-align-wheels", action="store_true", help="Do not adjust wheel positions in .sdfbin/.vdfm")
    p_swap.add_argument("--kn5-tyres", action="store_true", help="Use KN5 tyre meshes instead of keeping mod's skinned tyres")
    p_swap.add_argument("--no-lods", action="store_true", help="Skip LODB/LODC generation")
    p_swap.add_argument("--hud-overrides", default=None, help="JSON string or path mapping display/mirror node names to MOTEC|MIRROR_L|MIRROR_C|MIRROR_R|STATIC")

    p_ins = sub.add_parser("inspect", help="Inspect a .kn5 file (encryption, nodes, shaders, dimensions, light classification)")
    p_ins.add_argument("kn5", help="Path to .kn5 file")
    p_ins.add_argument("--ac-dir", default=None, help="Optional AC car folder containing data/*.ini")

    p_conv = sub.add_parser("convert", help="Convert .kn5 directly to a standalone AMS 2 loose mod folder (zero donor, zero Blender)")
    p_conv.add_argument("kn5", help="Path to .kn5 file")
    p_conv.add_argument("out_dir", help="Output directory")
    p_conv.add_argument("--name", default=None, help="Internal AMS 2 car key (default: .kn5 stem)")
    p_conv.add_argument("--ac-dir", default=None, help="Optional AC car folder containing data/*.ini")
    p_conv.add_argument("--max-tex", type=int, default=2048, help="Max DDS texture dimension (default 2048, 0 = unlimited)")
    p_conv.add_argument("--uncompressed", action="store_true", help="Write uncompressed A8R8G8B8 DDS instead of DXT1/DXT5")
    p_conv.add_argument("--bake-detail", action="store_true", help="Bake AC txDetail into bodywork diffuse")
    p_conv.add_argument("--no-lods", action="store_true", help="Skip LODB/LODC/LODD generation")
    p_conv.add_argument("--encrypt-pos", action="store_true", help="XOR-encrypt MEB POSITION0 stream (format 20)")
    p_conv.add_argument("--hud-overrides", default=None, help="JSON string or path mapping display/mirror node names to MOTEC|MIRROR_L|MIRROR_C|MIRROR_R|STATIC")

    p_vcl = sub.add_parser("clone-vanilla", help="Clone a vanilla AMS 2 car into an editable standalone mod without replacing 3D or physics")
    p_vcl.add_argument("vanilla_car", help="Vanilla car key (e.g. ARC_Camaro or Porsche_992_GT3R)")
    p_vcl.add_argument("--game-dir", default=None, help="Path to Automobilista 2 folder (auto-detected if omitted)")
    p_vcl.add_argument("--name", default="", help="Internal mod/car ID (default: <car>_mod)")
    p_vcl.add_argument("--display", default="", help="Visible name in the AMS 2 menu (default: '<Car> (Mod)')")
    p_vcl.add_argument("--cls", default="", help="Optional vehicle class override")

    p_imp = sub.add_parser("import", help="Import .kn5 directly into an existing ams2kit project (zero Blender)")
    p_imp.add_argument("project", help="Path to ams2kit project folder (with car.toml)")
    p_imp.add_argument("kn5", help="Path to .kn5 file")
    p_imp.add_argument("--ac-dir", default=None, help="Optional AC car folder containing data/*.ini")
    p_imp.add_argument("--apply-specs", action="store_true", help="Apply measured wheelbase/tracks/tyres/AC specs to car.toml")

    args = p.parse_args(argv)
    if args.cmd == "swap":
        rep = mod_swap.swap_mod_3d(
            args.mod_dir, args.kn5, out_dir=args.out,
            car_crd_rel=args.car, ac_dir=args.ac_dir, skin_dir=args.skin or None,
            hud_overrides=_load_hud_overrides(args.hud_overrides),
            max_tex_dim=args.max_tex,
            keep_mod_tyres=not args.kn5_tyres,
            align_wheels=not args.no_align_wheels,
            generate_lods=not args.no_lods,
            log=print,
        )
        print(json.dumps(rep, indent=2))
        return 0

    if args.cmd == "inspect":
        res = kn5_read.inspect_kn5(args.kn5, ac_dir=args.ac_dir)
        print(json.dumps(res, indent=2))
        return 0 if not res["encrypted"] else 2

    if args.cmd == "convert":
        hud_ov = _load_hud_overrides(args.hud_overrides)
        rep = kn5_build.convert_standalone(
            args.kn5, args.out_dir,
            car_name=args.name, ac_dir=args.ac_dir,
            overrides={"hud_overrides": hud_ov} if hud_ov else None,
            compressed_dds=not args.uncompressed,
            max_tex_dim=args.max_tex,
            bake_detail=args.bake_detail,
            encrypt_pos=args.encrypt_pos,
            generate_lods=not args.no_lods,
            log=print,
        )
        print(json.dumps({k: v for k, v in rep.items() if k != "mebs"}, indent=2))
        return 0

    if args.cmd == "clone-vanilla":
        from . import vanilla_clone
        rep = vanilla_clone.clone_vanilla_car(
            args.game_dir,
            args.vanilla_car,
            clone_name=args.name,
            clone_display=args.display,
            clone_class=args.cls,
            log=print,
        )
        print(json.dumps(rep, indent=2))
        return 0

    if args.cmd == "import":
        from .. import project as project_mod
        pr = project_mod.Project(args.project)
        res = kn5_build.build_for_project(pr, args.kn5, ac_dir=args.ac_dir, apply_specs=args.apply_specs, log=print)
        print(json.dumps(res, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
