"""Binary reader and CSP encryption detector for Assetto Corsa `.kn5` files (versions 5 & 6).

Format (Kunos Simulazioni / ksEditor):
  - Header: magic `b'sc6969'` (6B), i32 version (5 or 6), [if v>=6: i32 unknown]
  - Textures: i32 count, each { i32 active, str name, [if active>0: i32 len, bytes data] }
  - Materials: i32 count, each {
      str name, str shader, u8 blend_mode (0=opaque,1=alphaBlend,2=alphaToCoverage),
      u8 alpha_tested, [if v>=5: i32 depth_mode], i32 prop_count * (str, f1, f2, f3, f4),
      i32 tex_map_count * (str slot_name, i32 slot_idx, str tex_name)
    }
  - Node tree (recursive):
      i32 node_class (1=Dummy, 2=Mesh, 3=SkinnedMesh), str name, i32 child_count, u8 active
      - Dummy:  16 floats (4x4 row-major transform matrix: row-vector v * M)
      - Mesh:   u8 cast_shadows, u8 is_visible, u8 is_transparent, i32 vcount,
                vcount * 44B (pos3f, nrm3f, uv2f, tan3f), i32 icount, icount * u16,
                i32 mat_id, i32 layer, f32 lod_in, f32 lod_out, f32 bsphere[4], u8 is_renderable
      - SkinnedMesh: u8*3, i32 bone_count * (str name, 16f matrix), i32 vcount,
                vcount * 76B (pos3f, nrm3f, uv2f, tan3f, weights4f, indices4f),
                i32 icount, icount * u16, i32 mat_id, i32 layer, f32 lod_in, f32 lod_out

AC coordinate convention (verified empirically vs AMS 2):
  +X = car left, +Y = up, +Z = car FRONT (left-handed).
  UV0 v is stored as `-v_fbx` (mostly in [-1, 0]); in DirectX WRAP space `v_d3d = v_kn5 + 1.0`.
"""
from dataclasses import dataclass, field
import os
import struct
from pathlib import Path

import numpy as np


class Kn5Error(ValueError):
    pass


class Kn5EncryptedError(Kn5Error):
    """Raised when a `.kn5` file is protected by CSP / Content Manager encryption."""

    def __init__(self, message: str, reasons=None):
        super().__init__(message)
        self.reasons = list(reasons or [])


@dataclass
class Kn5Texture:
    name: str
    active: int
    data: bytes
    orig_size: int = 0

    @property
    def kind(self) -> str:
        h = self.data[:8]
        if h[:4] == b"DDS ":
            return "DDS"
        if h[:4] == b"\x89PNG":
            return "PNG"
        if h[:2] == b"\xff\xd8":
            return "JPG"
        return "EMPTY" if not self.data else "OTHER"


@dataclass
class Kn5Material:
    index: int
    name: str
    shader: str
    blend_mode: int
    alpha_tested: int
    depth_mode: int
    props: dict       # name -> (f1, (f2..), (f3..), (f4..))
    tex_maps: list    # [(slot_name, slot_idx, tex_name), ...]

    def tex(self, slot_name: str):
        for sn, _, tn in self.tex_maps:
            if sn == slot_name:
                return tn
        return None

    def prop1(self, name: str, default: float = 0.0) -> float:
        v = self.props.get(name)
        return float(v[0]) if v is not None else float(default)

    def prop3(self, name: str, default=(0.0, 0.0, 0.0)):
        v = self.props.get(name)
        return tuple(float(x) for x in v[2]) if v is not None else tuple(default)

    @property
    def alpha_blend_mode(self) -> int:
        return int(self.blend_mode)

    @property
    def ks_alpha_ref(self) -> float:
        return self.prop1("ksAlphaRef", 0.5)

    @property
    def is_strictly_opaque(self) -> bool:
        return int(self.blend_mode) == 0 and int(self.alpha_tested) == 0


