"""AMS 2 `.vhf`, `*_cockpit.vhf`, `.rcf`, and `.crd` XML generators and surgical donor patchers.

Supports two workflows:
  1. Standalone export: generates complete `<car>.vhf`, `<car>_cockpit.vhf`, `<car>.rcf`, and
     `<car>.crd` XML files from scratch (verified against the 6 mods in `mods AMS 2`).
  2. `ams2kit` donor integration: cleanly patches the donor's text `.vhf` / `*_cockpit.vhf` to:
     - append dynamically created extra `.meb` nodes (from >65,535-vertex auto-splitting)
     - move/rotate `STEERINGWHEEL` `<MATRIX>` to match the KN5's exact pivot (including RHD!)
     - update culling `<SPHERE>` bounds across all parents up to Root
"""
import math
import re
from xml.sax.saxutils import escape


def _fmt_vec3(v) -> str:
    return f"{float(v[0]):.6f} {float(v[1]):.6f} {float(v[2]):.6f}"


def _fmt_quat(q) -> str:
    return f"{float(q[0]):.6f} {float(q[1]):.6f} {float(q[2]):.6f} {float(q[3]):.6f}"


def _fmt_sphere(s) -> str:
    return f'<SPHERE Centre="{float(s[0]):.6f} {float(s[1]):.6f} {float(s[2]):.6f} 1.000000" Radius="{float(s[3]):.6f}" />'


def _union_sphere(a, b):
    if a is None:
        return tuple(b)
    if b is None:
        return tuple(a)
    d = math.dist(a[:3], b[:3])
    if d + b[3] <= a[3]:
        return tuple(a)
    if d + a[3] <= b[3]:
        return tuple(b)
    r = (d + a[3] + b[3]) * 0.5
    t = (r - a[3]) / max(d, 1e-9)
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t, r)


