"""Assetto Corsa `.kn5` -> Automobilista 2 direct porting package (zero-Blender primary pipeline).

Public entry points:
  - `kn5_read.parse_kn5(path)` / `kn5_read.inspect_kn5(path)`
  - `kn5_classify.classify_kn5(kn5, ac_data=None, overrides=None)`
  - `kn5_build.convert_standalone(kn5_path, out_dir, ...)`
  - `kn5_build.build_for_project(project, kn5_path, ...)`
"""
from .kn5_read import Kn5EncryptedError, Kn5File, inspect_kn5, parse_kn5
from .kn5_classify import classify_kn5
from .kn5_build import build_for_project, convert_standalone
from .mod_swap import ModSwapError, inspect_mod, list_installed_mods, restore_mod_3d, swap_mod_3d, uninstall_clone

__all__ = [
    "Kn5EncryptedError",
    "Kn5File",
    "ModSwapError",
    "parse_kn5",
    "inspect_kn5",
    "classify_kn5",
    "convert_standalone",
    "build_for_project",
    "list_installed_mods",
    "inspect_mod",
    "swap_mod_3d",
    "restore_mod_3d",
    "uninstall_clone",
]