@dataclass
class Kn5Node:
    index: int
    parent: int | None
    depth: int
    node_class: int   # 1=Dummy, 2=Mesh, 3=SkinnedMesh
    name: str
    active: bool
    children: list = field(default_factory=list)
    local_matrix: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float64))
    world_matrix: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float64))
    # Mesh / SkinnedMesh fields
    cast_shadows: bool = True
    is_visible: bool = True
    is_transparent: bool = False
    is_renderable: bool = True
    mat_id: int = -1
    layer: int = 0
    lod_in: float = 0.0
    lod_out: float = 0.0
    bsphere: tuple = (0.0, 0.0, 0.0, 0.0)
    bones: list = field(default_factory=list)  # [(name, 4x4 matrix)]
    # Geometry arrays (local space; populated for class 2 & 3)
    pos: np.ndarray | None = None     # (V, 3) float32
    nrm: np.ndarray | None = None     # (V, 3) float32
    uv: np.ndarray | None = None      # (V, 2) float32
    tan: np.ndarray | None = None     # (V, 3) float32
    indices: np.ndarray | None = None  # (I,) uint16

    @property
    def num_verts(self) -> int:
        return 0 if self.pos is None else len(self.pos)

    @property
    def num_tris(self) -> int:
        return 0 if self.indices is None else len(self.indices) // 3


@dataclass
class Kn5File:
    path: Path
    version: int
    unknown: int | None
    textures: list          # [Kn5Texture]
    textures_by_name: dict  # lower name -> Kn5Texture
    materials: list         # [Kn5Material]
    nodes: list             # [Kn5Node]
    remaining_bytes: int
    trailer_head: bytes
    encryption: dict        # {'encrypted': bool, 'reasons': [...], 'winding_ratio': float}
    y_offset_applied: float = 0.0

    def ancestors(self, node: Kn5Node):
        out = []
        p = node.parent
        while p is not None:
            n = self.nodes[p]
            out.append(n)
            p = n.parent
        return out

    def ancestor_names(self, node: Kn5Node):
        return [a.name for a in self.ancestors(node)]

    def mesh_nodes(self, include_skinned: bool = True):
        cls = (2, 3) if include_skinned else (2,)
        return [n for n in self.nodes if n.node_class in cls and n.num_tris > 0]

    def find_dummy(self, *names_upper):
        for target in names_upper:
            tu = target.upper()
            for n in self.nodes:
                if n.node_class == 1 and n.name.upper() == tu:
                    return n
        return None

    def world_positions(self, node: Kn5Node) -> np.ndarray:
        """Transform mesh-local vertices to AC world car space (row-vector v * M_world)."""
        m = node.world_matrix
        return (node.pos.astype(np.float64) @ m[:3, :3] + m[3, :3]).astype(np.float32)

    def world_normals(self, node: Kn5Node) -> np.ndarray:
        """Transform mesh-local normals to AC world car space using inverse-transpose."""
        r = node.world_matrix[:3, :3]
        try:
            inv_t = np.linalg.inv(r).T
        except np.linalg.LinAlgError:
            inv_t = np.eye(3, dtype=np.float64)
        nrm = node.nrm.astype(np.float64) @ inv_t
        ln = np.linalg.norm(nrm, axis=1, keepdims=True)
        ln[ln < 1e-12] = 1.0
        return (nrm / ln).astype(np.float32)

    def global_aabb(self):
        lo = np.full(3, 1e9, dtype=np.float64)
        hi = np.full(3, -1e9, dtype=np.float64)
        for n in self.mesh_nodes():
            if not n.active or not n.is_visible:
                continue
            wp = self.world_positions(n)
            if len(wp):
                lo = np.minimum(lo, wp.min(axis=0))
                hi = np.maximum(hi, wp.max(axis=0))
        if lo[0] > hi[0]:
            return ([-1.0, 0.0, -2.2], [1.0, 1.3, 2.2])
        return lo.tolist(), hi.tolist()

    def apply_vertical_offset(self, target_offset: float) -> float:
        """Shift all world transforms vertically so total applied Y offset equals `target_offset` (idempotent)."""
        delta = float(target_offset) - float(self.y_offset_applied)
        if abs(delta) < 1e-7:
            return float(self.y_offset_applied)
        for n in self.nodes:
            n.world_matrix = n.world_matrix.copy()
            n.world_matrix[3, 1] += delta
            if n.parent is None:
                n.local_matrix = n.local_matrix.copy()
                n.local_matrix[3, 1] += delta
            if len(n.bsphere) == 4:
                n.bsphere = (n.bsphere[0], n.bsphere[1] + delta, n.bsphere[2], n.bsphere[3])
        self.y_offset_applied = float(target_offset)
        return self.y_offset_applied


