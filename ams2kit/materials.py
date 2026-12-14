"""Custom materials for Automobilista 2:
  1. Cloned donor `.bmt` binaries (original ams2kit path-swapping mechanism, zero BLMY writer needed).
  2. Native plain-text `.mtx` XML material generator (verified across all 6 community AMS 2 mods:
     bodywork2.fx, vehicles_basic.fx, glass.fx, wheels.fx, hud_solid.fx, lightglow_billboard.fx, etc.).

Config in car.toml (`[materials.<NAME>]`):
    [materials.ATLAS]
    base = "VW_VIRTUS_MISC"            # donor material to clone (when format = "bmt")
    shader = "vehicles_basic"          # shader preset (when format = "mtx")
    format = "bmt"                     # "bmt" (default for legacy projects) or "mtx"
    base_color = "C:/.../MaterialAtlas_C.png"
    roughness = "C:/.../MaterialAtlas_ORM@channels=G.png"
    metallic = "C:/.../MaterialAtlas_ORM@channels=B.png"
    normal = ""
    emissive = ""
    flip_v = false
"""
import re
import zlib
from pathlib import Path
from xml.sax.saxutils import escape

from . import donor as donor_mod, paks, textures

SLOTS = {
    "diffuseTexture": "diff", "specularTexture": "spec", "normalTexture": "norm",
    "blurredDiffuseTexture": "diff", "blurredSpecularTexture": "spec",
    "emissiveTexture": "glow",
}

