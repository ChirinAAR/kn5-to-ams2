"""Assetto Corsa `.kn5` -> Automobilista 2 direct porting package (zero-Blender primary pipeline).

Public entry points:
  - `kn5_read.parse_kn5(path)` / `kn5_read.inspect_kn5(path)`
  - `kn5_classify.classify_kn5(kn5, ac_data=None, overrides=None)`
  - `kn5_build.convert_standalone(kn5_path, out_dir, ...)`
  - `kn5_build.build_for_project(project, kn5_path, ...)`
"""
__all__ = [
    "Kn5EncryptedError",
    "Kn5File",
    "ModSwapError",
    "clone_vanilla_car",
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

_EXPORTS = {
    "Kn5EncryptedError": ("kn5_read", "Kn5EncryptedError"),
    "Kn5File": ("kn5_read", "Kn5File"),
    "parse_kn5": ("kn5_read", "parse_kn5"),
    "inspect_kn5": ("kn5_read", "inspect_kn5"),
    "classify_kn5": ("kn5_classify", "classify_kn5"),
    "convert_standalone": ("kn5_build", "convert_standalone"),
    "build_for_project": ("kn5_build", "build_for_project"),
    "ModSwapError": ("mod_swap", "ModSwapError"),
    "clone_vanilla_car": ("vanilla_clone", "clone_vanilla_car"),
    "list_installed_mods": ("mod_swap", "list_installed_mods"),
    "inspect_mod": ("mod_swap", "inspect_mod"),
    "swap_mod_3d": ("mod_swap", "swap_mod_3d"),
    "restore_mod_3d": ("mod_swap", "restore_mod_3d"),
    "uninstall_clone": ("mod_swap", "uninstall_clone"),
}


def __getattr__(name: str):
    if name in _EXPORTS:
        import importlib
        mod_name, attr_name = _EXPORTS[name]
        mod = importlib.import_module(f".{mod_name}", __name__)
        return getattr(mod, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
