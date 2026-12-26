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


def _lod_distances_str(n_lods: int, distances=None) -> str:
    """Format `<CONTROL Distances="..." />` string cleanly (preserving 1-LOD `'0 '` and 2-LOD `'350 0 '`)."""
    if n_lods <= 1:
        return "0 "
    if distances and len(distances) >= n_lods:
        vals = [int(round(float(d))) for d in distances[:n_lods]]
        vals[-1] = 0
        return " ".join(str(v) for v in vals) + " "
    if n_lods == 2:
        return "350 0 "
    if n_lods == 3:
        return "350 120 0 "
    if n_lods == 4:
        return "350 120 45 0 "
    step = 350.0 / float(n_lods)
    vals = [max(10, int(round(350.0 - i * step))) for i in range(n_lods - 1)] + [0]
    return " ".join(str(v) for v in vals) + " "


def _emit_lod_entry(lines: list, ld: dict, mid: int, uflags: int, indent: str = "            "):
    """Emit either a single OBJECT/DAMAGE entry or multi-part split MEBs under the same parent MATRIX."""
    parts = ld.get("parts")
    if parts and len(parts) > 1:
        sph = ld["sphere"]
        lines.append(f'{indent}<NODE type="HIERARCHY" Name="{escape(ld["name"])}" MatrixNumber="{mid}" subobjects="{len(parts)}">')
        lines.append(f'{indent}    {_fmt_sphere(sph)}')
        for pi, part in enumerate(parts, start=1):
            pname = part.get("name") or f'{ld["name"]}_{pi}'
            psph = part.get("sphere") or sph
            if part.get("dmg_filename"):
                lines.append(f'{indent}    <NODE type="DAMAGE" Name="{escape(pname)}" MatrixNumber="{mid}" subobjects="2">')
                lines.append(f'{indent}        {_fmt_sphere(psph)}')
                lines.append(f'{indent}        <NODE type="OBJECT" Name="{escape(pname)}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                lines.append(f'{indent}            <RESOURCE Filename="{escape(part["filename"])}" />')
                lines.append(f'{indent}            {_fmt_sphere(psph)}')
                lines.append(f'{indent}        </NODE>')
                lines.append(f'{indent}        <NODE type="OBJECT" Name="{escape(pname)}_dmg" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                lines.append(f'{indent}            <RESOURCE Filename="{escape(part["dmg_filename"])}" />')
                lines.append(f'{indent}            {_fmt_sphere(psph)}')
                lines.append(f'{indent}        </NODE>')
                lines.append(f'{indent}    </NODE>')
            else:
                lines.append(f'{indent}    <NODE type="OBJECT" Name="{escape(pname)}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
                lines.append(f'{indent}        <RESOURCE Filename="{escape(part["filename"])}" />')
                lines.append(f'{indent}        {_fmt_sphere(psph)}')
                lines.append(f'{indent}    </NODE>')
        lines.append(f'{indent}</NODE>')
        return

    if ld.get("dmg_filename"):
        lines.append(f'{indent}<NODE type="DAMAGE" Name="{escape(ld["name"])}" MatrixNumber="{mid}" subobjects="2">')
        lines.append(f'{indent}    {_fmt_sphere(ld["sphere"])}')
        lines.append(f'{indent}    <NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
        lines.append(f'{indent}        <RESOURCE Filename="{escape(ld["filename"])}" />')
        lines.append(f'{indent}        {_fmt_sphere(ld["sphere"])}')
        lines.append(f'{indent}    </NODE>')
        lines.append(f'{indent}    <NODE type="OBJECT" Name="{escape(ld["name"])}_dmg" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
        lines.append(f'{indent}        <RESOURCE Filename="{escape(ld["dmg_filename"])}" />')
        lines.append(f'{indent}        {_fmt_sphere(ld["sphere"])}')
        lines.append(f'{indent}    </NODE>')
        lines.append(f'{indent}</NODE>')
    else:
        lines.append(f'{indent}<NODE type="OBJECT" Name="{escape(ld["name"])}" MatrixNumber="{mid}" instances="1" userflags="{uflags}">')
        lines.append(f'{indent}    <RESOURCE Filename="{escape(ld["filename"])}" />')
        lines.append(f'{indent}    {_fmt_sphere(ld["sphere"])}')
        lines.append(f'{indent}</NODE>')


# ------------------------------------------------------------------ Standalone XML builders
def build_exterior_vhf(car_name: str, groups: list) -> str:
    """Build a complete standalone `<car>.vhf` XML from structured LOD/OBJECT group dicts.

    Each item in `groups`:
      {
        'name': 'CAR_BODY_LOD0',
        'offset': (x, y, z), 'quat': (x, y, z, w), 'scale': 1.0,
        'userflags': 112,
        'distances': [350, 120, 0] (optional),
        'lods': [
            {'name': 'CAR_BODY_LODA', 'filename': 'vehicles\\car\\car_body_loda.meb',
             'sphere': (cx,cy,cz,r), 'dmg_filename': 'vehicles\\car\\car_body_loda_dmg.meb' (optional),
             'parts': [{'name','filename','sphere','dmg_filename'?}, ...] (optional)},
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
    n_subobjects = 0
    for g in groups:
        lods = g["lods"]
        if (
            len(lods) == 1
            and lods[0].get("parts")
            and len(lods[0]["parts"]) > 1
            and (g.get("flat_shared_matrix") or "STEERINGWHEEL" in str(g.get("name", "")).upper())
        ):
            n_subobjects += len(lods[0]["parts"])
        else:
            n_subobjects += 1

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<CAR Name="{escape(car_name)}" ExporterVersion="ams2kit-kn5 v1.0">',
        f'    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="{n_mats}" subobjects="{n_subobjects}">',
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
        if (
            len(lods) == 1
            and lods[0].get("parts")
            and len(lods[0]["parts"]) > 1
            and (g.get("flat_shared_matrix") or "STEERINGWHEEL" in str(g.get("name", "")).upper())
        ):
            parts = lods[0]["parts"]
            base_lod0 = g["name"]
            base_pref = re.sub(r"_LOD0$", "", base_lod0, flags=re.I)
            dists = _lod_distances_str(1, g.get("distances"))
            for pi, pt in enumerate(parts, start=1):
                lod0_nm = base_lod0 if pi == 1 else f"{base_pref}_P{pi}_LOD0"
                loda_nm = f"{base_pref}_LODA" if pi == 1 else f"{base_pref}_P{pi}_LODA"
                pt_entry = {**pt, "name": loda_nm}
                psph = pt.get("sphere") or grp_sph
                lines.append(f'        <NODE type="LOD" Name="{escape(lod0_nm)}" MatrixNumber="{idx}" subobjects="1">')
                lines.append(f'            {_fmt_sphere(psph)}')
                _emit_lod_entry(lines, pt_entry, idx, uflags, indent="            ")
                lines.append(f'            <CONTROL Distances="{dists}" />')
                lines.append('        </NODE>')
        else:
            lines.append(f'        <NODE type="LOD" Name="{escape(g["name"])}" MatrixNumber="{idx}" subobjects="{len(lods)}">')
            lines.append(f'            {_fmt_sphere(grp_sph)}')
            for ld in lods:
                _emit_lod_entry(lines, ld, idx, uflags, indent="            ")
            dists = _lod_distances_str(len(lods), g.get("distances"))
            lines.append(f'            <CONTROL Distances="{dists}" />')
            lines.append('        </NODE>')

    lines.append('    </NODE>')
    lines.append('</CAR>')
    lines.append('')
    return "\n".join(lines)


def build_cockpit_vhf(car_name: str, objects: list) -> str:
    """Build a complete standalone `<car>_cockpit.vhf` XML.

    Each item in `objects`:
      {'name', 'filename', 'sphere', 'offset', 'quat', 'scale', 'userflags', 'dmg_filename' (optional), 'parts' (optional)}
    """
    root_sph = None
    for o in objects:
        off = o.get("offset", (0.0, 0.0, 0.0))
        s = o["sphere"]
        root_sph = _union_sphere(root_sph, (s[0] + off[0], s[1] + off[1], s[2] + off[2], s[3]))
    root_sph = root_sph or (0.0, 0.7, 0.0, 2.5)

    def _is_flat_shared(obj: dict) -> bool:
        pts = obj.get("parts")
        return bool(pts and len(pts) > 1 and (obj.get("flat_shared_matrix") or "STEERINGWHEEL" in str(obj.get("name", "")).upper()))

    n_mats = 1 + len(objects)
    n_subobjects = sum(len(o["parts"]) if _is_flat_shared(o) else 1 for o in objects)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<CAR Name="{escape(car_name)}_Cockpit" ExporterVersion="ams2kit-kn5 v1.0">',
        f'    <NODE type="HIERARCHY" Name="Root" MatrixNumber="0" matrices="{n_mats}" subobjects="{n_subobjects}">',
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
        if _is_flat_shared(o):
            parts = o["parts"]
            base_nm = o["name"]
            base_pref = re.sub(r"_CPIT$", "", base_nm, flags=re.I)
            for pi, pt in enumerate(parts, start=1):
                pnm = base_nm if pi == 1 else f"{base_pref}_P{pi}_CPIT"
                pt_entry = {**pt, "name": pnm}
                _emit_lod_entry(lines, pt_entry, idx, uflags, indent="        ")
        else:
            _emit_lod_entry(lines, o, idx, uflags, indent="        ")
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
        tag = "BODY" if i == 1 else f"BODY_{i}"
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
            dists = _lod_distances_str(len(lods), item.get("distances"))
            blocks.append(f'            <CONTROL Distances="{dists}" />')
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


def find_donor_driver_pos_ams2(vhf_text: str) -> tuple[float, float, float] | None:
    """Extract the `<MATRIX Offset="...">` of a donor `DRIVER`/`HEAD` root node from a `.vhf` if present."""
    if not vhf_text:
        return None
    mids = []
    for m in re.finditer(r'<NODE\b[^>]*\bName="([^"]*(?:DRIVER|HEAD)[^"]*)"[^>]*\bMatrixNumber="(\d+)"', vhf_text, re.I):
        if m.group(2) != "0":
            mids.append(m.group(2))
    if not mids:
        return None
    want = mids[0]
    mm = re.search(rf'<MATRIX\s+id="{want}"\s+Offset="([^"]+)"', vhf_text)
    if not mm:
        return None
    vals = [float(v) for v in mm.group(1).split()[:3]]
    return (vals[0], vals[1], vals[2]) if len(vals) == 3 else None


def find_donor_steering_node_prefix(vhf_text: str) -> str | None:
    """Extract the exact donor animated steering wheel node prefix (e.g. `STOCK_CRUZE_23_STEERINGWHEEL` or
    `FV10_G3_STEERINGWHEEL_2`) from a donor `.vhf` so AMS 2's steering animation controller binds to it!"""
    if not vhf_text:
        return None
    for m in re.finditer(r'<NODE\b[^>]*\bName="([^"]*STEERINGWHEEL[^"]*)"', vhf_text, re.I):
        nm = m.group(1)
        pref = re.sub(r"_(?:LOD[0A-D]|CPIT)(?:_DMG)?$", "", nm, flags=re.I)
        if pref:
            return pref
    return None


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


def _quat_rotate(q, v):
    x, y, z, w = q
    tx = 2.0 * (y * v[2] - z * v[1])
    ty = 2.0 * (z * v[0] - x * v[2])
    tz = 2.0 * (x * v[1] - y * v[0])
    return (
        v[0] + w * tx + y * tz - z * ty,
        v[1] + w * ty + z * tx - x * tz,
        v[2] + w * tz + x * ty - y * tx,
    )


def recompute_vhf_spheres(vhf_text: str, meb_spheres: dict[str, tuple], *, min_radius_by_pattern: dict | None = None) -> tuple[str, int]:
    """Recompute `<SPHERE>` bounds for OBJECT nodes (from `meb_spheres`) and propagate union bounds to parents & Root."""
    lines = vhf_text.split("\n")
    mats = {}
    for m in re.finditer(r'<MATRIX\s+id="(\d+)"\s+Offset="([^"]+)"\s+Orientation="([^"]+)"[^>]*?(?:parent="(\d+)")?\s*/>', vhf_text):
        mats[m.group(1)] = (
            [float(v) for v in m.group(2).split()[:3]],
            [float(v) for v in m.group(3).split()[:4]],
            m.group(4),
        )

    spheres_l = {k.lower(): tuple(float(x) for x in v) for k, v in (meb_spheres or {}).items()}
    min_pats = [(k.lower(), float(v)) for k, v in (min_radius_by_pattern or {}).items()]

    root = {"children": [], "sphere": None, "line": None, "type": "ROOT", "name": "", "matrix": "0", "res": None}
    stack = [root]
    sph_re = re.compile(r'<SPHERE\s+Centre="([^"]+)"\s+Radius="([^"]+)"\s*/>')
    for i, line in enumerate(lines):
        st = line.strip()
        m = re.match(r'<NODE\s+type="(\w+)"\s+Name="([^"]*)"[^>]*?MatrixNumber="(\d+)"', st)
        if m and not st.endswith("/>"):
            node = {
                "type": m.group(1), "name": m.group(2), "matrix": m.group(3),
                "children": [], "sphere": None, "line": None, "res": None,
            }
            stack[-1]["children"].append(node)
            stack.append(node)
            continue
        if st.startswith("</NODE>") and len(stack) > 1:
            stack.pop()
            continue
        cur = stack[-1]
        r = re.match(r'<RESOURCE\s+Filename="([^"]+)"', st)
        if r:
            cur["res"] = r.group(1).lower()
        sm = sph_re.search(st)
        if sm and cur["line"] is None and cur is not root:
            c = [float(v) for v in sm.group(1).split()[:3]]
            cur["sphere"] = (c[0], c[1], c[2], float(sm.group(2)))
            cur["line"] = i

    changed = 0

    def walk(node):
        nonlocal changed
        for ch in node["children"]:
            walk(ch)
        if node["line"] is None:
            return
        cur = node["sphere"]
        new_s = None
        if node["type"] == "OBJECT" and node["res"]:
            hit = spheres_l.get(node["res"]) or spheres_l.get(node["res"].rsplit("\\", 1)[-1])
            if hit is not None:
                new_s = hit
        for ch in node["children"]:
            cs = ch["sphere"]
            if cs is None:
                continue
            if ch["matrix"] != node["matrix"]:
                mt = mats.get(ch["matrix"])
                if mt:
                    off, quat, _ = mt
                    rc = _quat_rotate(quat, cs[:3])
                    cs = (rc[0] + off[0], rc[1] + off[1], rc[2] + off[2], cs[3])
            new_s = _union_sphere(new_s, cs)
        if new_s is None:
            new_s = cur
        if new_s is not None and min_pats:
            nl = (node["name"] + " " + (node["res"] or "")).lower()
            for pat, rmin in min_pats:
                if pat in nl and new_s[3] < rmin:
                    new_s = (new_s[0], new_s[1], new_s[2], rmin)
        if new_s is not None and new_s[3] <= 1e-4:
            new_s = (new_s[0], new_s[1], new_s[2], 0.05)
        if new_s is not None and (cur is None or any(abs(new_s[k] - cur[k]) > 1e-5 for k in range(4))):
            node["sphere"] = new_s
            lines[node["line"]] = re.sub(sph_re, _fmt_sphere(new_s), lines[node["line"]], count=1)
            changed += 1

    walk(root)
    return "\n".join(lines), changed


def vhf_update_node_translation(vhf_text: str, node_name_or_regex: str, new_offset_ams2) -> tuple[str, int]:
    """Update `<MATRIX Offset="...">` for matching `<NODE>` entries while preserving orientation and animation `userflags`."""
    pat = re.compile(node_name_or_regex, re.I)
    mids = set()
    for m in re.finditer(r'<NODE\s+type="\w+"\s+Name="([^"]+)"\s+MatrixNumber="(\d+)"', vhf_text):
        if m.group(2) != "0" and pat.search(m.group(1)):
            mids.add(m.group(2))
    if not mids:
        return vhf_text, 0
    changed = 0

    def repl(m):
        nonlocal changed
        if m.group(1) not in mids:
            return m.group(0)
        changed += 1
        return f'<MATRIX id="{m.group(1)}" Offset="{_fmt_vec3(new_offset_ams2)}"'

    out = re.sub(r'<MATRIX\s+id="(\d+)"\s+Offset="[^"]+"', repl, vhf_text)
    return out, changed


def vhf_reposition_light_locators(vhf_text: str, front_lamps: list, rear_lamps: list) -> tuple[str, int]:
    """Reposition donor light/flare/beam locators (`LIGHTGLOWS_F/R`, `HEADLIGHT_L/R`, `BRAKE*`, `TAIL*`, `RAIN*`) to KN5 centroids."""
    changed = 0

    def _avg_pos(items, pred=None):
        pts = [x["pos_ams2"] for x in (items or []) if x.get("pos_ams2") and (pred is None or pred(x))]
        if not pts:
            return None
        n = float(len(pts))
        return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n, sum(p[2] for p in pts) / n)

    rules = [
        (r"HEADLIGHT_L|BEAM_L|FLARE_FL", _avg_pos(front_lamps, lambda x: x["pos_ams2"][0] >= 0.0)),
        (r"HEADLIGHT_R|BEAM_R|FLARE_FR", _avg_pos(front_lamps, lambda x: x["pos_ams2"][0] < 0.0)),
        (r"BRAKE.*_L|TAIL.*_L|FLARE_RL", _avg_pos(rear_lamps, lambda x: x["pos_ams2"][0] >= 0.0)),
        (r"BRAKE.*_R|TAIL.*_R|FLARE_RR", _avg_pos(rear_lamps, lambda x: x["pos_ams2"][0] < 0.0)),
        (r"RAINLIGHT|RAIN_LIGHT", _avg_pos(rear_lamps, lambda x: "RAIN" in str(x.get("kind", "")).upper())),
    ]
    cur = vhf_text
    for rx, pos in rules:
        if pos is not None:
            cur, c = vhf_update_node_translation(cur, rx, pos)
            changed += c
    return cur, changed


def vhf_preserve_rig_locators(
    donor_vhf_text: str,
    target_vhf_text: str,
    *,
    steer_pose=None,
    driver_offset=None,
) -> tuple[str, int]:
    """Ensure donor driver/camera/gearshift/steering locators keep their exact names & `userflags` in `target_vhf_text`."""
    if not donor_vhf_text or not target_vhf_text:
        return target_vhf_text, 0
    import xml.etree.ElementTree as ET

    changed = 0
    cur = target_vhf_text

    if steer_pose is not None:
        cur, c = vhf_update_steering_matrix(cur, steer_pose[0], steer_pose[1])
        changed += c

    if driver_offset is not None:
        dx, dy, dz = (float(driver_offset[0]), float(driver_offset[1]), float(driver_offset[2]))
        if abs(dx) + abs(dy) + abs(dz) > 1e-5:
            drv_mids = set()
            for m in re.finditer(r'<NODE\s+type="\w+"\s+Name="([^"]*(?:DRIVER|CAMERA|HEAD|EYE)[^"]*)"\s+MatrixNumber="(\d+)"', cur, re.I):
                if m.group(2) != "0":
                    drv_mids.add(m.group(2))
            if drv_mids:
                def shift_drv(m):
                    nonlocal changed
                    if m.group(1) not in drv_mids:
                        return m.group(0)
                    ox, oy, oz = (float(v) for v in m.group(2).split()[:3])
                    changed += 1
                    return f'<MATRIX id="{m.group(1)}" Offset="{ox + dx:.6f} {oy + dy:.6f} {oz + dz:.6f}"'
                cur = re.sub(r'<MATRIX\s+id="(\d+)"\s+Offset="([^"]+)"', shift_drv, cur)

    # Preserve non-mesh rig/locator nodes (NULL/LOCATOR/EMPTY or DRIVER/GEARSHIFT/CAMERA/HEAD/EYE/MIRROR_CAM)
    # that were in the donor .vhf but omitted when generating target_vhf_text.
    try:
        d_root_el = ET.fromstring(donor_vhf_text)
        hier = d_root_el.find("NODE")
    except ET.ParseError:
        hier = None

    if hier is not None:
        d_mats = {}
        for mel in hier.findall("MATRIX"):
            d_mats[mel.attrib.get("id", "0")] = (
                [float(v) for v in mel.attrib.get("Offset", "0 0 0").split()[:3]],
                [float(v) for v in mel.attrib.get("Orientation", "0 0 0 1").split()[:4]],
                float(mel.attrib.get("Scale", "1.0")),
            )
        existing_names = {n.lower() for n in re.findall(r'<NODE\b[^>]*\bName="([^"]+)"', cur)}
        mids = [int(m) for m in re.findall(r'<MATRIX\s+id="(\d+)"', cur)]
        next_id = (max(mids) + 1) if mids else 1
        rig_rx = re.compile(r"(?:DRIVER|GEARSHIFT|CAMERA|HEAD|EYE|MIRROR_CAM)", re.I)
        drv_shift_rx = re.compile(r"(?:DRIVER|CAMERA|HEAD|EYE)", re.I)
        skip_meb_rx = re.compile(r"(?:body|display|tacho|gauge|interior|wheel|wing|bonnet|window|light)", re.I)
        blocks = []
        added_nodes = 0
        added_mats = 0

        for child in hier.findall("NODE"):
            ctype = (child.attrib.get("type") or "").upper()
            cname = child.attrib.get("Name") or ""
            if not cname or cname.lower() in existing_names:
                continue
            res_files = [r.attrib.get("Filename", "") for r in child.iter("RESOURCE")]
            if any(rf.lower().endswith(".meb") and skip_meb_rx.search(rf) for rf in res_files):
                continue
            if ctype not in ("NULL", "LOCATOR", "EMPTY", "DUMMY") and not (rig_rx.search(cname) and not res_files):
                continue

            mid_orig = child.attrib.get("MatrixNumber", "0")
            new_mid = next_id
            next_id += 1
            off, quat, scale = d_mats.get(mid_orig, ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], 1.0))
            off = list(off)
            if driver_offset is not None and drv_shift_rx.search(cname):
                off[0] += float(driver_offset[0])
                off[1] += float(driver_offset[1])
                off[2] += float(driver_offset[2])
            blocks.append(
                f'        <MATRIX id="{new_mid}" Offset="{_fmt_vec3(off)}" Orientation="{_fmt_quat(quat)}" Scale="{scale:.6f}" parent="0" />'
            )
            added_mats += 1

            cloned = ET.fromstring(ET.tostring(child, encoding="unicode"))
            for el in cloned.iter("NODE"):
                if el.attrib.get("MatrixNumber") == mid_orig or el is cloned:
                    el.set("MatrixNumber", str(new_mid))
            xml_str = "\n".join("        " + ln for ln in ET.tostring(cloned, encoding="unicode").splitlines())
            blocks.append(xml_str)
            existing_names.add(cname.lower())
            added_nodes += 1

        if blocks:
            idx = cur.rfind("</NODE>")
            if idx != -1:
                cur = cur[:idx] + "\n".join(blocks) + "\n" + cur[idx:]
                cur = re.sub(
                    r'<NODE\s+type="HIERARCHY"[^>]*>',
                    lambda m: re.sub(
                        r'subobjects="(\d+)"', lambda x: f'subobjects="{int(x.group(1)) + added_nodes}"',
                        re.sub(r'matrices="(\d+)"', lambda x: f'matrices="{int(x.group(1)) + added_mats}"', m.group(0)),
                    ),
                    cur,
                    count=1,
                )
                changed += added_nodes

    return cur, changed


_INSTRUMENT_INCLUDE_RX = re.compile(
    r"(?:display|motec|lcd|mfd|racelogic|laptime|shift[_-]?led|rpm[_-]?led|led[_-]?bar|"
    r"shiftlight|flag|marshal|tacho|gauge|dial[_-]?(?:rpm|speed|oil|water|fuel|temp|boost|gear)?|"
    r"needle|speedo|rev[_-]?counter|gear[_-]?ind)",
    re.I,
)
_INSTRUMENT_EXCLUDE_RX = re.compile(
    r"(?:mirror|body|bonnet|wing|window|windscreen|wheel|tyre|tire|disc|caliper|"
    r"steeringwheel|steer_wheel|interior|cockpit_shell|cockpit_tub|cockpit_dash|"
    r"dashboard_housing|dash_housing|dash_trim|dash_panel|dash_bezel|console|"
    r"chassis|driver|helmet|headlight|taillight|brakelight|lightglow|shadow|wiper)",
    re.I,
)


def _classify_instrument_category(name: str, res_files: list[str]) -> str | None:
    """Return instrument category (`display`, `racelogic`, `leds`, `flags`, `needle`) or None."""
    joined = (name + " " + " ".join(res_files)).lower()
    if _INSTRUMENT_EXCLUDE_RX.search(name) and not _INSTRUMENT_INCLUDE_RX.search(name):
        return None
    if not _INSTRUMENT_INCLUDE_RX.search(joined):
        return None
    if any(k in joined for k in ("racelogic", "laptime", "delta_box")):
        return "racelogic"
    if any(k in joined for k in ("needle", "dial_", "dial", "tacho", "speedo", "gauge", "rev_counter")):
        if not any(k in joined for k in ("display", "motec", "lcd")):
            return "needle"
    if any(k in joined for k in ("rpm_led", "shift_led", "led_bar", "shiftlight", "shift_light", "leds")):
        return "leds"
    if any(k in joined for k in ("flag", "marshal")):
        return "flags"
    return "display"


def vhf_preserve_donor_instruments(
    donor_cpit_vhf_text: str,
    target_cpit_vhf_text: str,
    *,
    car_folder: str = "",
    donor_folder: str = "",
    display_anchor_ams2: tuple[float, float, float] | None = None,
    display_radius_m: float | None = None,
    attach_to_steer: bool = False,
    steer_pivot_ams2: tuple[float, float, float] | None = None,
    analog_anchors_ams2: dict[str, tuple[float, float, float]] | None = None,
    is_fully_digital: bool = False,
    include_needles: bool = True,
    z_nudge_m: float = 0.0015,
) -> tuple[str, list[dict]]:
    """Preserve functional donor cockpit instrument nodes (Motec/LCD, Racelogic, LEDs, Flags, Needles)
    with their original `.meb` UVs & `.bmt` shader bindings, transplanting & scaling their 3D `<MATRIX>`
    onto the target AC dash/display plane (+1.5 mm toward camera to avoid z-fighting).

    Works on BOTH `CPIT` (`*_cockpit.vhf`) and `LODA` (`*.vhf`). When `attach_to_steer=True` and a
    `STEERINGWHEEL` node exists in `target_cpit_vhf_text`, parents display/LED nodes to that steering
    wheel's matrix so they rotate with the wheel!
    """
    if not donor_cpit_vhf_text or not target_cpit_vhf_text:
        return target_cpit_vhf_text, []
    import xml.etree.ElementTree as ET

    try:
        d_root_el = ET.fromstring(donor_cpit_vhf_text)
        hier = d_root_el.find("NODE")
    except ET.ParseError:
        return target_cpit_vhf_text, []
    if hier is None:
        return target_cpit_vhf_text, []

    d_mats = {}
    for mel in hier.findall("MATRIX"):
        d_mats[mel.attrib.get("id", "0")] = (
            [float(v) for v in mel.attrib.get("Offset", "0 0 0").split()[:3]],
            [float(v) for v in mel.attrib.get("Orientation", "0 0 0 1").split()[:4]],
            float(mel.attrib.get("Scale", "1.0")),
        )

    # First pass: collect candidate donor instrument nodes and find donor's primary display centroid & radius
    candidates = []
    donor_disp_ref = None
    donor_disp_rad = None
    for child in hier.findall("NODE"):
        cname = child.attrib.get("Name") or ""
        res_files = [r.attrib.get("Filename", "") for r in child.iter("RESOURCE") if r.attrib.get("Filename")]
        if not res_files:
            continue
        cat = _classify_instrument_category(cname, res_files)
        if not cat:
            continue
        if cat == "needle" and not include_needles:
            continue
        mid_orig = child.attrib.get("MatrixNumber", "0")
        off, quat, scale = d_mats.get(mid_orig, ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], 1.0))
        sph_el = child.find("SPHERE")
        sph_c = [float(v) for v in sph_el.attrib.get("Centre", "0 0 0").split()[:3]] if sph_el is not None else [0.0, 0.0, 0.0]
        sph_r = float(sph_el.attrib.get("Radius", "0.0")) if sph_el is not None else 0.0
        world_est = (off[0] + sph_c[0], off[1] + sph_c[1], off[2] + sph_c[2])
        candidates.append((child, cname, cat, mid_orig, list(off), list(quat), float(scale), res_files, world_est, sph_r))
        if cat == "display" and donor_disp_ref is None:
            donor_disp_ref = world_est
            donor_disp_rad = sph_r

    if not candidates:
        return target_cpit_vhf_text, []

    # Compute display translation delta & uniform scale strictly matching AC screen area
    disp_delta = None
    disp_scale_mult = 1.0
    if display_anchor_ams2 is not None:
        ax, ay, az = (
            float(display_anchor_ams2[0]),
            float(display_anchor_ams2[1]),
            float(display_anchor_ams2[2]) + float(z_nudge_m),
        )
        if donor_disp_ref is not None:
            disp_delta = (ax - donor_disp_ref[0], ay - donor_disp_ref[1], az - donor_disp_ref[2])
        else:
            disp_delta = (ax, ay, az)
    if display_radius_m and donor_disp_rad and donor_disp_rad > 0.01:
        disp_scale_mult = max(0.25, min(float(display_radius_m) / float(donor_disp_rad), 2.5))

    # Optional steering wheel parent MatrixNumber for on-wheel displays (CPIT & LODA)
    steer_parent_mid = None
    if attach_to_steer:
        m_sw = re.search(r'<NODE\b[^>]*\bName="[^"]*STEERINGWHEEL[^"]*"[^>]*\bMatrixNumber="(\d+)"', target_cpit_vhf_text, re.I)
        if m_sw and m_sw.group(1) != "0":
            steer_parent_mid = m_sw.group(1)

    analog_map = {k.lower(): tuple(float(x) for x in v) for k, v in (analog_anchors_ams2 or {}).items()}
    existing_names = {n.lower() for n in re.findall(r'<NODE\b[^>]*\bName="([^"]+)"', target_cpit_vhf_text)}
    mids = [int(m) for m in re.findall(r'<MATRIX\s+id="(\d+)"', target_cpit_vhf_text)]
    next_id = (max(mids) + 1) if mids else 1

    blocks = []
    preserved = []
    added_nodes = 0
    added_mats = 0
    cf_low = car_folder.strip("\\/").lower()
    df_low = donor_folder.strip("\\/").lower()

    for child, cname, cat, mid_orig, off, quat, scale, res_files, world_est, _sph_r in candidates:
        if cname.lower() in existing_names:
            continue
        new_off = list(off)
        new_scale = float(scale)
        parent_id = "0"
        hidden = False

        if cat == "needle":
            matched_pos = None
            cl = cname.lower()
            for ak, apos in analog_map.items():
                if ak in cl or (ak == "rpm" and ("rpm" in cl or "tacho" in cl)) or (ak == "speed" and "speed" in cl):
                    matched_pos = apos
                    break
            if matched_pos is not None:
                new_off = [matched_pos[0], matched_pos[1], matched_pos[2] + float(z_nudge_m)]
            elif is_fully_digital and not analog_map:
                # Hide unused analog needle cleanly out of sight without breaking cockpit.bin gauge links
                new_off = [0.0, -100.0, 0.0]
                hidden = True
            elif disp_delta is not None:
                new_off = [off[0] + disp_delta[0], off[1] + disp_delta[1], off[2] + disp_delta[2]]
        else:
            if disp_delta is not None:
                new_off = [off[0] + disp_delta[0], off[1] + disp_delta[1], off[2] + disp_delta[2]]
            if cat in ("display", "leds", "flags"):
                new_scale = float(scale) * disp_scale_mult
            if steer_parent_mid is not None and cat in ("display", "leds", "flags"):
                parent_id = steer_parent_mid
                if steer_pivot_ams2 is not None:
                    new_off = [
                        new_off[0] - float(steer_pivot_ams2[0]),
                        new_off[1] - float(steer_pivot_ams2[1]),
                        new_off[2] - float(steer_pivot_ams2[2]),
                    ]

        new_mid = next_id
        next_id += 1
        blocks.append(
            f'        <MATRIX id="{new_mid}" Offset="{_fmt_vec3(new_off)}" Orientation="{_fmt_quat(quat)}" Scale="{new_scale:.6f}" parent="{parent_id}" />'
        )
        added_mats += 1

        cloned = ET.fromstring(ET.tostring(child, encoding="unicode"))
        for el in cloned.iter("NODE"):
            if el.attrib.get("MatrixNumber") == mid_orig or el is cloned:
                el.set("MatrixNumber", str(new_mid))

        remapped_mebs = []
        orig_mebs = []
        for rel_el in cloned.iter("RESOURCE"):
            orig_fn = rel_el.attrib.get("Filename", "")
            if not orig_fn:
                continue
            orig_mebs.append(orig_fn)
            fn_norm = orig_fn.replace("/", "\\")
            if cf_low and df_low and cf_low != df_low:
                parts = fn_norm.split("\\")
                if len(parts) >= 3 and parts[0].lower() == "vehicles" and parts[1].lower() == df_low:
                    parts[1] = car_folder
                    fn_norm = "\\".join(parts)
                    rel_el.set("Filename", fn_norm)
            remapped_mebs.append(fn_norm)

        xml_str = "\n".join("        " + ln for ln in ET.tostring(cloned, encoding="unicode").splitlines())
        blocks.append(xml_str)
        existing_names.add(cname.lower())
        added_nodes += 1
        preserved.append({
            "name": cname,
            "category": cat,
            "orig_meb_files": orig_mebs,
            "meb_files": remapped_mebs,
            "pos_ams2": tuple(round(x, 4) for x in new_off),
            "scale": round(new_scale, 4),
            "parent": parent_id,
            "hidden": hidden,
            "bmts": [],
        })

    cur = target_cpit_vhf_text
    if blocks:
        idx = cur.rfind("</NODE>")
        if idx != -1:
            cur = cur[:idx] + "\n".join(blocks) + "\n" + cur[idx:]
            cur = re.sub(
                r'<NODE\s+type="HIERARCHY"[^>]*>',
                lambda m: re.sub(
                    r'subobjects="(\d+)"', lambda x: f'subobjects="{int(x.group(1)) + added_nodes}"',
                    re.sub(r'matrices="(\d+)"', lambda x: f'matrices="{int(x.group(1)) + added_mats}"', m.group(0)),
                ),
                cur,
                count=1,
            )

    return cur, preserved