# Verified shader presets from AMS 2 community & PC2 mods (1:1 match with working .mtx files)
MTX_SHADERS = {
    "bodywork2": {
        "shader": r"Render\Shaders\bodywork2.fx",
        "technique": "Bodywork",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_FRESNEL", "USE_CRUMPLE_MAP", "SPECULAR_CONSTANT", "RAIN_SUPPORT"],
    },
    "bodywork_carbon": {
        "shader": r"Render\Shaders\bodywork_carbon.fx",
        "technique": "Bodywork",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": [
            "USE_FRESNEL", "MATTE", "USE_VINYLS", "ALLOW_VINYLS", "USE_CRUMPLE_MAP",
            "NORMAL_MAPPING", "ORANGE_PEEL", "EXTRA_DIRT", "SPECULAR_CONSTANT", "FLAT_CLEARCOAT", "RAIN_SUPPORT",
        ],
    },
    "bodywork_plastic": {
        "shader": r"Render\Shaders\bodywork_carbon.fx",
        "technique": "Bodywork",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": [
            "USE_FRESNEL", "MATTE", "USE_VINYLS", "ALLOW_VINYLS",
            "NORMAL_MAPPING", "SPECULAR_CONSTANT", "FLAT_CLEARCOAT", "RAIN_SUPPORT",
        ],
    },
    "bodywork_carbon_cpit": {
        "shader": r"Render\Shaders\bodywork_carbon_cpit.fx",
        "technique": "Bodywork",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_FRESNEL", "MATTE", "NORMAL_MAPPING", "SPECULAR_CONSTANT", "FLAT_CLEARCOAT"],
    },
    "vehicles_basic": {
        "shader": r"Render\Shaders\vehicles_basic.fx",
        "technique": "VehicleBasic",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL"],
    },
    "vehicles_basic_alcantara": {
        "shader": r"Render\Shaders\vehicles_basic.fx",
        "technique": "VehicleBasic",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL", "ALCANTARA", "SPECULAR_CONSTANT"],
    },
    "vehicles_basic_plastic": {
        "shader": r"Render\Shaders\vehicles_basic.fx",
        "technique": "VehicleBasic",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL", "SPECULAR_CONSTANT"],
    },
    "vehicles_basic_chrome": {
        "shader": r"Render\Shaders\vehicles_basic.fx",
        "technique": "VehicleBasic",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL", "SPECULAR_CONSTANT"],
    },
    "vehicles_basic_lights": {
        "shader": r"Render\Shaders\vehicles_basic.fx",
        "technique": "VehicleBasic",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL", "USE_LIGHT_CONTROL"],
    },
    "vehicles_basic_alphatest": {
        "shader": r"Render\Shaders\vehicles_basic_alphatest.fx",
        "technique": "VehicleBasic_AlphaTest",
        "specialised": False,
        "depth_write": True,
        "alpha_test": 64,
        "alpha_blend": "enabled_only",
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL"],
    },
    "vehicles_basic_translucent": {
        "shader": r"Render\Shaders\vehicles_basic_translucent.fx",
        "technique": "VehicleBasic_Translucent",
        "specialised": True,
        "depth_write": False,
        "alpha_blend": ("EBF_SOURCE_ALPHA", "EBF_INV_SOURCE_ALPHA", "EBO_ADD"),
        "defines": ["USE_SPECULAR", "NORMAL_MAPPING", "ENV_MAPPING", "USE_FRESNEL"],
    },
    "glass": {
        "shader": r"render\shaders\glass.fx",
        "technique": "Glass",
        "specialised": True,
        "depth_write": False,
        "alpha_blend": ("EBF_ONE", "EBF_INV_SOURCE_ALPHA", "EBO_ADD"),
        "defines": ["SPECULAR_MAPPING", "RAIN_SUPPORT"],
    },
    "glass_windscreen": {
        "shader": r"Render\Shaders\glass.fx",
        "technique": "Glass_Windscreen",
        "specialised": True,
        "depth_write": False,
        "alpha_blend": ("EBF_ONE", "EBF_INV_SOURCE_ALPHA", "EBO_ADD"),
        "defines": [
            "REFLECTION_MAPPING", "ALLOW_VINYLS", "USE_VINYLS_BACKSIDE",
            "GECKO_CRACKS", "RAIN_SUPPORT", "RAINSTREAK_SUPPORT",
        ],
    },
    "dashboard_glass": {
        "shader": r"render\shaders\dashboard_glass.fx",
        "technique": "Dashboard_Glass",
        "specialised": True,
        "depth_write": False,
        "alpha_blend": ("EBF_ONE", "EBF_INV_SOURCE_ALPHA", "EBO_ADD"),
        "defines": [],
    },
    "wheels": {
        "shader": r"Render\Shaders\wheels.fx",
        "technique": "Wheels",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["DIRT_MAPPING", "USE_FRESNEL", "ENV_MAPPING"],
    },
    "wheels_disc": {
        "shader": r"Render\Shaders\wheels.fx",
        "technique": "Wheels",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": ["USE_FRESNEL", "ENV_MAPPING", "USE_LIGHT_CONTROL"],
    },
    "wheels_translucent": {
        "shader": r"Render\Shaders\wheels_translucent.fx",
        "technique": "Wheels_Translucent",
        "specialised": True,
        "depth_write": False,
        "alpha_blend": ("EBF_SOURCE_ALPHA", "EBF_INV_SOURCE_ALPHA", "EBO_ADD"),
        "defines": ["DIRT_MAPPING", "USE_FRESNEL", "ENV_MAPPING"],
    },
    "hud_solid": {
        "shader": r"Render\Shaders\hud_solid.fx",
        "technique": "Motec_Emissive",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": [],
    },
    "mirror": {
        "shader": r"render\shaders\hud_solid.fx",
        "technique": "HUD",
        "specialised": False,
        "depth_write": True,
        "alpha_blend": None,
        "defines": [],
    },
    "lightglow_billboard": {
        "shader": r"render\shaders\lightglow_billboard.fx",
        "technique": "Lightglow",
        "specialised": False,
        "depth_enabled": False,
        "depth_write": False,
        "alpha_blend": ("EBF_SOURCE_ALPHA", "EBF_ONE", "EBO_ADD"),
        "defines": [],
    },
}


class MaterialError(ValueError):
    pass


# ------------------------------------------------------------------ Native .mtx XML builder
def _fmt_param(name: str, ptype: str, value) -> str:
    if ptype == "EPT_TEXTURE":
        return (
            f'  <shaderparam name="{escape(name)}" type="EPT_TEXTURE">\n'
            f'    <type t="ET_STANDARD" />\n'
            f'    <value v="{escape(str(value))}" />\n'
            f'  </shaderparam>'
        )
    if ptype == "EPT_BOOL":
        v = "true" if value else "false"
    elif ptype == "EPT_VEC4":
        v = " ".join(f"{float(x):.6g}" for x in value)
    else:
        v = f"{float(value):.6g}" if isinstance(value, (int, float)) else str(value)
    return (
        f'  <shaderparam name="{escape(name)}" type="{ptype}">\n'
        f'    <value v="{escape(v)}" />\n'
        f'  </shaderparam>'
    )


