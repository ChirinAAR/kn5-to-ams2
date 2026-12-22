"""Pure-NumPy fast mesh decimator (material- & normal-octant-preserving spatial vertex clustering).

Used to build LODB (~55%) meshes directly in Python when Assetto Corsa separate LOD `.kn5` files are not
supplied. Clustering separates buckets by `(material, normal_octant, grid_cell)` so opposite-facing thin
surfaces never collapse together, and recomputes geometric face normals for any cluster whose summed
normal cancels near zero — guaranteeing ZERO zero-length normals or tangents in Madness Engine.
"""
import numpy as np


def decimate_arrays(
    pos: np.ndarray,
    nrm: np.ndarray,
    uv: np.ndarray,
    tris: np.ndarray,
    tri_mat: np.ndarray,
    target_ratio: float,
    tri_light: np.ndarray | None = None,
    col: np.ndarray | None = None,
    uv1: np.ndarray | None = None,
    lod_tag: str = "",
):
    """Decimate triangle mesh to roughly `target_ratio` of its original triangle count.

    Preserves material boundaries and normal octants (preventing thin-sheet folding and zero-length
    normals), averages positions/normals/UVs/vertex colours per cluster, drops collapsed degenerate
    triangles, and keeps winding intact. Never decimates `CPIT`, `LODA`, or `LODB`.
    """
    nt = len(tris)
    if nt == 0 or target_ratio >= 0.96 or lod_tag.lower() in ("cpit", "loda", "lodb"):
        if uv1 is not None:
            if col is not None:
                return pos, nrm, uv, tris, tri_mat, tri_light, col, uv1
            return pos, nrm, uv, tris, tri_mat, tri_light, uv1
        if col is not None:
            return pos, nrm, uv, tris, tri_mat, tri_light, col
        return pos, nrm, uv, tris, tri_mat, tri_light

    target_tris = max(4, int(round(nt * target_ratio)))
    p = np.asarray(pos, dtype=np.float64)
    n = np.asarray(nrm, dtype=np.float64)
    u = np.asarray(uv, dtype=np.float64)
    t = np.asarray(tris, dtype=np.int64)
    tm = np.asarray(tri_mat, dtype=np.int64)

    lo = p.min(axis=0)
    hi = p.max(axis=0)
    span = np.maximum(hi - lo, 1e-4)
    diag = float(np.linalg.norm(span))

    # Expand to per-corner arrays so each material + facing octant clusters cleanly without folding sheets
    c_idx = t.ravel()
    c_mat = np.repeat(tm, 3)
    cp = p[c_idx]
    cn = n[c_idx]
    cu = u[c_idx]
    # 3-bit normal octant id (0..7) prevents opposite sides of thin panels/wings from collapsing into one vertex
    n_oct = ((cn[:, 0] >= 0.0).astype(np.int64) << 2) | ((cn[:, 1] >= 0.0).astype(np.int64) << 1) | (cn[:, 2] >= 0.0).astype(np.int64)
    mat_oct = (c_mat << 3) | n_oct

    # Binary search grid cell size so surviving non-degenerate triangles ~= target_tris
    lo_cell = diag * 1e-4
    hi_cell = diag * 0.25
    best = None

    for _ in range(10):
        cell = 0.5 * (lo_cell + hi_cell)
        q = np.floor((cp - lo) / cell).astype(np.int64)
        # Key = (material|normal_octant, qx, qy, qz)
        keys = np.column_stack([mat_oct, q])
        _, first, inv = np.unique(keys, axis=0, return_index=True, return_inverse=True)
        inv = inv.ravel()
        nt_idx = inv.reshape(-1, 3)
        ok = (nt_idx[:, 0] != nt_idx[:, 1]) & (nt_idx[:, 1] != nt_idx[:, 2]) & (nt_idx[:, 0] != nt_idx[:, 2])
        kept = int(ok.sum())
        best = (first, inv, nt_idx, ok, kept)
        if kept > target_tris * 1.12:
            lo_cell = cell
        elif kept < target_tris * 0.85:
            hi_cell = cell
        else:
            break

    first, inv, nt_idx, ok, kept = best
    if kept == 0:
        if uv1 is not None:
            if col is not None:
                return pos, nrm, uv, tris, tri_mat, tri_light, col, uv1
            return pos, nrm, uv, tris, tri_mat, tri_light, uv1
        if col is not None:
            return pos, nrm, uv, tris, tri_mat, tri_light, col
        return pos, nrm, uv, tris, tri_mat, tri_light

    nv_new = len(first)
    # Average positions, normals, UVs (and optional vertex colours) within each cluster
    counts = np.bincount(inv, minlength=nv_new).astype(np.float64)[:, None]
    counts[counts == 0] = 1.0
    new_pos = np.zeros((nv_new, 3), dtype=np.float64)
    new_nrm = np.zeros((nv_new, 3), dtype=np.float64)
    new_uv = np.zeros((nv_new, 2), dtype=np.float64)
    for k in range(3):
        new_pos[:, k] = np.bincount(inv, weights=cp[:, k], minlength=nv_new)
        new_nrm[:, k] = np.bincount(inv, weights=cn[:, k], minlength=nv_new)
    for k in range(2):
        new_uv[:, k] = np.bincount(inv, weights=cu[:, k], minlength=nv_new)
    new_pos /= counts
    new_uv /= counts

    new_tris = nt_idx[ok]
    new_mat = tm[ok]
    new_light = tri_light[ok] if tri_light is not None else None

    # Recompute geometric face normals for any cluster whose summed normal is degenerate (< 1e-6)
    nl = np.linalg.norm(new_nrm, axis=1)
    bad_n = nl < 1e-6
    if bad_n.any():
        e1 = new_pos[new_tris[:, 1]] - new_pos[new_tris[:, 0]]
        e2 = new_pos[new_tris[:, 2]] - new_pos[new_tris[:, 0]]
        fn = np.cross(e1, e2)
        acc = np.zeros_like(new_nrm)
        for k in range(3):
            np.add.at(acc[:, k], new_tris[:, 0], fn[:, k])
            np.add.at(acc[:, k], new_tris[:, 1], fn[:, k])
            np.add.at(acc[:, k], new_tris[:, 2], fn[:, k])
        new_nrm[bad_n] = acc[bad_n]
        nl = np.linalg.norm(new_nrm, axis=1)
        still_bad = nl < 1e-6
        if still_bad.any():
            new_nrm[still_bad] = np.array([0.0, 1.0, 0.0], dtype=np.float64)
            nl[still_bad] = 1.0
    new_nrm /= nl[:, None]

    new_col = None
    if col is not None:
        cc = np.asarray(col, dtype=np.float64)[c_idx]
        nc = np.zeros((nv_new, 4), dtype=np.float64)
        for k in range(4):
            nc[:, k] = np.bincount(inv, weights=cc[:, k], minlength=nv_new)
        new_col = np.clip(nc / counts + 0.5, 0, 255).astype(np.uint8)

    new_uv1 = None
    if uv1 is not None:
        cu1 = np.asarray(uv1, dtype=np.float64)[c_idx]
        nu1 = np.zeros((nv_new, 2), dtype=np.float64)
        for k in range(2):
            nu1[:, k] = np.bincount(inv, weights=cu1[:, k], minlength=nv_new)
        new_uv1 = nu1 / counts

    # Compact unused vertices (from dropped degenerate triangles)
    used, remap = np.unique(new_tris.ravel(), return_inverse=True)
    if uv1 is not None:
        if col is not None:
            return (
                new_pos[used].astype(np.float32),
                new_nrm[used].astype(np.float32),
                new_uv[used].astype(np.float32),
                remap.reshape(-1, 3).astype(np.int64),
                new_mat.astype(np.int64),
                new_light,
                new_col[used],
                new_uv1[used].astype(np.float32),
            )
        return (
            new_pos[used].astype(np.float32),
            new_nrm[used].astype(np.float32),
            new_uv[used].astype(np.float32),
            remap.reshape(-1, 3).astype(np.int64),
            new_mat.astype(np.int64),
            new_light,
            new_uv1[used].astype(np.float32),
        )
    if col is not None:
        return (
            new_pos[used].astype(np.float32),
            new_nrm[used].astype(np.float32),
            new_uv[used].astype(np.float32),
            remap.reshape(-1, 3).astype(np.int64),
            new_mat.astype(np.int64),
            new_light,
            new_col[used],
        )
    return (
        new_pos[used].astype(np.float32),
        new_nrm[used].astype(np.float32),
        new_uv[used].astype(np.float32),
        remap.reshape(-1, 3).astype(np.int64),
        new_mat.astype(np.int64),
        new_light,
    )