# ------------------------------------------------------------------ Standalone XML builders
def build_exterior_vhf(car_name: str, groups: list) -> str:
    """Build a complete standalone `<car>.vhf` XML from structured LOD/OBJECT group dicts.

    Each item in `groups`:
      {
        'name': 'CAR_BODY_LOD0',
        'offset': (x, y, z), 'quat': (x, y, z, w), 'scale': 1.0,
        'userflags': 112,
        'lods': [
            {'name': 'CAR_BODY_LODA', 'filename': 'vehicles\\car\\car_body_loda.meb',
             'sphere': (cx,cy,cz,r), 'dmg_filename': 'vehicles\\car\\car_body_loda_dmg.meb' (optional)},
            ...
        ]
      }
    """
    root_sph = None
    for g in groups:
        off = g.get("offset", (0.0, 0.0, 0.0))
        for ld in g["lods"]:
            s = ld["sphere"]
            ws = (s[0] + off[0], s[1] + off[1], s[2] + off[2], s[3])
            root_sph = _union_sphere(root_sph, ws)
    root_sph = root_sph or (0.0, 0.7, 0.0, 3.0)

    n_mats = 1 + len(groups)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<CAR Name="{escape(car_name)}" ExporterVersion="ams2kit-kn5 v1.0">',
        f'    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="{n_mats}" subobjects="{len(groups)}">',
        f'        {_fmt_sphere(root_sph)}',
        '        <MATRIX id="0" Offset="0.000000 0.000000 0.000000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" />',
    ]

    for idx, g in enumerate(groups, start=1):
        off = g.get("offset", (0.0, 0.0, 0.0))
        quat = g.get("quat", (0.0, 0.0, 0.0, 1.0))
        scale = float(g.get("scale", 1.0))
        uflags = int(g.get("userflags", 112))
        lods = g["lods"]
        grp_sph = None
        for ld in lods:
            grp_sph = _union_sphere(grp_sph, ld["sphere"])
        grp_sph = grp_sph or (0.0, 0.0, 0.0, 1.0)

        lines.append(
            f'        <MATRIX id="{idx}" Offset="{_fmt_vec3(off)}" Orientation="{_fmt_quat(quat)}" Scale="{scale:.6f}" parent="0" />'
        )
        lines.append(f'        <NODE type="LOD" Name="{escape(g["name"])}" MatrixNumber="{idx}" subobjects="{len(lods)}">')
        lines.append(f'            {_fmt_sphere(grp_sph)}')
        for ld in lods:
            if ld.get("dmg_filename"):
                lines.append(f'            <NODE type="DAMAGE" Name="{escape(ld["name"])}" MatrixNumber="{idx}" subobjects="2">')
                lines.append(f'                {_fmt_sphere(ld["sphere"])}')
                lines.append(f'                <NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
                lines.append(f'                    <RESOURCE Filename="{escape(ld["filename"])}" />')
                lines.append(f'                    {_fmt_sphere(ld["sphere"])}')
                lines.append('                </NODE>')
                lines.append(f'                <NODE type="OBJECT" Name="{escape(ld["name"])}_dmg" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
                lines.append(f'                    <RESOURCE Filename="{escape(ld["dmg_filename"])}" />')
                lines.append(f'                    {_fmt_sphere(ld["sphere"])}')
                lines.append('                </NODE>')
                lines.append('            </NODE>')
            else:
                lines.append(f'            <NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
                lines.append(f'                <RESOURCE Filename="{escape(ld["filename"])}" />')
                lines.append(f'                {_fmt_sphere(ld["sphere"])}')
                lines.append('            </NODE>')
        dists = "0 " if len(lods) <= 1 else ("350 " + "0 " * (len(lods) - 1))
        lines.append(f'            <CONTROL Distances="{dists}" />')
        lines.append('        </NODE>')

    lines.append('    </NODE>')
    lines.append('</CAR>')
    lines.append('')
    return "\n".join(lines)


def build_cockpit_vhf(car_name: str, objects: list) -> str:
    """Build a complete standalone `<car>_cockpit.vhf` XML.

    Each item in `objects`:
      {'name', 'filename', 'sphere', 'offset', 'quat', 'scale', 'userflags', 'dmg_filename' (optional)}
    """
    root_sph = None
    for o in objects:
        off = o.get("offset", (0.0, 0.0, 0.0))
        s = o["sphere"]
        root_sph = _union_sphere(root_sph, (s[0] + off[0], s[1] + off[1], s[2] + off[2], s[3]))
    root_sph = root_sph or (0.0, 0.7, 0.0, 2.5)

    n_mats = 1 + len(objects)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<CAR Name="{escape(car_name)}_Cockpit" ExporterVersion="ams2kit-kn5 v1.0">',
        f'    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="{n_mats}" subobjects="{len(objects)}">',
        f'        {_fmt_sphere(root_sph)}',
        '        <MATRIX id="0" Offset="0.000000 0.000000 0.000000" Orientation="0.000000 0.000000 0.000000 1.000000" Scale="1.000000" />',
    ]
    for idx, o in enumerate(objects, start=1):
        off = o.get("offset", (0.0, 0.0, 0.0))
        quat = o.get("quat", (0.0, 0.0, 0.0, 1.0))
        scale = float(o.get("scale", 1.0))
        uflags = int(o.get("userflags", 2147483696))
        lines.append(
            f'        <MATRIX id="{idx}" Offset="{_fmt_vec3(off)}" Orientation="{_fmt_quat(quat)}" Scale="{scale:.6f}" parent="0" />'
        )
        if o.get("dmg_filename"):
            lines.append(f'        <NODE type="DAMAGE" Name="{escape(o["name"])}" MatrixNumber="{idx}" subobjects="2">')
            lines.append(f'            {_fmt_sphere(o["sphere"])}')
            lines.append(f'            <NODE type="OBJECT" Name="{escape(o["name"])}" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
            lines.append(f'                <RESOURCE Filename="{escape(o["filename"])}" />')
            lines.append(f'                {_fmt_sphere(o["sphere"])}')
            lines.append('            </NODE>')
            lines.append(f'            <NODE type="OBJECT" Name="{escape(o["name"])}_dmg" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
            lines.append(f'                <RESOURCE Filename="{escape(o["dmg_filename"])}" />')
            lines.append(f'                {_fmt_sphere(o["sphere"])}')
            lines.append('            </NODE>')
            lines.append('        </NODE>')
        else:
            lines.append(f'        <NODE type="OBJECT" Name="{escape(o["name"])}" MatrixNumber="{idx}" instances="1" userflags="{uflags}">')
            lines.append(f'            <RESOURCE Filename="{escape(o["filename"])}" />')
            lines.append(f'            {_fmt_sphere(o["sphere"])}')
            lines.append('        </NODE>')
    lines.append('    </NODE>')
    lines.append('</CAR>')
    lines.append('')
    return "\n".join(lines)


def build_rcf(car_key: str, display_name: str, paint_mats: list, extra_replaces: list = None, liveries: list = None) -> str:
    """Build `<car>.rcf` XML with Custom Liveries support for single or multiple AC skins (`LIVERY="51"`, ...)."""
    ck = car_key.lower()
    base_tex_list = []
    seen_base = set()
    for pm in (paint_mats or [])[:3]:
        tex = pm["diffuse"]
        if tex.lower() not in seen_base:
            seen_base.add(tex.lower())
            base_tex_list.append(tex)
    for liv in (liveries or []):
        for tex, _ in liv.get("replaces", []):
            if tex.lower() not in seen_base:
                seen_base.add(tex.lower())
                base_tex_list.append(tex)
    if not base_tex_list:
        base_tex_list.append(f"vehicles\\textures\\{ck}\\livery_01.dds")

    base_reps = []
    for i, tex in enumerate(base_tex_list, start=1):
        tag = f"BODY_{i}" if len(base_tex_list) > 1 else "BODY"
        base_reps.append(
            f'            <REPLACE TEXTURE="{escape(tex)}" NEWTEXTURE="{escape(tex)}" NAME="{tag}" ALLOWUSEROVERRIDE="1" />'
        )

    if not liveries:
        liveries = [{
            "id": 51,
            "name": f"{display_name} #01",
            "replaces": [(tex, tex) for tex in base_tex_list],
        }]

    name_lines = [
        f'        <NAME LIVERY="{int(liv["id"])}" NAME="{escape(str(liv["name"]))}" />'
        for liv in liveries
    ]

    cond_blocks = []
    for liv in liveries:
        lid = int(liv["id"])
        reps = []
        rep_src = set()
        for tex, new_tex in liv.get("replaces", []):
            rep_src.add(tex.lower())
            reps.append(f'        <REPLACE TEXTURE="{escape(tex)}" NEWTEXTURE="{escape(new_tex)}" />')
        for tex in base_tex_list:
            if tex.lower() not in rep_src:
                reps.append(f'        <REPLACE TEXTURE="{escape(tex)}" NEWTEXTURE="{escape(tex)}" />')
        for tex, new_tex in (extra_replaces or []):
            reps.append(f'        <REPLACE TEXTURE="{escape(tex)}" NEWTEXTURE="{escape(new_tex)}" />')
        cond_blocks.append(f'    <CONDITION LIVERY="{lid}">')
        cond_blocks.extend(reps)
        cond_blocks.append('    </CONDITION>')

    return "\n".join([
        '<?xml version="1.0" encoding="utf-8" ?>',
        '<REPLACEMENT_SYSTEM>',
        '    <CONFIG>',
        '        <ALLOWUSEROVERRIDES VALUE="1" />',
        f'        <USEROVERRIDESFILE VALUE="Vehicles\\Textures\\CustomLiveries\\Overrides\\{ck}\\{ck}.xml" />',
        '    </CONFIG>',
        '    <BASELIVERIES>',
        '        <BASELIVERY NAME="Default">',
        *base_reps,
        '        </BASELIVERY>',
        '    </BASELIVERIES>',
        '    <INPUTS>',
        f'        <INPUT NAME="LIVERY" OPTIONS="{len(liveries)}" />',
        '        <INPUT NAME="TIRE" OPTIONS="6" />',
        '        <INPUT NAME="DIRTTYPE" OPTIONS="3" />',
        '    </INPUTS>',
        '    <NAMES INPUT="LIVERY">',
        *name_lines,
        '    </NAMES>',
        '    <NAMES INPUT="TIRE">',
        '        <NAME TIRE="1" NAME="Soft" />',
        '        <NAME TIRE="2" NAME="Medium" />',
        '        <NAME TIRE="3" NAME="Hard" />',
        '        <NAME TIRE="4" NAME="Intermediate" />',
        '        <NAME TIRE="5" NAME="Wet" />',
        '        <NAME TIRE="6" NAME="Extreme" />',
        '    </NAMES>',
        '    <NAMES INPUT="DIRTTYPE">',
        '        <NAME DIRTTYPE="1" NAME="Dirt" />',
        '        <NAME DIRTTYPE="2" NAME="Snow" />',
        '        <NAME DIRTTYPE="3" NAME="Mud" />',
        '    </NAMES>',
        *cond_blocks,
        '</REPLACEMENT_SYSTEM>',
        '',
    ])


# ------------------------------------------------------------------ Surgical patchers for donor `.vhf`
def vhf_append_objects(vhf_text: str, extra_objects: list) -> tuple[str, int]:
    """Append additional `<MATRIX>` + `<NODE type="OBJECT"|"LOD">` entries to an existing donor `.vhf` XML.

    Used when a high-poly KN5 car (>65,535 vertices) splits BODY or INTERIOR_CPIT across multiple `.meb` files.
    Each item in `extra_objects`:
      {'name', 'filename', 'sphere', 'offset'=(0,0,0), 'quat'=(0,0,0,1), 'userflags'=112,
       'lods'=[{'name','filename','sphere','dmg_filename'?}] (optional)}
    """
    if not extra_objects:
        return vhf_text, 0
    # Find highest existing MATRIX id
    mids = [int(m) for m in re.findall(r'<MATRIX\s+id="(\d+)"', vhf_text)]
    next_id = (max(mids) + 1) if mids else 1

    blocks = []
    for item in extra_objects:
        mid = next_id
        next_id += 1
        off = item.get("offset", (0.0, 0.0, 0.0))
        quat = item.get("quat", (0.0, 0.0, 0.0, 1.0))
        uflags = int(item.get("userflags", 112))
        blocks.append(
            f'        <MATRIX id="{mid}" Offset="{_fmt_vec3(off)}" Orientation="{_fmt_quat(quat)}" Scale="1.000000" parent="0" />'
        )
        if item.get("lods"):
            lods = item["lods"]
            grp_sph = None
            for ld in lods:
                grp_sph = _union_sphere(grp_sph, ld["sphere"])
            grp_sph = grp_sph or (0.0, 0.0, 0.0, 1.0)
            blocks.append(f'        <NODE type="LOD" Name="{escape(item["name"])}" MatrixNumber="{mid}" subobjects="{len(lods)}">')
            blocks.append(f'            {_fmt_sphere(grp_sph)}')
            for ld in lods:
                if ld.get("dmg_filename"):
                    blocks.append(f'            <NODE type="DAMAGE" Name="{escape(ld["name"])}" MatrixNumber="{mid}" subobjects="2">')
                    blocks.append(f'                {_fmt_sphere(ld["sphere"])}')
                    blocks.append(f'                <NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                    blocks.append(f'                    <RESOURCE Filename="{escape(ld["filename"])}" />')
                    blocks.append(f'                    {_fmt_sphere(ld["sphere"])}')
                    blocks.append('                </NODE>')
                    blocks.append(f'                <NODE type="OBJECT" Name="{escape(ld["name"])}_dmg" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                    blocks.append(f'                    <RESOURCE Filename="{escape(ld["dmg_filename"])}" />')
                    blocks.append(f'                    {_fmt_sphere(ld["sphere"])}')
                    blocks.append('                </NODE>')
                    blocks.append('            </NODE>')
                else:
                    blocks.append(f'            <NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                    blocks.append(f'                <RESOURCE Filename="{escape(ld["filename"])}" />')
                    blocks.append(f'                {_fmt_sphere(ld["sphere"])}')
                    blocks.append('            </NODE>')
            blocks.append(f'            <CONTROL Distances="{"0 " * len(lods)}" />')
            blocks.append('        </NODE>')
        else:
            sph = item["sphere"]
            blocks.append(f'        <NODE type="OBJECT" Name="{escape(item["name"])}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
            blocks.append(f'            <RESOURCE Filename="{escape(item["filename"])}" />')
            blocks.append(f'            {_fmt_sphere(sph)}')
            blocks.append('        </NODE>')

    insertion = "\n".join(blocks) + "\n"
    # Insert immediately before the final </NODE> closing Root
    idx = vhf_text.rfind("</NODE>")
    if idx == -1:
        return vhf_text, 0
    new_text = vhf_text[:idx] + insertion + vhf_text[idx:]

    # Increment Root matrices="..." and subobjects="..."
    added = len(extra_objects)
    def bump_root(m):
        tag = m.group(0)
        tag = re.sub(r'matrices="(\d+)"', lambda x: f'matrices="{int(x.group(1)) + added}"', tag)
        tag = re.sub(r'subobjects="(\d+)"', lambda x: f'subobjects="{int(x.group(1)) + added}"', tag)
        return tag
    new_text = re.sub(r'<NODE\s+type="HIERARCHY"[^>]*>', bump_root, new_text, count=1)
    return new_text, added


def vhf_update_steering_matrix(vhf_text: str, offset_ams2, quat_xyzw) -> tuple[str, int]:
    """Update the `<MATRIX>` belonging to `STEERINGWHEEL` nodes in `.vhf` / `*_cockpit.vhf`."""
    mids = set()
    for m in re.finditer(r'<NODE\s+type="\w+"\s+Name="([^"]*STEERINGWHEEL[^"]*)"\s+MatrixNumber="(\d+)"', vhf_text, re.I):
        if m.group(2) != "0":
            mids.add(m.group(2))
    if not mids:
        return vhf_text, 0
    changed = 0
    def repl(m):
        nonlocal changed
        if m.group(1) not in mids:
            return m.group(0)
        changed += 1
        return f'<MATRIX id="{m.group(1)}" Offset="{_fmt_vec3(offset_ams2)}" Orientation="{_fmt_quat(quat_xyzw)}"'
    out = re.sub(
        r'<MATRIX\s+id="(\d+)"\s+Offset="[^"]+"\s+Orientation="[^"]+"',
        repl, vhf_text,
    )
    return out, changed