def build_mtx_xml(name: str, shader_key: str, tex_paths: dict, params: dict = None, cull: str = "EBFCT_ANTICLOCKWISE") -> str:
    """Build a valid AMS 2 `.mtx` XML material matching verified community/PC2 mod structure.

    tex_paths keys: diff, spec, norm, glow, blur_diff, blur_spec, dirt, rain, crack.
    """
    preset = MTX_SHADERS.get(shader_key) or MTX_SHADERS["vehicles_basic"]
    p = dict(params or {})
    t = dict(tex_paths or {})
    sp = []

    diff = t.get("diff", r"vehicles\textures\common_paint.dds")
    spec = t.get("spec", r"vehicles\textures\common_paint_spec.dds")
    norm = t.get("norm", r"vehicles\textures\common_normal_dummy.dds")

    if shader_key == "bodywork2":
        sp.append(_fmt_param("dirtiness", "EPT_F32", p.get("dirtiness", 0.0)))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.67)))
        sp.append(_fmt_param("raceCarPaint", "EPT_BOOL", p.get("raceCarPaint", True)))
        if p.get("metallic"):
            sp.append(_fmt_param("metallicColour", "EPT_VEC4", p.get("metallicColour", (0.74902, 0.74902, 0.74902, 1.0))))
            sp.append(_fmt_param("metallicPower", "EPT_F32", p.get("metallicPower", 10.0)))
            sp.append(_fmt_param("vinylsSpecularFactor", "EPT_F32", p.get("vinylsSpecularFactor", 0.5)))
            sp.append(_fmt_param("vinylsSpecularPower", "EPT_F32", p.get("vinylsSpecularPower", 6000.0)))
            sp.append(_fmt_param("vinylsEMapFactor", "EPT_F32", p.get("vinylsEMapFactor", 0.4)))
        sp.append(_fmt_param("specularConstant", "EPT_VEC4", p.get("specularConstant", (1.0, 1.0, 1.0, 1.0))))
        sp.append(_fmt_param("replaceBonnetCamEnvmap", "EPT_BOOL", False))
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("dirtTexture", "EPT_TEXTURE", t.get("dirt", r"vehicles\textures\common_body_dirt_diff.dds")))
        sp.append(_fmt_param("rainControlTexture", "EPT_TEXTURE", t.get("rain", r"vehicles\textures\common_rain_droplets.dds")))
        sp.append(_fmt_param("rainTileScale", "EPT_F32", p.get("rainTileScale", 20.0)))
    elif shader_key in ("bodywork_carbon", "bodywork_plastic"):
        # Calibrated against verified base AMS2 a155_carbon_mult800.mtx & ligier_js_p320_paint_carbon.mtx
        is_carb = (shader_key == "bodywork_carbon")
        default_sc = (0.25098, 0.25098, 0.25098, 0.7) if is_carb else (0.219608, 0.219608, 0.219608, 0.7)
        default_sca = 0.75 if is_carb else 0.5
        default_cc = (0.501961, 0.501961, 0.501961, 0.75) if is_carb else (0.45098, 0.45098, 0.45098, 0.35)
        sp.append(_fmt_param("dirtiness", "EPT_F32", p.get("dirtiness", 0.0)))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.67)))
        sp.append(_fmt_param("specularTextureAlpha", "EPT_F32", p.get("specularTextureAlpha", 0.0)))
        sp.append(_fmt_param("vinylsTexture", "EPT_TEXTURE", t.get("vinyls", r"vehicles\textures\common_invisible_dummy.dds")))
        sp.append(_fmt_param("vinylsSpecularFactor", "EPT_F32", p.get("vinylsSpecularFactor", 0.025)))
        sp.append(_fmt_param("vinylsSpecularPower", "EPT_F32", p.get("vinylsSpecularPower", 1024.0)))
        sp.append(_fmt_param("vinylsEMapFactor", "EPT_F32", p.get("vinylsEMapFactor", 0.4)))
        sp.append(_fmt_param("normalTexture", "EPT_TEXTURE", norm))
        sp.append(_fmt_param("specialNormalMap", "EPT_BOOL", False))
        if is_carb:
            sp.append(_fmt_param("orangePeelNormalTexture", "EPT_TEXTURE", t.get("orange_peel", r"vehicles\textures\common_orange_peel.dds")))
            sp.append(_fmt_param("orangePeelTiling", "EPT_F32", p.get("orangePeelTiling", 15.0)))
            sp.append(_fmt_param("orangePeelIntensity", "EPT_F32", p.get("orangePeelIntensity", 0.007)))
            sp.append(_fmt_param("extraDirtTexture", "EPT_TEXTURE", t.get("extra_dirt", r"vehicles\textures\common_extra_dirt.dds")))
            sp.append(_fmt_param("extraDirtTiling", "EPT_F32", p.get("extraDirtTiling", 3.0)))
            sp.append(_fmt_param("extraDirtColour", "EPT_VEC4", p.get("extraDirtColour", (1.0, 0.845, 0.622, 1.0))))
        sp.append(_fmt_param("specularConstant", "EPT_VEC4", p.get("specularConstant", default_sc)))
        sp.append(_fmt_param("specularConstantAlpha", "EPT_F32", p.get("specularConstantAlpha", default_sca)))
        sp.append(_fmt_param("replaceBonnetCamEnvmap", "EPT_BOOL", False))
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("dirtTexture", "EPT_TEXTURE", t.get("dirt", r"vehicles\textures\common_body_dirt_diff.dds")))
        sp.append(_fmt_param("clearCoatColour", "EPT_VEC4", p.get("clearCoatColour", default_cc)))
        sp.append(_fmt_param("rainControlTexture", "EPT_TEXTURE", t.get("rain", r"vehicles\textures\common_rain_droplets.dds")))
        sp.append(_fmt_param("rainTileScale", "EPT_F32", p.get("rainTileScale", 20.0)))
    elif shader_key == "bodywork_carbon_cpit":
        # Calibrated against chev_corv_z06_carbon.mtx (MATTE + SPECULAR_CONSTANT + FLAT_CLEARCOAT)
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.67)))
        sp.append(_fmt_param("specularTextureAlpha", "EPT_F32", p.get("specularTextureAlpha", 0.0)))
        sp.append(_fmt_param("normalTexture", "EPT_TEXTURE", norm))
        sp.append(_fmt_param("specialNormalMap", "EPT_BOOL", False))
        sp.append(_fmt_param("specularConstant", "EPT_VEC4", p.get("specularConstant", (0.2, 0.2, 0.2, 0.35))))
        sp.append(_fmt_param("specularConstantAlpha", "EPT_F32", p.get("specularConstantAlpha", 0.35)))
        sp.append(_fmt_param("replaceBonnetCamEnvmap", "EPT_BOOL", False))
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("clearCoatColour", "EPT_VEC4", p.get("clearCoatColour", (0.4, 0.4, 0.4, 1.0))))
    elif shader_key == "lightglow_billboard":
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", t.get("diff", r"vehicles\textures\common_lightflares.dds")))
        sp.append(_fmt_param("distanceScale", "EPT_F32", p.get("distanceScale", 1.0)))
    elif shader_key == "mirror":
        # Exact 10-param live rearview mirror shader verified from porsche_992_cup/generic_mirror.mtx
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", t.get("diff", r"Vehicles\Textures\COMMON_MIRROR.dds")))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", t.get("spec", r"Vehicles\Textures\COMMON_BLACK.dds")))
        sp.append(_fmt_param("specularRollOff", "EPT_F32", p.get("specularRollOff", 0.1)))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 1.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", 1024.0)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 1.0)))
        sp.append(_fmt_param("globalTranslucencyFactor", "EPT_F32", 1.0))
        sp.append(_fmt_param("getTransparencyFromAlpha", "EPT_BOOL", False))
        sp.append(_fmt_param("globalSelfIlluminationFactor", "EPT_F32", p.get("globalSelfIlluminationFactor", 0.75)))
        sp.append(_fmt_param("additiveSelfIllumination", "EPT_BOOL", False))
    elif shader_key == "hud_solid":
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", t.get("diff", r"vehicles\textures\COMMON_MFD_DIFFUSE.dds")))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", t.get("spec", r"vehicles\textures\COMMON_PLASTIC_SPEC.dds")))
        sp.append(_fmt_param("specularRollOff", "EPT_F32", p.get("specularRollOff", 0.1)))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 64.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", 200.0)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 0.2)))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", 0.1)))
        sp.append(_fmt_param("globalTranslucencyFactor", "EPT_F32", 1.0))
        sp.append(_fmt_param("getTransparencyFromAlpha", "EPT_BOOL", False))
        sp.append(_fmt_param("globalSelfIlluminationFactor", "EPT_F32", p.get("globalSelfIlluminationFactor", 0.4)))
        sp.append(_fmt_param("emissionStrength", "EPT_F32", p.get("emissionStrength", 0.2)))
        sp.append(_fmt_param("additiveSelfIllumination", "EPT_BOOL", False))
    elif shader_key == "dashboard_glass":
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.85)))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", 1.0)))
    elif shader_key == "glass_windscreen":
        # Exact 24-param signature verified from base AMS2 ligier_jsp3_windscreen_2.mtx / generic_windows2.mtx
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 1.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", 512.0)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 1.0)))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.0)))
        sp.append(_fmt_param("reflectionTexture", "EPT_TEXTURE", t.get("reflection", r"vehicles\textures\common_windshield_stains.dds")))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", 1.0)))
        sp.append(_fmt_param("testMode", "EPT_BOOL", False))
        sp.append(_fmt_param("crackUVoffset", "EPT_VEC4", (0, 0, 4, 5)))
        sp.append(_fmt_param("sensitivity", "EPT_F32", 1.0))
        sp.append(_fmt_param("rangeVisibility", "EPT_F32", 3.0))
        sp.append(_fmt_param("crackLineScale", "EPT_F32", 1.0))
        sp.append(_fmt_param("crackStrength", "EPT_F32", 50.0))
        sp.append(_fmt_param("damageStartCracks", "EPT_F32", 0.2))
        sp.append(_fmt_param("damageCrackSlope", "EPT_F32", 10.0))
        sp.append(_fmt_param("crackFinalScale", "EPT_F32", 1.0))
        sp.append(_fmt_param("crackTexture", "EPT_TEXTURE", r"vehicles\textures\common_glass_cracks_norm.dds"))
        sp.append(_fmt_param("crackColour", "EPT_VEC4", (0.392157, 0.54902, 0.470588, 0.95)))
        sp.append(_fmt_param("rainControlTexture", "EPT_TEXTURE", t.get("rain", r"vehicles\textures\common_rain_droplets.dds")))
        sp.append(_fmt_param("rainTileScaleU", "EPT_F32", 30.0))
        sp.append(_fmt_param("rainTileScaleV", "EPT_F32", 30.0))
        sp.append(_fmt_param("rainstreakTexture", "EPT_TEXTURE", r"vehicles\textures\common_rain_trails.dds"))
        sp.append(_fmt_param("rainStreakTileScaleU", "EPT_F32", 15.0))
        sp.append(_fmt_param("rainAtreakTileScaleV", "EPT_F32", 15.0))
    elif shader_key == "glass":
        # Calibrated to porsche_992_cup/generic_windows.mtx & generic_lightglass.mtx
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 1.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", 1024.0)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 1.0)))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.67)))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", 1.0)))
        sp.append(_fmt_param("rainControlTexture", "EPT_TEXTURE", t.get("rain", r"vehicles\textures\common_rain_droplets.dds")))
        sp.append(_fmt_param("rainTileScaleU", "EPT_F32", 18.0))
        sp.append(_fmt_param("rainTileScaleV", "EPT_F32", 18.0))
    elif shader_key in ("wheels", "wheels_disc", "wheels_translucent"):
        sp.append(_fmt_param("angularVelocity", "EPT_F32", 0.0))
        sp.append(_fmt_param("minBlurVelocity", "EPT_F32", p.get("minBlurVelocity", 10.0)))
        sp.append(_fmt_param("maxBlurVelocity", "EPT_F32", p.get("maxBlurVelocity", 40.0)))
        if shader_key in ("wheels", "wheels_translucent"):
            sp.append(_fmt_param("dirtiness", "EPT_F32", p.get("dirtiness", 1.0 if shader_key == "wheels" else 0.0)))
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("normalTexture", "EPT_TEXTURE", norm))
        sp.append(_fmt_param("blurredDiffuseTexture", "EPT_TEXTURE", t.get("blur_diff", diff)))
        sp.append(_fmt_param("blurredSpecularTexture", "EPT_TEXTURE", t.get("blur_spec", spec)))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", 0.20)))
        if shader_key in ("wheels", "wheels_translucent"):
            sp.append(_fmt_param("dirtTexture", "EPT_TEXTURE", t.get("dirt", r"vehicles\textures\common_wheel_mud.dds")))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 1.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", 256.0)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 1.0)))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", 0.55)))
        if shader_key == "wheels_disc":
            sp.append(_fmt_param("emissiveTexture", "EPT_TEXTURE", t.get("glow", r"vehicles\textures\common_disc_glow_02_diff.dds")))
    else:
        # vehicles_basic / _alcantara / _plastic / _chrome / _lights / _alphatest / _translucent
        is_alc = (shader_key == "vehicles_basic_alcantara") or bool(p.get("alcantara"))
        is_pla = (shader_key == "vehicles_basic_plastic")
        is_chr = (shader_key == "vehicles_basic_chrome")
        def_fres = 0.65 if is_alc else (0.55 if is_pla else (0.15 if is_chr else 0.15))
        def_maxs = 512.0 if is_chr else 256.0
        def_emap = 0.20 if is_alc else (0.55 if is_pla else (0.60 if is_chr else 0.50))
        sp.append(_fmt_param("diffuseTexture", "EPT_TEXTURE", diff))
        sp.append(_fmt_param("specularTexture", "EPT_TEXTURE", spec))
        sp.append(_fmt_param("normalTexture", "EPT_TEXTURE", norm))
        sp.append(_fmt_param("specialNormalMap", "EPT_BOOL", False))
        sp.append(_fmt_param("fresnelFactor", "EPT_F32", p.get("fresnelFactor", def_fres)))
        if is_alc:
            sp.append(_fmt_param("alcantaraColour", "EPT_VEC4", p.get("alcantaraColour", (0.11, 0.11, 0.11, 1.0))))
        sp.append(_fmt_param("minSpecPower", "EPT_F32", p.get("minSpecPower", 1.0)))
        sp.append(_fmt_param("maxSpecPower", "EPT_F32", p.get("maxSpecPower", def_maxs)))
        sp.append(_fmt_param("globalSpecularFactor", "EPT_F32", p.get("globalSpecularFactor", 1.0)))
        sp.append(_fmt_param("globalEMapFactor", "EPT_F32", p.get("globalEMapFactor", def_emap)))
        has_sc = is_alc or is_pla or is_chr or ("specularConstant" in p)
        if has_sc:
            def_sc = (0.11, 0.11, 0.11, 0.024) if is_alc else ((0.702, 0.702, 0.702, 0.5) if is_chr else (0.54, 0.54, 0.54, 0.2))
            def_sca = 0.024 if is_alc else (1.0 if is_chr else 0.19)
            sp.append(_fmt_param("specularConstant", "EPT_VEC4", p.get("specularConstant", def_sc)))
            sp.append(_fmt_param("specularConstantAlpha", "EPT_F32", p.get("specularConstantAlpha", def_sca)))
        if "clearCoatColour" in p or p.get("flatClearcoat"):
            sp.append(_fmt_param("clearCoatColour", "EPT_VEC4", p.get("clearCoatColour", (0.35, 0.35, 0.35, 1.0))))
        sp.append(_fmt_param("dirtiness", "EPT_F32", p.get("dirtiness", 0.0)))
        if shader_key == "vehicles_basic_lights" or t.get("glow"):
            sp.append(_fmt_param("emissiveTexture", "EPT_TEXTURE", t.get("glow", diff)))

    defines = list(preset["defines"])
    if shader_key == "bodywork2" and p.get("metallic"):
        for d in ("METALLIC", "USE_VINYLS"):
            if d not in defines:
                defines.append(d)
    if shader_key.startswith("vehicles_basic"):
        if ("specularConstant" in p or shader_key in ("vehicles_basic_alcantara", "vehicles_basic_plastic", "vehicles_basic_chrome")) and "SPECULAR_CONSTANT" not in defines:
            defines.append("SPECULAR_CONSTANT")
        if p.get("alcantara") and "ALCANTARA" not in defines:
            defines.append("ALCANTARA")
        if ("clearCoatColour" in p or p.get("flatClearcoat")) and "FLAT_CLEARCOAT" not in defines:
            defines.append("FLAT_CLEARCOAT")
        if t.get("glow") and "USE_LIGHT_CONTROL" not in defines:
            defines.append("USE_LIGHT_CONTROL")

    depth_en = "true" if preset.get("depth_enabled", True) else "false"
    depth_wr = "true" if preset.get("depth_write", True) else "false"
    at_val = preset.get("alpha_test")
    at_xml = []
    if at_val is not None:
        at_xml = [
            '  <alphatestparams>',
            '    <enabled e="true" />',
            f'    <value v="{int(at_val)}" />',
            '    <function f="ETF_GREATER_THAN_OR_EQUAL" />',
            '  </alphatestparams>',
        ]
    ab = preset.get("alpha_blend")
    if ab == "enabled_only":
        ab_xml = '  <alphablendparams>\n    <enabled e="true" />\n  </alphablendparams>'
    elif ab:
        ab_xml = (
            '  <alphablendparams>\n'
            '    <enabled e="true" />\n'
            f'    <sourceblend sb="{ab[0]}" />\n'
            f'    <destblend db="{ab[1]}" />\n'
            f'    <blendop bo="{ab[2]}" />\n'
            '  </alphablendparams>'
        )
    else:
        ab_xml = '  <alphablendparams>\n    <enabled e="false" />\n  </alphablendparams>'

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        (
            f'<material VERSION="v1.0.0.1" name="{escape(name)}" '
            f'shader="{escape(preset["shader"])}" technique="{escape(preset["technique"])}" '
            f'supportsSpecialisedLighting="{"true" if preset["specialised"] else "false"}" '
            f'fog="false" antialias="1" numparams="{len(sp)}" cull="{escape(cull)}">'
        ),
        *sp,
        '  <depthparams>',
        f'    <enabled e="{depth_en}" />',
        f'    <writeenabled w="{depth_wr}" />',
        '  </depthparams>',
        *at_xml,
        ab_xml,
        *[f'  <define name="{escape(d)}" />' for d in defines],
        '</material>',
        '',
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ Legacy .bmt cloning + car.toml [materials]
def defined(project):
    return dict(project.cfg.get("materials") or {})


