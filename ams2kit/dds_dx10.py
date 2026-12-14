"""Vectorized NumPy decoder for DX10 / BPTC (BC7), BC4, BC5, and uncompressed DXGI DDS streams.

Used as a zero-dependency fallback when Pillow cannot decode modern Assetto Corsa DDS files
(for example DXGI_FORMAT_BC7_UNORM / BC7_UNORM_SRGB, BC5 normal maps, BC4, or DX10-wrapped DXTn).
"""
import io
import struct

import numpy as np


# Exact Microsoft DirectXTex / Khronos BPTC BC7 2-subset (64x16) and 3-subset (64x16) partition tables.
_PARTITIONS_2 = np.array([
    [0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1],
    [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
    [0, 1, 1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 0, 1, 1, 1],
    [0, 0, 0, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 1, 1],
    [0, 0, 1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 1, 0, 0, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 1, 0, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 1],
    [0, 0, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 1, 0, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 1, 1, 1],
    [0, 0, 0, 1, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1],
    [0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 1, 0, 1, 1, 1, 1],
    [0, 1, 1, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0],
    [0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 1, 0],
    [0, 1, 1, 1, 0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 0],
    [0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0],
    [0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0, 1, 1, 1, 0],
    [0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0],
    [0, 1, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 0, 1],
    [0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 0],
    [0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0],
    [0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0],
    [0, 0, 1, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1, 1, 0, 0],
    [0, 0, 0, 1, 0, 1, 1, 1, 1, 1, 1, 0, 1, 0, 0, 0],
    [0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0],
    [0, 1, 1, 1, 0, 0, 0, 1, 1, 0, 0, 0, 1, 1, 1, 0],
    [0, 0, 1, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 1, 0, 0],
    [0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1],
    [0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1],
    [0, 1, 0, 1, 1, 0, 1, 0, 0, 1, 0, 1, 1, 0, 1, 0],
    [0, 0, 1, 1, 0, 0, 1, 1, 1, 1, 0, 0, 1, 1, 0, 0],
    [0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0],
    [0, 1, 0, 1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1, 0],
    [0, 1, 1, 0, 1, 0, 0, 1, 0, 1, 1, 0, 1, 0, 0, 1],
    [0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1, 0, 0, 1, 0, 1],
    [0, 1, 1, 1, 0, 0, 1, 1, 1, 1, 0, 0, 1, 1, 1, 0],
    [0, 0, 0, 1, 0, 0, 1, 1, 1, 1, 0, 0, 1, 0, 0, 0],
    [0, 0, 1, 1, 0, 0, 1, 0, 0, 1, 0, 0, 1, 1, 0, 0],
    [0, 0, 1, 1, 1, 0, 1, 1, 1, 1, 0, 1, 1, 1, 0, 0],
    [0, 1, 1, 0, 1, 0, 0, 1, 1, 0, 0, 1, 0, 1, 1, 0],
    [0, 0, 1, 1, 1, 1, 0, 0, 1, 1, 0, 0, 0, 0, 1, 1],
    [0, 1, 1, 0, 0, 1, 1, 0, 1, 0, 0, 1, 1, 0, 0, 1],
    [0, 0, 0, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 0, 0, 0],
    [0, 1, 0, 0, 1, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0],
    [0, 0, 1, 0, 0, 1, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0],
    [0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 1, 1, 0, 0, 1, 0],
    [0, 0, 0, 0, 0, 1, 0, 0, 1, 1, 1, 0, 0, 1, 0, 0],
    [0, 1, 1, 0, 1, 1, 0, 0, 1, 0, 0, 1, 0, 0, 1, 1],
    [0, 0, 1, 1, 0, 1, 1, 0, 1, 1, 0, 0, 1, 0, 0, 1],
    [0, 1, 1, 0, 0, 0, 1, 1, 1, 0, 0, 1, 1, 1, 0, 0],
    [0, 0, 1, 1, 1, 0, 0, 1, 1, 1, 0, 0, 0, 1, 1, 0],
    [0, 1, 1, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 0, 0, 1],
    [0, 1, 1, 0, 0, 0, 1, 1, 0, 0, 1, 1, 1, 0, 0, 1],
    [0, 1, 1, 1, 1, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 1],
    [0, 0, 0, 1, 1, 0, 0, 0, 1, 1, 1, 0, 0, 1, 1, 1],
    [0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1],
    [0, 0, 1, 1, 0, 0, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0],
    [0, 0, 1, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1, 1, 1, 0],
    [0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 1, 1, 0, 1, 1, 1],
], dtype=np.uint8)

_PARTITIONS_3 = np.array([
    [0, 0, 1, 1, 0, 0, 1, 1, 0, 2, 2, 1, 2, 2, 2, 2],
    [0, 0, 0, 1, 0, 0, 1, 1, 2, 2, 1, 1, 2, 2, 2, 1],
    [0, 0, 0, 0, 2, 0, 0, 1, 2, 2, 1, 1, 2, 2, 1, 1],
    [0, 2, 2, 2, 0, 0, 2, 2, 0, 0, 1, 1, 0, 1, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 2, 2, 1, 1, 2, 2],
    [0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 2, 2, 0, 0, 2, 2],
    [0, 0, 2, 2, 0, 0, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1],
    [0, 0, 1, 1, 0, 0, 1, 1, 2, 2, 1, 1, 2, 2, 1, 1],
    [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2],
    [0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2],
    [0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2],
    [0, 0, 1, 2, 0, 0, 1, 2, 0, 0, 1, 2, 0, 0, 1, 2],
    [0, 1, 1, 2, 0, 1, 1, 2, 0, 1, 1, 2, 0, 1, 1, 2],
    [0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 2],
    [0, 0, 1, 1, 0, 1, 1, 2, 1, 1, 2, 2, 1, 2, 2, 2],
    [0, 0, 1, 1, 2, 0, 0, 1, 2, 2, 0, 0, 2, 2, 2, 0],
    [0, 0, 0, 1, 0, 0, 1, 1, 0, 1, 1, 2, 1, 1, 2, 2],
    [0, 1, 1, 1, 0, 0, 1, 1, 2, 0, 0, 1, 2, 2, 0, 0],
    [0, 0, 0, 0, 1, 1, 2, 2, 1, 1, 2, 2, 1, 1, 2, 2],
    [0, 0, 2, 2, 0, 0, 2, 2, 0, 0, 2, 2, 1, 1, 1, 1],
    [0, 1, 1, 1, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2],
    [0, 0, 0, 1, 0, 0, 0, 1, 2, 2, 2, 1, 2, 2, 2, 1],
    [0, 0, 0, 0, 0, 0, 1, 1, 0, 1, 2, 2, 0, 1, 2, 2],
    [0, 0, 0, 0, 1, 1, 0, 0, 2, 2, 1, 0, 2, 2, 1, 0],
    [0, 1, 2, 2, 0, 1, 2, 2, 0, 0, 1, 1, 0, 0, 0, 0],
    [0, 0, 1, 2, 0, 0, 1, 2, 1, 1, 2, 2, 2, 2, 2, 2],
    [0, 1, 1, 0, 1, 2, 2, 1, 1, 2, 2, 1, 0, 1, 1, 0],
    [0, 0, 0, 0, 0, 1, 1, 0, 1, 2, 2, 1, 1, 2, 2, 1],
    [0, 0, 2, 2, 1, 1, 0, 2, 1, 1, 0, 2, 0, 0, 2, 2],
    [0, 1, 1, 0, 0, 1, 1, 0, 2, 0, 0, 2, 2, 2, 2, 2],
    [0, 0, 1, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 0, 1, 1],
    [0, 0, 0, 0, 2, 0, 0, 0, 2, 2, 1, 1, 2, 2, 2, 1],
    [0, 0, 0, 0, 0, 0, 0, 2, 1, 1, 2, 2, 1, 2, 2, 2],
    [0, 2, 2, 2, 0, 0, 2, 2, 0, 0, 1, 2, 0, 0, 1, 1],
    [0, 0, 1, 1, 0, 0, 1, 2, 0, 0, 2, 2, 0, 2, 2, 2],
    [0, 1, 2, 0, 0, 1, 2, 0, 0, 1, 2, 0, 0, 1, 2, 0],
    [0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 0, 0, 0, 0],
    [0, 1, 2, 0, 1, 2, 0, 1, 2, 0, 1, 2, 0, 1, 2, 0],
    [0, 1, 2, 0, 2, 0, 1, 2, 1, 2, 0, 1, 0, 1, 2, 0],
    [0, 0, 1, 1, 2, 2, 0, 0, 1, 1, 2, 2, 0, 0, 1, 1],
    [0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 0, 0, 0, 0, 1, 1],
    [0, 1, 0, 1, 0, 1, 0, 1, 2, 2, 2, 2, 2, 2, 2, 2],
    [0, 0, 0, 0, 0, 0, 0, 0, 2, 1, 2, 1, 2, 1, 2, 1],
    [0, 0, 2, 2, 1, 1, 2, 2, 0, 0, 2, 2, 1, 1, 2, 2],
    [0, 0, 2, 2, 0, 0, 1, 1, 0, 0, 2, 2, 0, 0, 1, 1],
    [0, 2, 2, 0, 1, 2, 2, 1, 0, 2, 2, 0, 1, 2, 2, 1],
    [0, 1, 0, 1, 2, 2, 2, 2, 2, 2, 2, 2, 0, 1, 0, 1],
    [0, 0, 0, 0, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1],
    [0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 2, 2, 2, 2],
    [0, 2, 2, 2, 0, 1, 1, 1, 0, 2, 2, 2, 0, 1, 1, 1],
    [0, 0, 0, 2, 1, 1, 1, 2, 0, 0, 0, 2, 1, 1, 1, 2],
    [0, 0, 0, 0, 2, 1, 1, 2, 2, 1, 1, 2, 2, 1, 1, 2],
    [0, 2, 2, 2, 0, 1, 1, 1, 0, 1, 1, 1, 0, 2, 2, 2],
    [0, 0, 0, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2],
    [0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 2, 2, 2, 2],
    [0, 0, 0, 0, 0, 0, 0, 0, 2, 1, 1, 2, 2, 1, 1, 2],
    [0, 1, 1, 0, 0, 1, 1, 0, 2, 2, 2, 2, 2, 2, 2, 2],
    [0, 0, 2, 2, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 2, 2],
    [0, 0, 2, 2, 1, 1, 2, 2, 1, 1, 2, 2, 0, 0, 2, 2],
    [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 1, 1, 2],
    [0, 0, 0, 2, 0, 0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 1],
    [0, 2, 2, 2, 1, 2, 2, 2, 0, 2, 2, 2, 1, 2, 2, 2],
    [0, 1, 0, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2],
    [0, 1, 1, 1, 2, 0, 1, 1, 2, 2, 0, 1, 2, 2, 2, 0],
], dtype=np.uint8)

_FIXUP_2 = [
    (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15),
    (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 15),
    (0, 15), (0, 2), (0, 8), (0, 2), (0, 2), (0, 8), (0, 8), (0, 15),
    (0, 2), (0, 8), (0, 2), (0, 2), (0, 8), (0, 8), (0, 2), (0, 2),
    (0, 15), (0, 15), (0, 6), (0, 8), (0, 2), (0, 8), (0, 15), (0, 15),
    (0, 2), (0, 8), (0, 2), (0, 2), (0, 2), (0, 15), (0, 15), (0, 6),
    (0, 6), (0, 2), (0, 6), (0, 8), (0, 15), (0, 15), (0, 2), (0, 2),
    (0, 15), (0, 15), (0, 15), (0, 15), (0, 15), (0, 2), (0, 2), (0, 15),
]

_FIXUP_3 = [
    (0, 3, 15), (0, 3, 8), (0, 15, 8), (0, 15, 3), (0, 8, 15), (0, 3, 15), (0, 15, 3), (0, 15, 8),
    (0, 8, 15), (0, 8, 15), (0, 6, 15), (0, 6, 15), (0, 6, 15), (0, 5, 15), (0, 3, 15), (0, 3, 8),
    (0, 3, 15), (0, 3, 8), (0, 8, 15), (0, 15, 3), (0, 3, 15), (0, 3, 8), (0, 6, 15), (0, 10, 8),
    (0, 5, 3), (0, 8, 15), (0, 8, 6), (0, 6, 10), (0, 8, 15), (0, 5, 15), (0, 15, 10), (0, 15, 8),
    (0, 8, 15), (0, 15, 3), (0, 3, 15), (0, 5, 10), (0, 6, 10), (0, 10, 8), (0, 8, 9), (0, 15, 10),
    (0, 15, 6), (0, 3, 15), (0, 15, 8), (0, 5, 15), (0, 15, 3), (0, 15, 6), (0, 15, 6), (0, 15, 8),
    (0, 3, 15), (0, 15, 3), (0, 5, 15), (0, 5, 15), (0, 5, 15), (0, 8, 15), (0, 5, 15), (0, 10, 15),
    (0, 5, 15), (0, 10, 15), (0, 8, 15), (0, 13, 15), (0, 15, 3), (0, 12, 15), (0, 3, 15), (0, 3, 8),
]

_WEIGHTS = {
    2: np.array([0, 21, 43, 64], dtype=np.int32),
    3: np.array([0, 9, 18, 27, 37, 46, 55, 64], dtype=np.int32),
    4: np.array([0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64], dtype=np.int32),
}

# Mode spec: (ns, pb, rb, isb, cb, ab, epb, spb, ib, ib2)
_BC7_MODES = (
    (3, 4, 0, 0, 4, 0, 6, 0, 3, 0),  # Mode 0
    (2, 6, 0, 0, 6, 0, 0, 2, 3, 0),  # Mode 1
    (3, 6, 0, 0, 5, 0, 0, 0, 2, 0),  # Mode 2
    (2, 6, 0, 0, 7, 0, 4, 0, 2, 0),  # Mode 3
    (1, 0, 2, 1, 5, 6, 0, 0, 2, 3),  # Mode 4
    (1, 0, 2, 0, 7, 8, 0, 0, 2, 2),  # Mode 5
    (1, 0, 0, 0, 7, 7, 2, 0, 4, 0),  # Mode 6
    (2, 6, 0, 0, 5, 5, 4, 0, 2, 0),  # Mode 7
)


def _build_index_tables():
    """Precompute bit offsets and masks per (subsets, prec, shape, pixel) for O(1) vectorized unpacking."""
    tables = {}
    fixups_by_ns = {1: [(0,)], 2: _FIXUP_2, 3: _FIXUP_3}
    for ns, fixups in fixups_by_ns.items():
        for prec in (2, 3, 4):
            n_shapes = len(fixups)
            offs = np.zeros((n_shapes, 16), dtype=np.uint64)
            masks = np.zeros((n_shapes, 16), dtype=np.uint64)
            for s, anchors in enumerate(fixups):
                cur = 0
                for px in range(16):
                    w = (prec - 1) if px in anchors else prec
                    offs[s, px] = cur
                    masks[s, px] = (1 << w) - 1
                    cur += w
            tables[(ns, prec)] = (offs, masks)
    return tables


_IDX_TABLES = _build_index_tables()


def _extract_bits(lo: np.ndarray, hi: np.ndarray, pos: int, width: int) -> np.ndarray:
    """Extract `width` bits (1 <= width <= 63) starting at bit `pos` across uint64 block halves."""
    mask = np.uint64((1 << width) - 1)
    if pos + width <= 64:
        return (lo >> np.uint64(pos)) & mask
    if pos >= 64:
        return (hi >> np.uint64(pos - 64)) & mask
    return ((lo >> np.uint64(pos)) | (hi << np.uint64(64 - pos))) & mask


def _unquantize(vals: np.ndarray, prec: int) -> np.ndarray:
    """Replicate MSBs into LSBs per BC7 spec to expand `prec`-bit endpoints to 8-bit [0..255]."""
    if prec >= 8:
        return vals.astype(np.int32)
    shifted = vals.astype(np.int32) << (8 - prec)
    return shifted | (shifted >> prec)


def _decode_bc7_mode(lo: np.ndarray, hi: np.ndarray, mode: int) -> np.ndarray:
    """Decode `K` homogeneous BC7 blocks of `mode` (0..7) into `(K, 16, 4)` uint8 RGBA."""
    ns, pb, rb, isb, cb, ab, epb, spb, ib, ib2 = _BC7_MODES[mode]
    k = len(lo)
    pos = mode + 1

    shapes = _extract_bits(lo, hi, pos, pb).astype(np.intp) if pb else np.zeros(k, dtype=np.intp)
    pos += pb
    rot = _extract_bits(lo, hi, pos, rb).astype(np.int32) if rb else None
    pos += rb
    idx_mode = _extract_bits(lo, hi, pos, isb).astype(np.int32) if isb else None
    pos += isb

    num_ep = ns * 2
    has_p = (epb > 0) or (spb > 0)
    rgb_prec = cb + (1 if has_p else 0)
    a_prec = ab + (1 if (ab > 0 and has_p) else 0)

    # Planar endpoints: all R[0..num_ep-1], then G, then B, then optional A.
    n_ch = 4 if ab > 0 else 3
    eps = np.empty((k, num_ep, 4), dtype=np.int32)
    for ch_idx, bits in enumerate((cb, cb, cb, ab)[:n_ch]):
        for ep in range(num_ep):
            eps[:, ep, ch_idx] = _extract_bits(lo, hi, pos, bits).astype(np.int32)
            pos += bits
    if ab == 0:
        eps[:, :, 3] = 255

    # P-bits (either 1 per endpoint, or 1 shared per subset in Mode 1).
    if epb > 0:
        pbits = np.empty((k, num_ep), dtype=np.int32)
        for ep in range(num_ep):
            pbits[:, ep] = _extract_bits(lo, hi, pos, 1).astype(np.int32)
            pos += 1
        for ch_idx in range(n_ch):
            eps[:, :, ch_idx] = (eps[:, :, ch_idx] << 1) | pbits
    elif spb > 0:
        pbits = np.empty((k, num_ep), dtype=np.int32)
        for s in range(ns):
            sp = _extract_bits(lo, hi, pos, 1).astype(np.int32)
            pos += 1
            pbits[:, 2 * s] = sp
            pbits[:, 2 * s + 1] = sp
        for ch_idx in range(n_ch):
            eps[:, :, ch_idx] = (eps[:, :, ch_idx] << 1) | pbits

    for ch_idx in range(3):
        eps[:, :, ch_idx] = _unquantize(eps[:, :, ch_idx], rgb_prec)
    if ab > 0:
        eps[:, :, 3] = _unquantize(eps[:, :, 3], a_prec)

    # Unpack index stream 1 (and optional index stream 2 for dual-index modes 4 & 5).
    stream1_bits = 16 * ib - ns
    s1 = _extract_bits(lo, hi, pos, stream1_bits)
    pos += stream1_bits
    offs1, masks1 = _IDX_TABLES[(ns, ib)]
    idx1 = ((s1[:, None] >> offs1[shapes]) & masks1[shapes]).astype(np.intp)

    if ib2 > 0:
        stream2_bits = 16 * ib2 - 1
        s2 = _extract_bits(lo, hi, pos, stream2_bits)
        offs2, masks2 = _IDX_TABLES[(1, ib2)]
        zeros = np.zeros(k, dtype=np.intp)
        idx2 = ((s2[:, None] >> offs2[zeros]) & masks2[zeros]).astype(np.intp)

    # Map per-pixel subsets to endpoint pairs (K, 16, 4).
    if ns == 1:
        e0 = eps[:, 0:1, :]
        e1 = eps[:, 1:2, :]
    else:
        part_lut = _PARTITIONS_2 if ns == 2 else _PARTITIONS_3
        pix_sub = part_lut[shapes]  # (K, 16)
        blk_idx = np.arange(k)[:, None]
        e0 = eps[blk_idx, 2 * pix_sub]
        e1 = eps[blk_idx, 2 * pix_sub + 1]

    w_rgb1 = _WEIGHTS[ib][idx1]
    if ib2 == 0:
        w_rgb = w_rgb1
        w_a = w_rgb1
    else:
        w_a2 = _WEIGHTS[ib2][idx2]
        if idx_mode is None:
            w_rgb, w_a = w_rgb1, w_a2
        else:
            sel = idx_mode[:, None] == 1
            w_rgb = np.where(sel, w_a2, w_rgb1)
            w_a = np.where(sel, w_rgb1, w_a2)

    out = np.empty((k, 16, 4), dtype=np.uint8)
    out[:, :, :3] = (((64 - w_rgb[:, :, None]) * e0[:, :, :3] + w_rgb[:, :, None] * e1[:, :, :3] + 32) >> 6).astype(np.uint8)
    if ab > 0:
        out[:, :, 3] = (((64 - w_a) * e0[:, :, 3] + w_a * e1[:, :, 3] + 32) >> 6).astype(np.uint8)
    else:
        out[:, :, 3] = 255

    # Component rotation (modes 4 & 5): swap alpha with R/G/B when rot in (1, 2, 3).
    if rot is not None:
        for ch_idx in (1, 2, 3):
            m = rot == ch_idx
            if np.any(m):
                tmp = out[m, :, ch_idx - 1].copy()
                out[m, :, ch_idx - 1] = out[m, :, 3]
                out[m, :, 3] = tmp

    return out


def decode_bc7(payload: bytes, width: int, height: int) -> np.ndarray:
    """Decode raw BC7 block payload into an `(H, W, 4)` uint8 RGBA numpy array."""
    bw = max(1, (width + 3) // 4)
    bh = max(1, (height + 3) // 4)
    n_blocks = bw * bh
    need = n_blocks * 16
    if len(payload) < need:
        raise ValueError(f"Truncated BC7 payload ({len(payload)} < {need} bytes)")

    words = np.frombuffer(payload, dtype="<u8", count=n_blocks * 2).reshape(n_blocks, 2)
    lo = words[:, 0]
    hi = words[:, 1]

    # Mode bit is the lowest set bit among bits 0..7 (values with low byte == 0 are reserved -> black/transparent).
    low_byte = (lo & np.uint64(0xFF)).astype(np.int32)
    mode_of_byte = np.full(256, 8, dtype=np.uint8)
    for b in range(1, 256):
        mode_of_byte[b] = (b & -b).bit_length() - 1
    modes = mode_of_byte[low_byte]

    decoded = np.zeros((n_blocks, 16, 4), dtype=np.uint8)
    for m in range(8):
        sel = np.flatnonzero(modes == m)
        if sel.size:
            decoded[sel] = _decode_bc7_mode(lo[sel], hi[sel], m)

    img = decoded.reshape(bh, bw, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(bh * 4, bw * 4, 4)
    return img[:height, :width, :].copy()


def _decode_bc4_blocks(blocks: np.ndarray, signed: bool) -> np.ndarray:
    """Decode `(N, 8)` byte array of BC4 (single-channel) blocks -> `(N, 16)` uint8 values."""
    n = len(blocks)
    if signed:
        s = blocks[:, :2].view(np.int8).astype(np.int32)
        e0 = np.maximum(-127, s[:, 0])
        e1 = np.maximum(-127, s[:, 1])
    else:
        e0 = blocks[:, 0].astype(np.int32)
        e1 = blocks[:, 1].astype(np.int32)

    palette = np.empty((n, 8), dtype=np.int32)
    palette[:, 0] = e0
    palette[:, 1] = e1

    gt = e0 > e1
    if np.any(gt):
        a0, a1 = e0[gt, None], e1[gt, None]
        weights = np.arange(1, 7, dtype=np.int32)[None, :]
        palette[gt, 2:8] = np.floor_divide((7 - weights) * a0 + weights * a1, 7)
    le = ~gt
    if np.any(le):
        b0, b1 = e0[le, None], e1[le, None]
        weights = np.arange(1, 5, dtype=np.int32)[None, :]
        palette[le, 2:6] = np.floor_divide((5 - weights) * b0 + weights * b1, 5)
        palette[le, 6] = -127 if signed else 0
        palette[le, 7] = 127 if signed else 255

    # Unpack 48-bit index stream (16 x 3-bit indices).
    idx_u64 = np.zeros(n, dtype=np.uint64)
    for k in range(6):
        idx_u64 |= blocks[:, 2 + k].astype(np.uint64) << np.uint64(8 * k)
    shifts = np.arange(16, dtype=np.uint64) * np.uint64(3)
    idx = ((idx_u64[:, None] >> shifts[None, :]) & np.uint64(0x7)).astype(np.intp)
    vals = palette[np.arange(n)[:, None], idx]
    if signed:
        return np.clip(np.round((vals.astype(np.float32) / 127.0 * 0.5 + 0.5) * 255.0), 0, 255).astype(np.uint8)
    return np.clip(vals, 0, 255).astype(np.uint8)


def decode_bc4(payload: bytes, width: int, height: int, signed: bool = False) -> np.ndarray:
    """Decode BC4 payload -> `(H, W, 4)` uint8 RGBA grayscale."""
    bw = max(1, (width + 3) // 4)
    bh = max(1, (height + 3) // 4)
    n_blocks = bw * bh
    need = n_blocks * 8
    if len(payload) < need:
        raise ValueError(f"Truncated BC4 payload ({len(payload)} < {need} bytes)")
    blocks = np.frombuffer(payload, dtype=np.uint8, count=need).reshape(n_blocks, 8)
    r = _decode_bc4_blocks(blocks, signed).reshape(bh, bw, 4, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)
    r = r[:height, :width]
    out = np.empty((height, width, 4), dtype=np.uint8)
    out[:, :, 0] = r
    out[:, :, 1] = r
    out[:, :, 2] = r
    out[:, :, 3] = 255
    return out


def decode_bc5(payload: bytes, width: int, height: int, signed: bool = False) -> np.ndarray:
    """Decode BC5 XY normal payload -> `(H, W, 4)` uint8 tangent-space RGBA normal map with reconstructed Z."""
    bw = max(1, (width + 3) // 4)
    bh = max(1, (height + 3) // 4)
    n_blocks = bw * bh
    need = n_blocks * 16
    if len(payload) < need:
        raise ValueError(f"Truncated BC5 payload ({len(payload)} < {need} bytes)")
    blocks = np.frombuffer(payload, dtype=np.uint8, count=need).reshape(n_blocks, 2, 8)
    r = _decode_bc4_blocks(blocks[:, 0], signed).reshape(bh, bw, 4, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)[:height, :width]
    g = _decode_bc4_blocks(blocks[:, 1], signed).reshape(bh, bw, 4, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)[:height, :width]

    nx = r.astype(np.float32) * (2.0 / 255.0) - 1.0
    ny = g.astype(np.float32) * (2.0 / 255.0) - 1.0
    nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
    b = np.clip(np.round((nz * 0.5 + 0.5) * 255.0), 0, 255).astype(np.uint8)

    out = np.empty((height, width, 4), dtype=np.uint8)
    out[:, :, 0] = r
    out[:, :, 1] = g
    out[:, :, 2] = b
    out[:, :, 3] = 255
    return out


def _decode_legacy_dxt_with_pil(fourcc_b: bytes, width: int, height: int, payload: bytes) -> np.ndarray:
    """Wrap raw DXT1/DXT3/DXT5 payload in a standard 128-byte DDS header for Pillow decoding."""
    from PIL import Image
    bs = 8 if fourcc_b == b"DXT1" else 16
    pitch = max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * bs
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<7I", hdr, 4, 124, 0x00081007, height, width, pitch, 1, 1)
    struct.pack_into("<I4s5I", hdr, 76, 32, 0x4, fourcc_b, 0, 0, 0, 0, 0)
    struct.pack_into("<I", hdr, 108, 0x1000)
    im = Image.open(io.BytesIO(bytes(hdr) + payload)).convert("RGBA")
    return np.asarray(im, dtype=np.uint8).copy()


def decode_dx10_dds(data: bytes, info: dict) -> np.ndarray | None:
    """Decode DX10 / ATI1 / ATI2 / BC4 / BC5 / BC7 / RGBA8 / BGRA8 DDS payloads into `(H, W, 4)` uint8 RGBA."""
    if not data or not info:
        return None
    w, h = int(info["width"]), int(info["height"])
    if w <= 0 or h <= 0:
        return None
    fourcc = info["fourcc"]

    # Legacy FourCC BC4 / BC5 aliases (without DX10 header).
    if fourcc != "DX10":
        if len(data) < 128:
            return None
        payload = data[128:]
        if fourcc in ("ATI1", "BC4U"):
            return decode_bc4(payload, w, h, signed=False)
        if fourcc == "BC4S":
            return decode_bc4(payload, w, h, signed=True)
        if fourcc in ("ATI2", "BC5U"):
            return decode_bc5(payload, w, h, signed=False)
        if fourcc == "BC5S":
            return decode_bc5(payload, w, h, signed=True)
        return None

    if len(data) < 148:
        return None
    dxgi = int(info["dxgi"])
    payload = data[148:]

    # BC7 (TYPELESS / UNORM / UNORM_SRGB)
    if dxgi in (97, 98, 99):
        return decode_bc7(payload, w, h)
    # BC1..BC3 wrapped in DX10 header
    if dxgi in (70, 71, 72):
        return _decode_legacy_dxt_with_pil(b"DXT1", w, h, payload)
    if dxgi in (73, 74, 75):
        return _decode_legacy_dxt_with_pil(b"DXT3", w, h, payload)
    if dxgi in (76, 77, 78):
        return _decode_legacy_dxt_with_pil(b"DXT5", w, h, payload)
    # BC4
    if dxgi in (79, 80):
        return decode_bc4(payload, w, h, signed=False)
    if dxgi == 81:
        return decode_bc4(payload, w, h, signed=True)
    # BC5
    if dxgi in (82, 83):
        return decode_bc5(payload, w, h, signed=False)
    if dxgi == 84:
        return decode_bc5(payload, w, h, signed=True)
    # Uncompressed RGBA8 / BGRA8 / BGRX8
    need_raw = w * h * 4
    if dxgi in (27, 28, 29) and len(payload) >= need_raw:
        return np.frombuffer(payload, dtype=np.uint8, count=need_raw).reshape(h, w, 4).copy()
    if dxgi in (87, 88, 90, 91, 92, 93) and len(payload) >= need_raw:
        arr = np.frombuffer(payload, dtype=np.uint8, count=need_raw).reshape(h, w, 4)
        out = arr[:, :, [2, 1, 0, 3]].copy()
        if dxgi in (88, 92, 93):
            out[:, :, 3] = 255
        return out
    return None
