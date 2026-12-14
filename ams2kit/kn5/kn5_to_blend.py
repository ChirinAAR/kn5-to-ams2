"""Optional Blender bridge for `.kn5` (Option A fallback): converts an unencrypted `.kn5` into
a `.blend` oriented in `ams2kit`'s Blender coordinate convention `(x, -z, y)` (pure +90 deg X rotation,
det = +1, NO winding flip) with unpacked textures and an auto-generated `fit_config.json`.
"""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .. import game
from . import ac_data as ac_mod, kn5_classify, kn5_read

_BLENDER_BUILDER_CODE = r'''
import json, os, sys
import bpy
import numpy as np

job = json.loads(open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8").read())
bpy.ops.wm.read_factory_settings(use_empty=True)

mat_map = {}
for m in job["materials"]:
    bm = bpy.data.materials.new(m["name"])
    bm.use_nodes = True
    bsdf = bm.node_tree.nodes.get("Principled BSDF")
    if bsdf and m.get("diffuse_file") and os.path.exists(m["diffuse_file"]):
        tex = bm.node_tree.nodes.new("ShaderNodeTexImage")
        try:
            tex.image = bpy.data.images.load(m["diffuse_file"])
            bm.node_tree.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        except Exception:
            pass
    mat_map[m["id"]] = bm

colls = {}
def get_coll(name):
    if name not in colls:
        c = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(c)
        colls[name] = c
    return colls[name]

for item in job["meshes"]:
    z = np.load(item["npz"])
    pos = z["pos"]
    tris = z["tris"]
    uv = z["uv"]
    me = bpy.data.meshes.new(item["name"])
    me.from_pydata(pos.tolist(), [], tris.tolist())
    me.update()
    if len(uv) == len(pos) and len(me.loops):
        uvl = me.uv_layers.new(name="UVMap")
        lv = np.zeros(len(me.loops), dtype=np.int32)
        me.loops.foreach_get("vertex_index", lv)
        uvl.data.foreach_set("uv", uv[lv].ravel().astype(np.float32))
    bm = mat_map.get(item["mat_id"])
    if bm is not None:
        me.materials.append(bm)
    obj = bpy.data.objects.new(item["name"], me)
    obj["kn5_role"] = item["role"]
    if item.get("light_kind"):
        obj["kn5_light_kind"] = item["light_kind"]
    get_coll(item["role"]).objects.link(obj)

bpy.ops.wm.save_as_mainfile(filepath=job["out_blend"])
open(job["result"], "w", encoding="utf-8").write(json.dumps({"ok": True, "objects": len(job["meshes"])}))
'''


def export_kn5_to_blend(kn5_path, out_blend, *, ac_dir=None, overrides=None, blender_exe=None, log=print) -> dict:
    """Export an AC `.kn5` to an editable `.blend` in `ams2kit`'s `(x, -z, y)` Blender convention."""
    exe = str(blender_exe or game.find_blender() or "")
    if not exe:
        raise FileNotFoundError("Blender not found (use Direct KN5 mode without Blender, or set Blender path in Setup)")

    kp = Path(kn5_path)
    out_b = Path(out_blend).resolve()
    out_b.parent.mkdir(parents=True, exist_ok=True)
    tex_dir = out_b.parent / f"{out_b.stem}_textures"
    tex_dir.mkdir(parents=True, exist_ok=True)

    kn5 = kn5_read.parse_kn5(kp)
    acd = ac_mod.load_ac_data(ac_dir or kp.parent)
    plan = kn5_classify.classify_kn5(kn5, ac_data=acd, overrides=overrides)

    # Unpack textures
    tex_paths = {}
    for t in kn5.textures:
        if t.data:
            dst = tex_dir / Path(t.name).name
            dst.write_bytes(t.data)
            tex_paths[t.name.lower()] = str(dst)

    work = Path(tempfile.mkdtemp(prefix="ams2kn5bl_"))
    try:
        mesh_jobs = []
        for idx, a in enumerate(plan.assignments):
            if a.role == "SKIP":
                continue
            node = kn5.nodes[a.node_idx]
            wp = kn5.world_positions(node).astype(np.float64)
            # Pure +90 deg X rotation AC (x, y, z) -> Blender (x, -z, y), det = +1 (no winding flip!)
            bl_pos = np.stack([wp[:, 0], -wp[:, 2], wp[:, 1]], axis=-1).astype(np.float32)
            # AC v_kn5 = -v_fbx -> Blender V-up is -v_kn5!
            bl_uv = np.stack([node.uv[:, 0], -node.uv[:, 1]], axis=-1).astype(np.float32)
            tris = node.indices.astype(np.int32).reshape(-1, 3)
            npz = work / f"m_{idx}.npz"
            np.savez(npz, pos=bl_pos, tris=tris, uv=bl_uv)
            mesh_jobs.append({
                "name": f"{a.node_name}_{idx}",
                "role": a.role,
                "light_kind": a.light_kind,
                "mat_id": a.mat_id,
                "npz": str(npz),
            })

        mats_meta = []
        for m in kn5.materials:
            td = m.tex("txDiffuse")
            mats_meta.append({
                "id": m.index,
                "name": m.name,
                "diffuse_file": tex_paths.get(td.lower()) if td else None,
            })

        script = work / "build_kn5_blend.py"
        script.write_text(_BLENDER_BUILDER_CODE, encoding="utf-8")
        res_file = work / "result.json"
        job_file = work / "job.json"
        job_file.write_text(json.dumps({
            "out_blend": str(out_b),
            "result": str(res_file),
            "materials": mats_meta,
            "meshes": mesh_jobs,
        }), encoding="utf-8")

        log(f"launching headless Blender to write {out_b.name}...")
        p = subprocess.run(
            [exe, "--factory-startup", "--disable-autoexec", "-b", "--python-exit-code", "1", "--python", str(script), "--", str(job_file)],
            capture_output=True, text=True, timeout=1800, errors="replace",
        )
        if p.returncode != 0 or not res_file.exists():
            raise RuntimeError("Blender KN5 export failed:\n" + "\n".join((p.stdout + "\n" + p.stderr).splitlines()[-30:]))
        res = json.loads(res_file.read_text(encoding="utf-8"))
        res["blend"] = str(out_b)
        res["textures_dir"] = str(tex_dir)
        res["classification"] = plan.summary()
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)