def _base_bmt(project, base):
    """(pak path, bytes) of the donor material `base` (name, e.g. VW_VIRTUS_MISC)."""
    info = donor_mod.info(project)
    want = base.lower().rsplit("\\", 1)[-1].replace(".mtx", "").replace(".bmt", "") + ".bmt"
    for kind in ("pak", "cockpit", "livery"):
        if not info.get(kind):
            continue
        r = paks.PakReader(project.donor_dir / "paks" / info[kind])
        for p in r.paths:
            if p.lower().rsplit("\\", 1)[-1] == want:
                return p, r.read(p)
    raise MaterialError(f"donor material {base!r} not found in the donor paks")


def _fit(prefix, stem, suffix, length):
    """prefix + stem (cut or padded with '0') + suffix, exactly `length` characters."""
    room = length - len(prefix) - len(suffix)
    if room < 1:
        # Compact fallback if the donor's original texture path is shorter than vehicles\textures\<car>\
        short_pre = "v\\t\\"
        room = length - len(short_pre) - len(suffix)
        if room < 1:
            raise MaterialError(f"no room for a {length}-character name with prefix {prefix!r}")
        prefix = short_pre
    return prefix + (stem[:room] if len(stem) >= room else stem + "0" * (room - len(stem))) + suffix


def _tag(project, name):
    """Short stable tag for a material of this car (keeps names unique when cut to length)."""
    return "%04X" % (zlib.crc32(f"{project.key}/{name}".encode()) & 0xFFFF)