class _Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.mv = memoryview(data)
        self.p = 0
        self.n = len(data)

    def read(self, k: int) -> bytes:
        if k < 0 or self.p + k > self.n:
            raise Kn5Error(f"Unexpected EOF reading {k} bytes at offset {self.p} (size {self.n})")
        s = self.d[self.p:self.p + k]
        self.p += k
        return s

    def view(self, k: int) -> memoryview:
        if k < 0 or self.p + k > self.n:
            raise Kn5Error(f"Unexpected EOF reading {k} bytes at offset {self.p} (size {self.n})")
        v = self.mv[self.p:self.p + k]
        self.p += k
        return v

    def u8(self) -> int:
        v = self.d[self.p]
        self.p += 1
        return v

    def i32(self) -> int:
        v, = struct.unpack_from("<i", self.d, self.p)
        self.p += 4
        return v

    def f32(self) -> float:
        v, = struct.unpack_from("<f", self.d, self.p)
        self.p += 4
        return v

    def f32n(self, k: int) -> tuple:
        v = struct.unpack_from(f"<{k}f", self.d, self.p)
        self.p += 4 * k
        return v

    def s(self) -> str:
        ln = self.i32()
        if ln < 0 or ln > 4096:
            raise Kn5Error(f"Invalid KN5 string length {ln} at offset {self.p - 4}")
        return self.read(ln).decode("utf-8", "replace")


_V44 = np.dtype([
    ("pos", "<f4", 3),
    ("nrm", "<f4", 3),
    ("uv", "<f4", 2),
    ("tan", "<f4", 3),
])
_V76 = np.dtype([
    ("pos", "<f4", 3),
    ("nrm", "<f4", 3),
    ("uv", "<f4", 2),
    ("tan", "<f4", 3),
    ("weights", "<f4", 4),
    ("indices", "<f4", 4),
])