def plan(project, name, spec=None):
    """{mtx, bmt, internal, textures {diff/spec/norm: pak path}, base_path, replace {old: new}} for one material."""
    spec = spec or defined(project)[name]
    if spec.get("format") == "mtx":
        clean = re.sub(r"[^A-Za-z0-9_]+", "_", f"{project.key}_{name}").upper()
        base_tex = f"vehicles\\textures\\{project.key}\\{clean.lower()}"
        texs = {f"{base_tex}_diff.dds": "diff", f"{base_tex}_spec.dds": "spec"}
        if spec.get("normal"):
            texs[f"{base_tex}_norm.dds"] = "norm"
        if spec.get("emissive") or spec.get("shader") == "vehicles_basic_lights":
            texs[f"{base_tex}_glow.dds"] = "glow"
        return {
            "format": "mtx",
            "mtx": f"vehicles\\{project.key}\\{clean.lower()}.mtx",
            "bmt": None,
            "internal": clean,
            "textures": texs,
            "shader": spec.get("shader", "vehicles_basic"),
            "params": spec.get("params") or {},
        }
    base_path, data = _base_bmt(project, spec["base"])
    strs = [s.decode("latin-1") for s in re.findall(rb"[ -~]{3,}", data)]
    base_name = base_path.rsplit("\\", 1)[-1][:-4]
    old_name = next((s for s in strs if s.lower() == base_name.lower()), None)
    if old_name is None:
        raise MaterialError(f"{base_path}: material name {base_name!r} not found in the file")
    tag = _tag(project, name)
    internal = _fit("", f"{project.key}_{name}".upper().replace(" ", "_"), "_" + tag, len(old_name))
    replace = {old_name: internal}
    texs = {}
    for i, s in enumerate(strs):
        if s.lower().endswith(".dds") and i + 1 < len(strs) and strs[i + 1] in SLOTS:
            k = SLOTS[strs[i + 1]]
            hint = "b" if strs[i + 1].startswith("blurred") else ""
            new = _fit(f"vehicles\\textures\\{project.key}\\", f"{name.lower()}{tag.lower()}{hint}", f"_{k}.dds", len(s))
            replace[s] = new
            texs[new] = k
    if "diff" not in texs.values():
        raise MaterialError(f"{base_path}: no diffuse texture slot to replace")
    return {
        "format": "bmt",
        "mtx": f"vehicles\\{project.name}\\{internal}.mtx",
        "bmt": f"vehicles\\{project.key}\\{internal.lower()}.bmt",
        "internal": internal,
        "textures": texs,
        "base_path": base_path,
        "replace": replace,
        "base_bytes": data,
    }


def clone_bmt(data, replace):
    for old, new in replace.items():
        o, n = old.encode("latin-1"), new.encode("latin-1")
        if len(o) != len(n):
            raise MaterialError(f"replacement length differs: {old!r} -> {new!r}")
        if data.count(o + b"\0") != 1:
            raise MaterialError(f"{old!r} occurs {data.count(o + b'\\0')} times in the material file")
        data = data.replace(o + b"\0", n + b"\0")
    return data


def _src(project, p):
    if not p:
        return None
    path = Path(p)
    if not path.is_absolute():
        path = project.root / path
    if not path.exists():
        raise MaterialError(f"texture file not found: {path}")
    return path


def mtx_paths(project):
    """{NAME: car-owned .mtx path} for the fit config's CUSTOM:<NAME> classes."""
    return {n: plan(project, n, s)["mtx"] for n, s in defined(project).items()}


def pak_files(project, log=print):
    """{pak path: bytes}: cloned .bmt (or native .mtx XML) + DDS textures for every custom material."""
    out = {}
    for name, spec in defined(project).items():
        p = plan(project, name, spec)
        comp = bool(spec.get("compressed", False))
        if spec.get("color"):
            tex = textures.solid_textures(
                spec["color"],
                roughness=float(spec.get("roughness_value", 0.1)),
                metallic=float(spec.get("metallic_value", 0.0)),
                compressed=comp,
            )
        else:
            tex = textures.material_textures(
                _src(project, spec["base_color"]),
                _src(project, spec.get("roughness")),
                _src(project, spec.get("metallic")),
                _src(project, spec.get("normal")),
                flip_v=bool(spec.get("flip_v")),
                compressed=comp,
            )
        if "glow" in p["textures"].values():
            tex["glow"] = textures.glow_texture(_src(project, spec.get("emissive")), flip_v=bool(spec.get("flip_v")), compressed=comp)
        if p.get("format") == "mtx":
            rev = {k: path for path, k in p["textures"].items()}
            xml = build_mtx_xml(p["internal"], p["shader"], rev, params=p.get("params"))
            out[p["mtx"].lower()] = xml.encode("utf-8")
            log(f"custom material {name}: {p['mtx']} (native XML {p['shader']})")
        else:
            out[p["bmt"]] = clone_bmt(p["base_bytes"], p["replace"])
            log(f"custom material {name}: {p['mtx']} (clone of {p['base_path'].rsplit(chr(92), 1)[-1]})")
        for path, k in p["textures"].items():
            out[path] = tex[k]
    return out