def _check_encryption(textures, nodes, remaining, trailer_head) -> dict:
    """Detect CSP / Content Manager KN5 encryption cleanly (without attempting decryption)."""
    active_tex = [t for t in textures if t.active > 0]
    tiny_tex = [t for t in active_tex if 0 < (t.orig_size or len(t.data)) < 1024]
    has_placeholder_tex = len(active_tex) >= 8 and len(tiny_tex) >= int(len(active_tex) * 0.85)

    # Winding entropy check: clean KN5 meshes satisfy (b-a)x(c-a) . n_a > 0 for ~97-100% of triangles;
    # CSP vertex-scrambled meshes yield ~50/50 random signs.
    pos_dot = neg_dot = 0
    for n in nodes:
        if n.node_class != 2 or n.num_tris == 0:
            continue
        t = n.indices.reshape(-1, 3)
        if len(t) > 120:
            step = max(1, len(t) // 120)
            t = t[::step]
        ok = (t[:, 0] < n.num_verts) & (t[:, 1] < n.num_verts) & (t[:, 2] < n.num_verts)
        t = t[ok]
        if not len(t):
            continue
        p0, p1, p2 = n.pos[t[:, 0]], n.pos[t[:, 1]], n.pos[t[:, 2]]
        n0 = n.nrm[t[:, 0]]
        cr = np.cross(p1 - p0, p2 - p0)
        d = np.sum(cr * n0, axis=1)
        pos_dot += int(np.sum(d > 1e-9))
        neg_dot += int(np.sum(d < -1e-9))
    tot = pos_dot + neg_dot
    neg_ratio = (neg_dot / tot) if tot else 0.0
    has_scrambled_geom = (tot >= 500 and neg_ratio > 0.35)

    reasons = []
    if remaining > 16:
        # Clean decrypted files (e.g. AC_CENTRALE_DECRYPT watermark = 19 bytes) often append a small tag
        # at EOF without CSP's `acd.checksum` payload, while having clean textures and unscrambled winding.
        is_known_decrypt_tag = trailer_head.startswith(b"AC_CENTRALE_DECRYPT") and remaining <= 64
        is_benign_tag = (
            remaining <= 64
            and b"acd.checksum" not in trailer_head
            and not has_placeholder_tex
            and not has_scrambled_geom
        )
        if b"acd.checksum" in trailer_head:
            reasons.append(f"CSP encrypted trailer detected (`acd.checksum`, {remaining:,} extra bytes)")
        elif not is_known_decrypt_tag and not is_benign_tag:
            reasons.append(f"Unexpected trailing payload ({remaining:,} extra bytes after node tree)")

    if has_placeholder_tex:
        reasons.append(
            f"Placeholder textures detected ({len(tiny_tex)}/{len(active_tex)} active textures are < 1 KB dummy images)"
        )

    if has_scrambled_geom:
        reasons.append(
            f"Scrambled/obfuscated mesh geometry detected (inverted triangle winding ratio = {neg_ratio:.1%})"
        )

    return {
        "encrypted": bool(reasons),
        "reasons": reasons,
        "tiny_textures": len(tiny_tex),
        "active_textures": len(active_tex),
        "winding_neg_ratio": round(neg_ratio, 4),
    }


def parse_kn5(path, *, allow_encrypted: bool = False, load_textures: bool = True) -> Kn5File:
    """Parse an Assetto Corsa `.kn5` file (v5 or v6) into a `Kn5File` object.

    Raises `Kn5EncryptedError` if CSP encryption is detected (unless `allow_encrypted=True`).
    """
    p = Path(path)
    data = p.read_bytes()
    r = _Reader(data)
    magic = r.read(6)
    if magic != b"sc6969":
        raise Kn5EncryptedError(
            f"{p.name}: invalid KN5 magic {magic!r} (file may be encrypted or not a KN5)",
            reasons=[f"Invalid magic header: {magic!r}"],
        )
    ver = r.i32()
    if ver not in (5, 6):
        raise Kn5Error(f"{p.name}: unsupported KN5 version {ver} (expected 5 or 6)")
    unk = r.i32() if ver >= 6 else None

    # 1. Textures
    tex_count = r.i32()
    textures = []
    tex_by_name = {}
    for _ in range(tex_count):
        active = r.i32()
        tname = r.s()
        tdata = b""
        tlen = 0
        if active > 0:
            tlen = r.i32()
            if load_textures:
                tdata = r.read(tlen)
            else:
                tdata = r.read(min(tlen, 148))
                if tlen > 148:
                    r.p += (tlen - 148)
        tex = Kn5Texture(name=tname, active=active, data=tdata, orig_size=tlen)
        textures.append(tex)
        tex_by_name[tname.lower()] = tex

    # 2. Materials
    mat_count = r.i32()
    materials = []
    for mi in range(mat_count):
        mname = r.s()
        shader = r.s()
        blend = r.u8()
        alpha_tested = r.u8()
        depth_mode = r.i32() if ver >= 5 else 0
        pcount = r.i32()
        props = {}
        for _ in range(pcount):
            pname = r.s()
            v1 = r.f32()
            v2 = r.f32n(2)
            v3 = r.f32n(3)
            v4 = r.f32n(4)
            props[pname] = (v1, v2, v3, v4)
        tcount = r.i32()
        tmaps = []
        for _ in range(tcount):
            slot_name = r.s()
            slot_idx = r.i32()
            tex_name = r.s()
            tmaps.append((slot_name, slot_idx, tex_name))
        materials.append(Kn5Material(mi, mname, shader, blend, alpha_tested, depth_mode, props, tmaps))

    # 3. Node tree
    nodes = []
    id4 = np.eye(4, dtype=np.float64)

    def read_node(parent_idx, depth, parent_world):
        nclass = r.i32()
        nname = r.s()
        ccount = r.i32()
        active = bool(r.u8())
        idx = len(nodes)
        node = Kn5Node(idx, parent_idx, depth, nclass, nname, active)
        if parent_idx is not None:
            nodes[parent_idx].children.append(idx)

        cur_world = parent_world
        if nclass == 1:
            lm = np.array(r.f32n(16), dtype=np.float64).reshape(4, 4)
            node.local_matrix = lm
            cur_world = lm @ parent_world
            node.world_matrix = cur_world
        elif nclass == 2:
            node.cast_shadows = bool(r.u8())
            node.is_visible = bool(r.u8())
            node.is_transparent = bool(r.u8())
            vcount = r.i32()
            verts = np.frombuffer(r.view(vcount * 44), dtype=_V44)
            node.pos = verts["pos"].copy()
            node.nrm = verts["nrm"].copy()
            node.uv = verts["uv"].copy()
            node.tan = verts["tan"].copy()
            icount = r.i32()
            node.indices = np.frombuffer(r.view(icount * 2), dtype="<u2").copy()
            node.mat_id = r.i32()
            node.layer = r.i32()
            node.lod_in = r.f32()
            node.lod_out = r.f32()
            node.bsphere = r.f32n(4)
            node.is_renderable = bool(r.u8())
            node.world_matrix = cur_world
        elif nclass == 3:
            node.cast_shadows = bool(r.u8())
            node.is_visible = bool(r.u8())
            node.is_transparent = bool(r.u8())
            bcount = r.i32()
            bones = []
            for _ in range(bcount):
                bname = r.s()
                bmat = np.array(r.f32n(16), dtype=np.float64).reshape(4, 4)
                bones.append((bname, bmat))
            node.bones = bones
            vcount = r.i32()
            verts = np.frombuffer(r.view(vcount * 76), dtype=_V76)
            node.pos = verts["pos"].copy()
            node.nrm = verts["nrm"].copy()
            node.uv = verts["uv"].copy()
            node.tan = verts["tan"].copy()
            icount = r.i32()
            node.indices = np.frombuffer(r.view(icount * 2), dtype="<u2").copy()
            node.mat_id = r.i32()
            node.layer = r.i32()
            node.lod_in = r.f32()
            node.lod_out = r.f32()
            node.world_matrix = cur_world
        else:
            raise Kn5Error(f"Unknown KN5 node class {nclass} on {nname!r} at offset {r.p}")

        nodes.append(node)
        for _ in range(ccount):
            read_node(idx, depth + 1, cur_world)

    read_node(None, 0, id4)
    rem = r.n - r.p
    tail_head = data[r.p:r.p + 64]
    enc = _check_encryption(textures, nodes, rem, tail_head)

    kf = Kn5File(
        path=p, version=ver, unknown=unk,
        textures=textures, textures_by_name=tex_by_name,
        materials=materials, nodes=nodes,
        remaining_bytes=rem, trailer_head=tail_head,
        encryption=enc,
    )
    if enc["encrypted"] and not allow_encrypted:
        raise Kn5EncryptedError(
            f"{p.name} is encrypted (CSP KN5 protection): " + "; ".join(enc["reasons"]),
            reasons=enc["reasons"],
        )
    return kf


def _recompute_world_matrices(nodes: list):
    """Recompute world_matrix for every node in parent-before-child order."""
    id4 = np.eye(4, dtype=np.float64)
    for n in nodes:
        if n.parent is None:
            if n.node_class == 1:
                n.world_matrix = n.local_matrix.copy()
            else:
                n.world_matrix = id4.copy()
        else:
            pw = nodes[n.parent].world_matrix
            if n.node_class == 1:
                n.world_matrix = n.local_matrix @ pw
            else:
                n.world_matrix = pw.copy()


def apply_model_replacements(kn5: Kn5File, ac_data: dict | None, log=None) -> dict:
    """Apply CSP `[MODEL_REPLACEMENT_*]` `HIDE` and `INSERT` rules to an in-memory `Kn5File`."""
    import fnmatch

    csp = (ac_data or {}).get("csp") or {}
    reps = csp.get("model_replacements") or []
    summary = {"hidden": 0, "inserted_files": [], "inserted_nodes": 0}
    if not reps or not kn5.nodes:
        return summary

    car_dir = Path((ac_data or {}).get("car_dir") or kn5.path.parent)
    kn5_name_l = kn5.path.name.lower()
    kn5_stem_l = kn5.path.stem.lower()

    def _hide_subtree(idx: int):
        nd = kn5.nodes[idx]
        if nd.active or nd.is_visible:
            summary["hidden"] += 1
        nd.active = False
        nd.is_visible = False
        for ch in nd.children:
            _hide_subtree(ch)

    for rep in reps:
        fpat = (rep.get("file") or "").strip().lower()
        if fpat and fpat != "*" and fpat != kn5_name_l and Path(fpat).stem != kn5_stem_l:
            if not fnmatch.fnmatch(kn5_name_l, fpat):
                continue

        # 1. HIDE nodes (case-insensitive exact or glob)
        for pat in rep.get("hide") or []:
            pl = pat.strip().lower()
            if not pl:
                continue
            for n in kn5.nodes:
                nl = n.name.lower()
                if nl == pl or ("*" in pl or "?" in pl) and fnmatch.fnmatch(nl, pl):
                    _hide_subtree(n.index)

        # 2. INSERT external .kn5 subtree
        ins_name = (rep.get("insert") or "").strip()
        if not ins_name:
            continue
        ins_path = None
        for cand in (
            car_dir / ins_name,
            car_dir / "extension" / ins_name,
            kn5.path.parent / ins_name,
        ):
            if cand.is_file():
                ins_path = cand
                break
        if ins_path is None:
            continue
        try:
            ins_kf = parse_kn5(ins_path, allow_encrypted=False, load_textures=True)
        except Exception as exc:
            if log:
                log(f"aviso: CSP INSERT '{ins_name}' omitido ({exc})")
            continue

        # Merge textures & remap materials
        for tex in ins_kf.textures:
            if tex.name.lower() not in kn5.textures_by_name:
                kn5.textures.append(tex)
                kn5.textures_by_name[tex.name.lower()] = tex
        mat_remap = {}
        for mi, mat in enumerate(ins_kf.materials):
            new_mi = len(kn5.materials)
            mat.index = new_mi
            kn5.materials.append(mat)
            mat_remap[mi] = new_mi

        # Find target parent dummy (INSERT_IN) or root
        parent_idx = 0
        ins_in = (rep.get("insert_in") or "").strip()
        if ins_in:
            target = kn5.find_dummy(ins_in.upper())
            if target is None:
                target = next((n for n in kn5.nodes if n.name.lower() == ins_in.lower()), None)
            if target is not None:
                parent_idx = target.index

        # Build wrapper dummy if OFFSET/SCALE given
        off = rep.get("offset") or (0.0, 0.0, 0.0)
        scl = rep.get("scale", 1.0)
        if isinstance(scl, (int, float)):
            scl3 = (float(scl), float(scl), float(scl))
        else:
            scl3 = (float(scl[0]), float(scl[1]), float(scl[2]))
        has_xform = any(abs(float(x)) > 1e-6 for x in off) or any(abs(s - 1.0) > 1e-6 for s in scl3)
        attach_idx = parent_idx
        if has_xform:
            w_idx = len(kn5.nodes)
            w_mat = np.eye(4, dtype=np.float64)
            w_mat[0, 0], w_mat[1, 1], w_mat[2, 2] = scl3
            w_mat[3, :3] = [float(off[0]), float(off[1]), float(off[2])]
            wrapper = Kn5Node(
                index=w_idx, parent=parent_idx, depth=kn5.nodes[parent_idx].depth + 1,
                node_class=1, name=f"CSP_INSERT_{ins_kf.path.stem}", active=True,
                local_matrix=w_mat,
            )
            kn5.nodes.append(wrapper)
            kn5.nodes[parent_idx].children.append(w_idx)
            attach_idx = w_idx

        # Clone nodes from ins_kf (skipping ins_kf root dummy index 0)
        if ins_kf.nodes:
            idx_map = {}
            start_children = ins_kf.nodes[0].children if len(ins_kf.nodes) > 1 else [0]
            queue = [(c, attach_idx) for c in start_children]
            while queue:
                src_i, dst_par = queue.pop(0)
                sn = ins_kf.nodes[src_i]
                new_i = len(kn5.nodes)
                idx_map[src_i] = new_i
                cloned = Kn5Node(
                    index=new_i, parent=dst_par, depth=kn5.nodes[dst_par].depth + 1,
                    node_class=sn.node_class, name=sn.name, active=sn.active,
                    children=[], local_matrix=sn.local_matrix.copy(), world_matrix=sn.world_matrix.copy(),
                    cast_shadows=sn.cast_shadows, is_visible=sn.is_visible,
                    is_transparent=sn.is_transparent, is_renderable=sn.is_renderable,
                    mat_id=mat_remap.get(sn.mat_id, sn.mat_id), layer=sn.layer,
                    lod_in=sn.lod_in, lod_out=sn.lod_out, bsphere=sn.bsphere,
                    bones=list(sn.bones),
                    pos=sn.pos.copy() if sn.pos is not None else None,
                    nrm=sn.nrm.copy() if sn.nrm is not None else None,
                    uv=sn.uv.copy() if sn.uv is not None else None,
                    tan=sn.tan.copy() if sn.tan is not None else None,
                    indices=sn.indices.copy() if sn.indices is not None else None,
                )
                kn5.nodes.append(cloned)
                kn5.nodes[dst_par].children.append(new_i)
                summary["inserted_nodes"] += 1
                for ch in sn.children:
                    queue.append((ch, new_i))
        summary["inserted_files"].append(ins_path.name)

    if summary["inserted_nodes"] > 0:
        _recompute_world_matrices(kn5.nodes)
    return summary


def resolve_material_csp_overrides(kn5: Kn5File, ac_data: dict | None) -> dict:
    """Resolve CSP `[SHADER_REPLACEMENT_*]` and `[MATERIAL_ADJUSTMENT_*]` rules per `mat_id`."""
    import fnmatch

    csp = (ac_data or {}).get("csp") or {}
    sreps = csp.get("shader_replacements") or []
    madjs = csp.get("material_adjustments") or []
    if not sreps and not madjs:
        return {}

    mat_nodes = {}
    for n in kn5.mesh_nodes(include_skinned=True):
        mat_nodes.setdefault(n.mat_id, []).append(n.name.lower())

    def _matches(rule_names: list[str], candidate: str) -> bool:
        cl = candidate.lower()
        for pat in rule_names:
            pl = pat.strip().lower()
            if not pl:
                continue
            if cl == pl or (("*" in pl or "?" in pl) and fnmatch.fnmatch(cl, pl)):
                return True
        return False

    out = {}
    for mid, mat in enumerate(kn5.materials):
        ov = {"shader": "", "props": {}, "textures": {}, "double_sided": None, "cull_mode": None, "blend_mode": None, "alpha_tested": None}
        matched = False
        nnames = mat_nodes.get(mid, [])
        for rec in sreps:
            r_mats = rec.get("materials") or []
            r_meshes = rec.get("meshes") or []
            hit = (r_mats and _matches(r_mats, mat.name)) or (r_meshes and any(_matches(r_meshes, nn) for nn in nnames))
            if not hit:
                continue
            matched = True
            if rec.get("shader"):
                ov["shader"] = rec["shader"]
            ov["props"].update(rec.get("props") or {})
            ov["textures"].update(rec.get("textures") or {})
            if rec.get("double_sided") is not None:
                ov["double_sided"] = rec["double_sided"]
            if rec.get("cull_mode"):
                ov["cull_mode"] = rec["cull_mode"]
            if rec.get("blend_mode") is not None:
                ov["blend_mode"] = rec["blend_mode"]
            if rec.get("alpha_tested") is not None:
                ov["alpha_tested"] = rec["alpha_tested"]
        for rec in madjs:
            r_mats = rec.get("materials") or []
            r_meshes = rec.get("meshes") or []
            hit = (r_mats and _matches(r_mats, mat.name)) or (r_meshes and any(_matches(r_meshes, nn) for nn in nnames))
            if not hit:
                continue
            matched = True
            ov["props"].update(rec.get("props") or {})
        if matched:
            out[mid] = ov
    return out


def inspect_kn5(path, ac_dir=None) -> dict:
    """Fast diagnostic summary of a `.kn5` file (safe to run even on encrypted files)."""
    from . import ac_data as ac_mod, kn5_classify

    p_orig = Path(path)
    ac_root = Path(ac_dir) if ac_dir else p_orig.parent
    acd = ac_mod.load_ac_data(ac_root)
    p, lod_redirected = ac_mod.resolve_primary_kn5(p_orig, ac_root, ac_data=acd)
    kf = parse_kn5(p, allow_encrypted=True, load_textures=False)
    if not kf.encryption["encrypted"]:
        apply_model_replacements(kf, acd)
    skins = ac_mod.list_ac_skins(ac_root, [t.name for t in kf.textures])
    ac_lods = ac_mod.discover_ac_lod_kn5s(p, ac_root, ac_data=acd)
    meshes = kf.mesh_nodes()
    tot_v = sum(n.num_verts for n in meshes)
    tot_t = sum(n.num_tris for n in meshes)
    lo, hi = kf.global_aabb()
    shaders = {}
    for m in kf.materials:
        shaders[m.shader] = shaders.get(m.shader, 0) + 1

    out = {
        "file": str(p),
        "requested_file": str(p_orig),
        "lod_redirected": lod_redirected,
        "name": p.stem,
        "size_mb": round(p.stat().st_size / 1e6, 2),
        "version": kf.version,
        "encrypted": kf.encryption["encrypted"],
        "encryption": kf.encryption,
        "textures": len(kf.textures),
        "materials": len(kf.materials),
        "nodes": len(kf.nodes),
        "meshes": len(meshes),
        "skinned_meshes": sum(1 for n in meshes if n.node_class == 3),
        "total_verts": tot_v,
        "total_tris": tot_t,
        "aabb_ac": {"min": [round(x, 3) for x in lo], "max": [round(x, 3) for x in hi],
                    "size": [round(hi[i] - lo[i], 3) for i in range(3)]},
        "shaders": shaders,
        "ac_data_found": acd.get("found_files", []),
        "ac_lods": ac_lods,
        "skins": skins,
        "csp_summary": {
            "model_replacements": len((acd.get("csp") or {}).get("model_replacements", [])),
            "shader_replacements": len((acd.get("csp") or {}).get("shader_replacements", [])),
            "material_adjustments": len((acd.get("csp") or {}).get("material_adjustments", [])),
            "emissives": len((acd.get("csp") or {}).get("emissives", [])),
            "displays": len((acd.get("csp") or {}).get("displays", [])),
        },
    }
    if not kf.encryption["encrypted"]:
        plan = kn5_classify.classify_kn5(kf, ac_data=acd)
        lo, hi = kf.global_aabb()
        out["aabb_ac"] = {
            "min": [round(x, 3) for x in lo],
            "max": [round(x, 3) for x in hi],
            "size": [round(hi[i] - lo[i], 3) for i in range(3)],
        }
        out["ground_y_offset"] = round(plan.ground_y_offset, 4)
        out["classification"] = plan.summary()
    return out
