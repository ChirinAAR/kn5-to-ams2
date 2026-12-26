"""User textures and DDS encoding for Automobilista 2 custom materials and Assetto Corsa KN5 ports.

Supports:
  - PBR Metallic/Roughness -> AMS 2 Specular/Gloss (`pbr_to_legacy`, `material_textures`, `solid_textures`)
  - Assetto Corsa Kunos (`txDiffuse`, `txMaps` R=spec/G=gloss/B=refl, `txNormal`, `txDetail`, `txEmissive`)
    -> AMS 2 Specular/Gloss (`ac_maps_to_ams2`)
  - Fast vectorized NumPy DXT1 (BC1) and DXT5 (BC3) DDS compression with full mipmap chains, plus
    uncompressed A8R8G8B8 DDS (`dds_argb`) and zero-recompression passthrough of already-valid DDS streams.
  - Radial wheel-blur synthesis (`radial_blur_rgba`) when an AC rim lacks a dedicated `txBlur` map.
"""
import io
import math
import struct

import numpy as np


# ------------------------------------------------------------------ DDS inspection & decoding
def dds_info(data: bytes):
    """Parse a DDS header. Returns dict(width, height, mips, fourcc, bpp, dxgi, compressed) or None."""
    if not data or len(data) < 128 or data[:4] != b"DDS ":
        return None
    _size, _flags, height, width, _pitch, _depth, mips = struct.unpack_from("<7I", data, 4)
    pf_flags, fourcc_b, bitcnt, rmask, gmask, bmask, amask = struct.unpack_from("<I4s5I", data, 80)
    fourcc = fourcc_b.decode("ascii", "replace") if (pf_flags & 0x4) else ""
    dxgi = struct.unpack_from("<I", data, 128)[0] if (fourcc == "DX10" and len(data) >= 148) else 0
    return {
        "width": width, "height": height, "mips": max(1, mips),
        "pf_flags": pf_flags, "fourcc": fourcc, "bpp": bitcnt, "dxgi": dxgi,
        "masks": (rmask, gmask, bmask, amask),
        "compressed": bool(pf_flags & 0x4),
    }


def _is_pot(n: int) -> bool:
    return n >= 4 and (n & (n - 1)) == 0


def _nearest_pot(n: int, max_dim: int = 0) -> int:
    """Round dimension to nearest power-of-two (>= 4, <= max_dim if set)."""
    n = max(4, int(n))
    lo = 1 << (n.bit_length() - 1)
    hi = lo << 1
    best = lo if (n - lo) <= (hi - n) else hi
    if max_dim and best > max_dim:
        best = 1 << (int(max_dim).bit_length() - 1)
    return max(4, best)


def is_ams2_dds(data: bytes, require_mips: bool = False) -> bool:
    """True when `data` is already a power-of-two DDS format AMS 2 loads natively without conversion."""
    info = dds_info(data)
    if not info:
        return False
    w, h = info["width"], info["height"]
    if not (_is_pot(w) and _is_pot(h)):
        return False
    if require_mips:
        need_mips = int(math.log2(max(w, h))) + 1
        if info["mips"] < need_mips:
            return False
    if info["compressed"]:
        return info["fourcc"] in ("DXT1", "DXT3", "DXT5")
    return info["bpp"] in (32, 8)


def _decode_uncompressed_dds(data: bytes, info: dict):
    """Fallback decoder for 16/24/32/8-bpp uncompressed DDS files Pillow may reject."""
    w, h, bpp = info["width"], info["height"], info["bpp"]
    rm, gm, bm, am = info["masks"]
    off = 128
    if bpp == 32 and len(data) >= off + w * h * 4:
        arr = np.frombuffer(data, dtype=np.uint8, count=w * h * 4, offset=off).reshape(h, w, 4)
        # Standard A8R8G8B8 is BGRA in little-endian memory
        if rm == 0x00FF0000 and bm == 0x000000FF:
            out = arr[..., [2, 1, 0, 3]].copy()
        else:
            out = arr.copy()
        if am == 0:
            out[..., 3] = 255
        return out
    if bpp == 24 and len(data) >= off + w * h * 3:
        arr = np.frombuffer(data, dtype=np.uint8, count=w * h * 3, offset=off).reshape(h, w, 3)
        rgb = arr[..., [2, 1, 0]] if rm == 0x00FF0000 else arr
        return np.concatenate([rgb, np.full((h, w, 1), 255, dtype=np.uint8)], axis=-1)
    if bpp == 16 and len(data) >= off + w * h * 2:
        raw = np.frombuffer(data, dtype="<u2", count=w * h, offset=off).reshape(h, w)
        if rm == 0xF800 and gm == 0x07E0 and bm == 0x001F:  # R5G6B5
            r = (((raw >> 11) & 31) * 255 // 31).astype(np.uint8)
            g = (((raw >> 5) & 63) * 255 // 63).astype(np.uint8)
            b = ((raw & 31) * 255 // 31).astype(np.uint8)
            a = np.full((h, w), 255, dtype=np.uint8)
            return np.stack([r, g, b, a], axis=-1)
        if rm == 0x0F00 and gm == 0x00F0 and bm == 0x000F:  # A4R4G4B4
            a = (((raw >> 12) & 15) * 17).astype(np.uint8)
            r = (((raw >> 8) & 15) * 17).astype(np.uint8)
            g = (((raw >> 4) & 15) * 17).astype(np.uint8)
            b = ((raw & 15) * 17).astype(np.uint8)
            return np.stack([r, g, b, a], axis=-1)
        if rm == 0x7C00 and gm == 0x03E0 and bm == 0x001F:  # A1R5G5B5
            a = np.where((raw >> 15) & 1, 255, 0).astype(np.uint8) if am else np.full((h, w), 255, np.uint8)
            r = (((raw >> 10) & 31) * 255 // 31).astype(np.uint8)
            g = (((raw >> 5) & 31) * 255 // 31).astype(np.uint8)
            b = ((raw & 31) * 255 // 31).astype(np.uint8)
            return np.stack([r, g, b, a], axis=-1)
    if bpp == 8 and len(data) >= off + w * h:
        g = np.frombuffer(data, dtype=np.uint8, count=w * h, offset=off).reshape(h, w)
        return np.stack([g, g, g, np.full((h, w), 255, dtype=np.uint8)], axis=-1)
    return None


def decode_image_bytes(data: bytes, flip_v: bool = False):
    """Decode raw DDS / PNG / JPG bytes -> (H, W, 4) uint8 RGBA array (or None on failure)."""
    if not data:
        return None
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(data)).convert("RGBA")
        if flip_v:
            im = im.transpose(Image.FLIP_TOP_BOTTOM)
        return np.asarray(im, dtype=np.uint8)
    except Exception:
        info = dds_info(data)
        if info and info["fourcc"] in ("DX10", "ATI1", "BC4U", "BC4S", "ATI2", "BC5U", "BC5S"):
            try:
                from .dds_dx10 import decode_dx10_dds
                arr = decode_dx10_dds(data, info)
                if arr is not None:
                    return arr[::-1].copy() if flip_v else arr
            except Exception:
                pass
        if info and not info["compressed"]:
            arr = _decode_uncompressed_dds(data, info)
            if arr is not None:
                return arr[::-1].copy() if flip_v else arr
        return None


# ------------------------------------------------------------------ DDS encoders (A8R8G8B8, DXT1, DXT5)
def dds_argb(rgba, max_dim: int = 0):
    """Uncompressed power-of-two A8R8G8B8 DDS with a full mip chain from an (H, W, 4) uint8 array."""
    from PIL import Image
    top = Image.fromarray(np.asarray(rgba, dtype=np.uint8), "RGBA")
    w, h = top.size
    tw, th = _pot_target_size(w, h, max_dim)
    if (tw, th) != (w, h):
        top = top.resize((tw, th), Image.LANCZOS)
        w, h = tw, th
    levels, body, lw, lh = 0, [], w, h
    while True:
        lvl = top if (lw, lh) == (w, h) else top.resize((lw, lh), Image.BOX)
        body.append(np.asarray(lvl)[..., [2, 1, 0, 3]].tobytes())  # BGRA in memory = A8R8G8B8
        levels += 1
        if lw == 1 and lh == 1:
            break
        lw, lh = max(1, lw // 2), max(1, lh // 2)
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<7I", hdr, 4, 124, 0x1 | 0x2 | 0x4 | 0x8 | 0x1000 | 0x20000, h, w, w * 4, 0, levels)
    struct.pack_into("<8I", hdr, 76, 32, 0x41, 0, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    struct.pack_into("<I", hdr, 108, 0x1000 | 0x8 | 0x400000)
    return bytes(hdr) + b"".join(body)


def _pot_target_size(w: int, h: int, max_dim: int = 0):
    """Return power-of-two (tw, th) preserving aspect ratio as closely as possible within max_dim."""
    if max_dim and max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        w = max(4, int(round(w * scale)))
        h = max(4, int(round(h * scale)))
    tw = _nearest_pot(w, max_dim)
    th = _nearest_pot(h, max_dim)
    return tw, th


def _pad4(arr):
    """Edge-pad (H, W, C) uint8 array to multiples of 4 in H and W."""
    h, w = arr.shape[:2]
    ph = (-h) % 4
    pw = (-w) % 4
    if ph or pw:
        arr = np.pad(arr, ((0, ph), (0, pw), (0, 0)), mode="edge")
    return arr


def _encode_dxt1_blocks(rgb_u8: np.ndarray) -> np.ndarray:
    """Encode (H, W, 3) uint8 -> (N, 8) uint8 DXT1 opaque 4-colour blocks (bounding-box with 1/16 inset)."""
    a = _pad4(rgb_u8)
    h, w = a.shape[:2]
    bh, bw = h // 4, w // 4
    # (N, 16, 3) int32
    pix = a.reshape(bh, 4, bw, 4, 3).transpose(0, 2, 1, 3, 4).reshape(bh * bw, 16, 3).astype(np.int32)
    mn = pix.min(axis=1)
    mx = pix.max(axis=1)
    inset = (mx - mn) >> 4
    lo = np.clip(mn + inset, 0, 255)
    hi = np.clip(mx - inset, 0, 255)

    c0 = ((hi[:, 0] >> 3) << 11) | ((hi[:, 1] >> 2) << 5) | (hi[:, 2] >> 3)
    c1 = ((lo[:, 0] >> 3) << 11) | ((lo[:, 1] >> 2) << 5) | (lo[:, 2] >> 3)
    swap = c0 < c1
    c0_s = np.where(swap, c1, c0)
    c1_s = np.where(swap, c0, c1)
    c0, c1 = c0_s, c1_s
    same = c0 == c1

    def exp565(c):
        r = (c >> 11) & 31
        g = (c >> 5) & 63
        b = c & 31
        return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=-1).astype(np.int32)

    p0 = exp565(c0)
    p1 = exp565(c1)
    p2 = (2 * p0 + p1 + 1) // 3
    p3 = (p0 + 2 * p1 + 1) // 3
    # Palette (N, 4, 3)
    pal = np.stack([p0, p1, p2, p3], axis=1)
    # Squared distance (N, 16, 4)
    diff = pix[:, :, None, :] - pal[:, None, :, :]
    dist = (diff * diff).sum(axis=-1)
    idx = np.argmin(dist, axis=-1).astype(np.uint32)
    idx[same] = 0

    shifts = (np.arange(16, dtype=np.uint32) * 2)[None, :]
    packed = np.bitwise_or.reduce(idx << shifts, axis=1)

    out = np.empty((bh * bw, 8), dtype=np.uint8)
    out[:, 0] = c0 & 0xFF
    out[:, 1] = (c0 >> 8) & 0xFF
    out[:, 2] = c1 & 0xFF
    out[:, 3] = (c1 >> 8) & 0xFF
    out[:, 4] = packed & 0xFF
    out[:, 5] = (packed >> 8) & 0xFF
    out[:, 6] = (packed >> 16) & 0xFF
    out[:, 7] = (packed >> 24) & 0xFF
    return out


def _encode_dxt5_alpha_blocks(alpha_u8: np.ndarray) -> np.ndarray:
    """Encode (H, W) uint8 alpha -> (N, 8) uint8 DXT5 8-value alpha blocks."""
    a = _pad4(alpha_u8[..., None])[..., 0]
    h, w = a.shape[:2]
    bh, bw = h // 4, w // 4
    pix = a.reshape(bh, 4, bw, 4).transpose(0, 2, 1, 3).reshape(bh * bw, 16).astype(np.int32)
    a0 = pix.max(axis=1)
    a1 = pix.min(axis=1)
    same = a0 == a1

    # 8-entry palette (valid when a0 > a1): [a0, a1, (6a0+a1)/7, ..., (a0+6a1)/7]
    pal = np.stack([
        a0, a1,
        (6 * a0 + 1 * a1 + 3) // 7,
        (5 * a0 + 2 * a1 + 3) // 7,
        (4 * a0 + 3 * a1 + 3) // 7,
        (3 * a0 + 4 * a1 + 3) // 7,
        (2 * a0 + 5 * a1 + 3) // 7,
        (1 * a0 + 6 * a1 + 3) // 7,
    ], axis=1)  # (N, 8)
    idx = np.argmin(np.abs(pix[:, :, None] - pal[:, None, :]), axis=-1).astype(np.uint64)
    idx[same] = 0

    shifts = (np.arange(16, dtype=np.uint64) * 3)[None, :]
    bits = np.bitwise_or.reduce(idx << shifts, axis=1)

    out = np.empty((bh * bw, 8), dtype=np.uint8)
    out[:, 0] = a0.astype(np.uint8)
    out[:, 1] = a1.astype(np.uint8)
    for k in range(6):
        out[:, 2 + k] = ((bits >> np.uint64(8 * k)) & np.uint64(0xFF)).astype(np.uint8)
    return out


def _dds_dxt_header(w: int, h: int, levels: int, fourcc: bytes, block_bytes: int) -> bytes:
    lin = max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * block_bytes
    flags = 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000 | (0x20000 if levels > 1 else 0)
    caps = 0x1000 | ((0x8 | 0x400000) if levels > 1 else 0)
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<7I", hdr, 4, 124, flags, h, w, lin, 0, levels)
    struct.pack_into("<I4s5I", hdr, 80, 0x4, fourcc, 0, 0, 0, 0, 0)
    struct.pack_into("<I", hdr, 76, 32)
    struct.pack_into("<I", hdr, 108, caps)
    return bytes(hdr)


def _mip_levels(rgba: np.ndarray, max_dim: int = 0):
    from PIL import Image
    arr = np.asarray(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]
    tw, th = _pot_target_size(w, h, max_dim)
    top_rgb = Image.fromarray(arr[..., :3], "RGB")
    top_a = Image.fromarray(arr[..., 3], "L")
    if (tw, th) != (w, h):
        top_rgb = top_rgb.resize((tw, th), Image.LANCZOS)
        top_a = top_a.resize((tw, th), Image.LANCZOS)
        w, h = tw, th
    lw, lh = w, h
    out = []
    while True:
        if (lw, lh) == (w, h):
            rgb, a = np.asarray(top_rgb, dtype=np.uint8), np.asarray(top_a, dtype=np.uint8)
        else:
            rgb = np.asarray(top_rgb.resize((lw, lh), Image.BOX), dtype=np.uint8)
            a = np.asarray(top_a.resize((lw, lh), Image.BOX), dtype=np.uint8)
        out.append(np.concatenate([rgb, a[..., None]], axis=-1))
        if lw == 1 and lh == 1:
            break
        lw, lh = max(1, lw // 2), max(1, lh // 2)
    return w, h, out


def dds_dxt1(rgba: np.ndarray, max_dim: int = 0) -> bytes:
    """Compressed DXT1 (BC1) opaque DDS with full mipmap chain (8× smaller than A8R8G8B8)."""
    w, h, mips = _mip_levels(rgba, max_dim=max_dim)
    body = b"".join(_encode_dxt1_blocks(m[..., :3]).tobytes() for m in mips)
    return _dds_dxt_header(w, h, len(mips), b"DXT1", 8) + body


def dds_dxt5(rgba: np.ndarray, max_dim: int = 0) -> bytes:
    """Compressed DXT5 (BC3) RGBA DDS with full mipmap chain (4× smaller than A8R8G8B8)."""
    w, h, mips = _mip_levels(rgba, max_dim=max_dim)
    chunks = []
    for m in mips:
        ab = _encode_dxt5_alpha_blocks(m[..., 3])
        cb = _encode_dxt1_blocks(m[..., :3])
        chunks.append(np.concatenate([ab, cb], axis=1).tobytes())
    return _dds_dxt_header(w, h, len(mips), b"DXT5", 16) + b"".join(chunks)


def dds_l8(gray_u8: np.ndarray) -> bytes:
    """Uncompressed 8-bit Luminance DDS (`DDPF_LUMINANCE`, 1 mip) — exact format required by AMS 2 `*_ambsh.dds`."""
    arr = np.asarray(gray_u8, dtype=np.uint8)
    if arr.ndim == 3:
        arr = arr[..., 0]
    h, w = arr.shape[:2]
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    # DDSD_CAPS | DDSD_HEIGHT | DDSD_WIDTH | DDSD_PITCH | DDSD_PIXELFORMAT
    struct.pack_into("<7I", hdr, 4, 124, 0x1 | 0x2 | 0x4 | 0x8 | 0x1000, h, w, w, 0, 1)
    # DDPF_LUMINANCE (0x20000), 8bpp, RBitMask = 0xFF
    struct.pack_into("<8I", hdr, 76, 32, 0x20000, 0, 8, 0x000000FF, 0, 0, 0)
    struct.pack_into("<I", hdr, 108, 0x1000)  # DDSCAPS_TEXTURE
    return bytes(hdr) + arr.tobytes()


def dds_encode(rgba: np.ndarray, has_alpha: bool = True, compressed: bool = True, max_dim: int = 0) -> bytes:
    """Encode (H, W, 4) uint8 RGBA as power-of-two DXT5 (alpha), DXT1 (opaque), or uncompressed A8R8G8B8."""
    if not compressed:
        return dds_argb(rgba, max_dim=max_dim)
    if has_alpha:
        return dds_dxt5(rgba, max_dim=max_dim)
    return dds_dxt1(rgba, max_dim=max_dim)


# ------------------------------------------------------------------ PBR -> legacy AMS 2 (original API)
def _load(path, size=None, mode="RGB", flip_v=False):
    from PIL import Image
    im = Image.open(path).convert(mode)
    if flip_v:
        im = im.transpose(Image.FLIP_TOP_BOTTOM)
    if size and im.size != size:
        im = im.resize(size, Image.NEAREST)
    return np.asarray(im, dtype=np.float32) / 255.0


def pbr_to_legacy(base, roughness=None, metallic=None, metal_diffuse=0.25, dielectric_spec=0.35):
    """(diffuse RGBA, specular RGBA) float arrays 0..1 from base colour (H, W, 3) and optional maps."""
    h, w = base.shape[:2]
    r = np.full((h, w), 0.6, np.float32) if roughness is None else roughness
    m = np.zeros((h, w), np.float32) if metallic is None else metallic
    gloss = np.clip(1.0 - r, 0, 1)
    mx, mn = base.max(-1), base.min(-1)
    sat = np.where(mx > 1e-4, (mx - mn) / np.maximum(mx, 1e-4), 0.0)
    keep = metal_diffuse + (0.85 - metal_diffuse) * sat
    diff = base * (1 - m[..., None]) + base * (keep * m)[..., None]
    spec_d = (gloss ** 2 * dielectric_spec)[..., None] * np.ones(3)
    spec_m = base * (0.35 + 0.65 * gloss[..., None]) * (1 - 0.6 * sat)[..., None]
    spec = spec_d * (1 - m[..., None]) + spec_m * m[..., None]
    one = np.ones((h, w, 1), np.float32)
    return np.concatenate([diff, one], -1), np.concatenate([spec, gloss[..., None]], -1)


def solid_textures(color, roughness=0.1, metallic=0.0, size=16, compressed=False):
    """{'diff'|'spec'|'norm': DDS bytes} of one colour '#rrggbb[aa]' (alpha = opacity for glass shaders)."""
    h = color.lstrip("#")
    rgba = [int(h[i:i + 2], 16) / 255.0 for i in range(0, len(h), 2)] + [1.0] * (4 - len(h) // 2)
    base = np.ones((size, size, 3), np.float32) * np.array(rgba[:3], np.float32)
    diff, spec = pbr_to_legacy(base, np.full((size, size), roughness, np.float32), np.full((size, size), metallic, np.float32))
    diff[..., 3] = rgba[3]
    norm = np.ones((size, size, 4), np.float32) * np.array([0.5, 0.5, 1.0, 1.0], np.float32)
    to8 = lambda a: np.clip(a * 255 + 0.5, 0, 255).astype(np.uint8)
    enc = (lambda a, al: dds_encode(to8(a), has_alpha=al, compressed=compressed))
    return {"diff": enc(diff, rgba[3] < 0.999), "spec": enc(spec, True), "norm": enc(norm, False)}


def glow_texture(path=None, flip_v=False, compressed=False):
    """DDS bytes of an emissive (glow) map: the image, or black (no glow) without one."""
    rgb = _load(path, flip_v=flip_v) if path else np.zeros((16, 16, 3), np.float32)
    a = np.concatenate([rgb[..., :3], np.ones(rgb.shape[:2] + (1,), np.float32)], -1)
    u8 = np.clip(a * 255 + 0.5, 0, 255).astype(np.uint8)
    return dds_encode(u8, has_alpha=False, compressed=compressed)


def material_textures(base_path, roughness_path=None, metallic_path=None, normal_path=None, flip_v=False, compressed=False):
    """{'diff'|'spec'|'norm': DDS bytes} for a custom material from PBR image files."""
    base = _load(base_path, flip_v=flip_v)
    size = (base.shape[1], base.shape[0])
    rough = _load(roughness_path, size, "L", flip_v) if roughness_path else None
    metal = _load(metallic_path, size, "L", flip_v) if metallic_path else None
    diff, spec = pbr_to_legacy(base, rough, metal)
    if normal_path:
        norm = np.concatenate([_load(normal_path, size, flip_v=flip_v), np.ones((size[1], size[0], 1), np.float32)], -1)
    else:
        norm = np.ones((size[1], size[0], 4), np.float32) * np.array([0.5, 0.5, 1.0, 1.0], np.float32)
    to8 = lambda a: np.clip(a * 255 + 0.5, 0, 255).astype(np.uint8)
    return {
        "diff": dds_encode(to8(diff), has_alpha=False, compressed=compressed),
        "spec": dds_encode(to8(spec), has_alpha=True, compressed=compressed),
        "norm": dds_encode(to8(norm), has_alpha=False, compressed=compressed),
    }


# ------------------------------------------------------------------ Assetto Corsa Kunos -> AMS 2 conversion
def _resize_rgba(arr: np.ndarray, w: int, h: int) -> np.ndarray:
    """Resize (H, W, 4) uint8 RGBA without Pillow's RGBA alpha-premultiplication (which zeroes RGB where A==0!)."""
    if arr.shape[0] == h and arr.shape[1] == w:
        return arr.copy()
    from PIL import Image
    rgb = np.array(Image.fromarray(arr[..., :3], "RGB").resize((w, h), Image.BILINEAR), dtype=np.uint8)
    a = np.array(Image.fromarray(arr[..., 3], "L").resize((w, h), Image.BILINEAR), dtype=np.uint8)
    return np.concatenate([rgb, a[..., None]], axis=-1)


def _tile_detail(detail_rgba: np.ndarray, target_h: int, target_w: int, mult: float) -> np.ndarray:
    """Tile an AC txDetail texture across (target_h, target_w) with UV multiplier `mult` (no alpha premul)."""
    max_mult = max(1.0, float(min(target_h, target_w)) / 4.0)
    m = max(1.0, min(float(mult), max_mult))
    tile_w = max(4, int(round(target_w / m)))
    tile_h = max(4, int(round(target_h / m)))
    small = _resize_rgba(detail_rgba, tile_w, tile_h)
    ry = (target_h + tile_h - 1) // tile_h
    rx = (target_w + tile_w - 1) // tile_w
    tiled = np.tile(small, (ry, rx, 1))
    return tiled[:target_h, :target_w]


def convert_txmaps_to_ams2(
    maps_rgba: np.ndarray | None,
    *,
    props: dict | None = None,
    ams_shader: str = "vehicles_basic",
    diff_rgba: np.ndarray | None = None,
    compressed: bool = True,
    max_dim: int = 1024,
) -> tuple[bytes | None, bytes | None, float]:
    """Pixel-by-pixel conversion of AC `txMaps` (`R`=specular, `G`=gloss, `B`=fresnel) -> `(spec_dds, fresnel_dds, refl_mean)`.

    Returns `(spec_dds, fresnel_dds, refl_mean)` where `fresnel_dds` is generated for non-dummy
    maps carrying spatial Fresnel variation (or `None` for 16x16 dummy constants).
    """
    if maps_rgba is None:
        return None, None, 1.0
    props = props or {}

    def _p1(name, default):
        v = props.get(name)
        if v is None:
            return default
        return float(v[0]) if isinstance(v, (list, tuple)) else float(v)

    ks_spec = max(0.0, min(_p1("ksSpecular", 0.3), 5.0))
    ks_exp = max(1.0, min(_p1("ksSpecularEXP", 40.0), 1024.0))
    maps_is_dummy = max(maps_rgba.shape[:2]) <= 32
    mf = maps_rgba.astype(np.float32) / 255.0
    refl_mean = float(np.mean(mf[..., 2]))

    if ams_shader == "wheels_disc":
        if maps_is_dummy:
            spec_u8 = np.full((16, 16, 4), [104, 104, 104, 56], dtype=np.uint8)
            return dds_encode(spec_u8, has_alpha=True, compressed=compressed), None, refl_mean
        si = np.clip(0.30 + mf[..., 0] * 0.40, 0.20, 0.72)
        gl = np.clip(0.18 + mf[..., 1] * 0.25, 0.15, 0.45)
        spec_arr = np.stack([si, si, si, gl], axis=-1)
        out_spec = dds_encode(
            np.clip(spec_arr * 255.0 + 0.5, 0, 255).astype(np.uint8),
            has_alpha=True, compressed=compressed, max_dim=min(max_dim, 512) if max_dim else 512,
        )
        return out_spec, None, refl_mean

    if ams_shader == "bodywork2":
        if maps_is_dummy:
            spec_u8 = np.full((16, 16, 4), [82, 82, 82, 84], dtype=np.uint8)
            return dds_encode(spec_u8, has_alpha=True, compressed=compressed), None, refl_mean
        spec_int = np.clip(0.22 + mf[..., 0] * 0.24, 0.16, 0.48)
        gloss = np.clip(0.24 + mf[..., 1] * 0.22, 0.20, 0.48)
        spec_arr = np.stack([spec_int, spec_int, spec_int, gloss], axis=-1)
        out_spec = dds_encode(
            np.clip(spec_arr * 255.0 + 0.5, 0, 255).astype(np.uint8),
            has_alpha=True, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024,
        )
    else:
        spec_int = np.clip(mf[..., 0] * min(ks_spec, 1.2) * 0.75, 0.0, 0.85)
        gloss_cap = 0.48 if ks_exp < 50.0 else (0.72 if ks_exp < 160.0 else 0.88)
        gloss = np.clip(mf[..., 1] * gloss_cap, 0.04, gloss_cap)
        if diff_rgba is not None:
            d_rs = _resize_rgba(diff_rgba, maps_rgba.shape[1], maps_rgba.shape[0]).astype(np.float32)[..., :3] / 255.0
            tint = 0.75 + 0.25 * d_rs
        else:
            tint = 1.0
        spec_rgb = np.clip(spec_int[..., None] * tint, 0.0, 0.85)
        spec_arr = np.concatenate([spec_rgb, gloss[..., None]], axis=-1)
        out_spec = dds_encode(
            np.clip(spec_arr * 255.0 + 0.5, 0, 255).astype(np.uint8),
            has_alpha=True, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024,
        )

    out_fresnel = None
    if not maps_is_dummy and float(np.std(mf[..., 2])) > 0.01:
        fb = np.clip(mf[..., 2] * 255.0 + 0.5, 0, 255).astype(np.uint8)
        fres_rgba = np.stack([fb, fb, fb, np.full_like(fb, 255)], axis=-1)
        out_fresnel = dds_encode(
            fres_rgba, has_alpha=False, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024,
        )
    return out_spec, out_fresnel, refl_mean


def flat_normal_dds(size: int = 16, compressed: bool = True) -> bytes:
    """Flat tangent-space normal map (128, 128, 255, 255)."""
    arr = np.empty((size, size, 4), dtype=np.uint8)
    arr[..., 0] = 128
    arr[..., 1] = 128
    arr[..., 2] = 255
    arr[..., 3] = 255
    return dds_encode(arr, has_alpha=False, compressed=compressed)


def radial_blur_rgba(rgba: np.ndarray, steps: int = 16, angle_deg: float = 36.0) -> np.ndarray:
    """Generate a spinning radial-blur version of a wheel/rim texture for AMS 2 blurredDiffuse/Specular."""
    arr = np.asarray(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]
    if min(h, w) < 64:
        return arr.copy()
    from PIL import Image
    im = Image.fromarray(arr, "RGBA")
    mask_im = Image.new("L", (w, h), 255)
    base_f = arr.astype(np.float32)
    acc = np.zeros(arr.shape, dtype=np.float32)
    for i in range(steps):
        ang = -angle_deg * 0.5 + (angle_deg * i / max(1, steps - 1))
        rot = np.asarray(im.rotate(ang, resample=Image.BILINEAR), dtype=np.float32)
        rot_mask = np.asarray(mask_im.rotate(ang, resample=Image.BILINEAR), dtype=np.uint8)
        rot = np.where((rot_mask >= 128)[..., None], rot, base_f)
        acc += rot
    return np.clip(acc / steps + 0.5, 0, 255).astype(np.uint8)


def linear_wrap_blur_rgba(
    rgba: np.ndarray,
    axis: int = 0,
    radius_frac: float = 0.06,
    steps: int = 15,
) -> np.ndarray:
    """Periodic wrap-around motion blur for cylindrical tyre tread strips (no dark corners or UV seams)."""
    arr = np.asarray(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]
    if min(h, w) < 16 or steps <= 1:
        return arr.copy()
    dim = h if axis == 0 else w
    max_px = max(1, int(round(dim * float(radius_frac))))
    base_f = arr.astype(np.float32)
    shifts = np.linspace(-max_px, max_px, steps)
    acc = np.zeros(arr.shape, dtype=np.float32)
    for sh in shifts:
        s0 = int(math.floor(float(sh)))
        frac = float(sh) - s0
        r0 = np.roll(base_f, s0, axis=axis)
        if abs(frac) > 1e-4:
            r1 = np.roll(base_f, s0 + 1, axis=axis)
            acc += r0 * (1.0 - frac) + r1 * frac
        else:
            acc += r0
    return np.clip(acc / len(shifts) + 0.5, 0, 255).astype(np.uint8)


def ac_maps_to_ams2(
    diff_bytes: bytes = None,
    maps_bytes: bytes = None,
    norm_bytes: bytes = None,
    detail_bytes: bytes = None,
    detail_norm_bytes: bytes = None,
    emissive_bytes: bytes = None,
    props: dict = None,
    ams_shader: str = "vehicles_basic",
    keep_alpha: bool = False,
    is_light: bool = False,
    bake_detail: bool = True,
    compressed: bool = True,
    max_dim: int = 2048,
    mat_name: str = "",
    detail_name: str = "",
    diff_name: str = "",
    force_glow_rgb: tuple | None = None,
    ac_shader: str = "",
):
    """Convert AC Kunos texture bytes + shader properties -> AMS 2 DDS dict.

    Returns dict(diff, spec, norm, glow, has_normal, params, uv_scale, ao_rgb).
      - Repeating micro-pattern detail materials (carbon, alcantara, leather, interior plastic grain,
        brushed metal, scratches — even when AC left `detailUVMultiplier` at 0 or 1!) emit crisp native
        `txDetail` + `txNormalDetail` with hardware WRAP tiling (`uv_scale`) and return `ao_rgb` so
        `kn5_geometry` bakes per-vertex AO into `COLOR0`.
      - Exterior unpainted plastics (`bodywork_plastic`) match `porsche_992_cup_plastic_black.mtx`.
      - Glass & headlight lenses (`glass`) match `generic_windows.mtx` / `generic_lightglass.mtx` crystal
        specular/Fresnel while keeping dark headlight glass translucent and interior glass clear.
      - Non-light metallic/grey/exhaust solid-white placeholders (`WHITE.dds`) become brushed steel.
    """
    props = props or {}
    mat_name_l = (mat_name or "").lower()
    det_name_l = (detail_name or "").lower()

    def p1(name, default):
        v = props.get(name)
        if v is None:
            return default
        return float(v[0]) if isinstance(v, (list, tuple)) else float(v)

    def p3(name, default):
        v = props.get(name)
        if v is None:
            return default
        if isinstance(v, (list, tuple)) and len(v) >= 3 and isinstance(v[2], (list, tuple)):
            return tuple(float(x) for x in v[2][:3])
        return default

    ks_spec = max(0.0, min(p1("ksSpecular", 0.3), 4.0))
    ks_exp = max(1.0, min(p1("ksSpecularEXP", 40.0), 1024.0))
    ks_diff = max(0.0, min(p1("ksDiffuse", 0.4), 2.0))
    ks_amb = max(0.0, min(p1("ksAmbient", 0.3), 2.0))
    fres_c = max(0.0, min(p1("fresnelC", 0.08), 1.0))
    fres_max = max(0.0, min(p1("fresnelMaxLevel", 0.4), 1.0))
    use_detail = p1("useDetail", 0.0) > 0.5
    detail_mult = p1("detailUVMultiplier", 1.0)
    ks_emissive = p3("ksEmissive", (0.0, 0.0, 0.0))
    has_uvmult = ("uvmult" in (ac_shader or "").lower()) or ("diffuseMult" in props) or ("normalMult" in props)
    diff_uv_mult = float(np.clip(1.0 + max(0.0, p1("diffuseMult", 0.0)), 1.0, 400.0)) if has_uvmult else 1.0
    norm_uv_mult = float(np.clip(1.0 + max(0.0, p1("normalMult", 0.0)), 1.0, 400.0)) if has_uvmult else 1.0

    is_paint = (ams_shader == "bodywork2")
    is_plastic = (ams_shader == "bodywork_plastic")
    is_carbon = ams_shader in ("bodywork_carbon", "bodywork_carbon_cpit", "dash_carbon")
    is_glass = ams_shader in ("glass", "glass_windscreen")
    is_alcantara = (ams_shader == "vehicles_basic_alcantara")
    is_int_plastic = (ams_shader == "vehicles_basic_plastic")
    is_chrome = (ams_shader == "vehicles_basic_chrome")
    is_disc = (ams_shader == "wheels_disc")
    is_int_glass = is_glass and (
        mat_name_l.startswith("int_")
        or any(k in mat_name_l for k in ("int_window", "int_windshield", "int_glass"))
    )
    is_light_glass = is_glass and any(k in mat_name_l for k in ("light", "lamp", "headlight", "taillight"))

    # --- 1. Diffuse (generalized hardware-tiled detail for ALL repeating micro-patterns) ---
    diff_rgba = decode_image_bytes(diff_bytes) if diff_bytes else None
    det_rgba = decode_image_bytes(detail_bytes) if (bake_detail and use_detail and detail_bytes) else None

    det_is_white = False
    det_std = 0.0
    if det_rgba is not None:
        det_std = float(det_rgba[..., :3].std())
        det_is_white = (float(det_rgba[..., :3].mean()) > 250.0 and det_std < 2.0)

    # Never hardware-tile UV-mapped colour atlases (e.g. INT_Steer_Colour.dds, INT_Electronics_Colour.dds)
    det_is_colour_atlas = (
        any(k in det_name_l for k in ("colour", "color", "decal", "logo", "badge", "livery", "skin", "banner", "gauge", "dial", "display"))
        or det_std >= 45.0
    )

    has_detail_mask = (diff_rgba is not None and float(diff_rgba[..., 3].min()) < 250.0)
    is_ao_only_diff = False
    if diff_rgba is not None:
        d_rgb = diff_rgba[..., :3].astype(np.int16)
        chroma = float(np.maximum(np.abs(d_rgb[..., 0] - d_rgb[..., 1]), np.abs(d_rgb[..., 1] - d_rgb[..., 2])).mean())
        a_mean = float(diff_rgba[..., 3].mean())
        d_std = float(diff_rgba[..., :3].std())
        if chroma < 16.0:
            if a_mean < 35.0:
                is_ao_only_diff = True
            elif (
                not any(k in det_name_l for k in ("scratch", "dirt", "dust"))
                and (
                    is_carbon
                    or is_alcantara
                    or ams_shader in ("leather_interior", "dash_plastic", "vehicles_basic_plastic", "openwheel_cockpit")
                )
                and ((a_mean < 220.0 and d_std < 48.0) or (max(diff_rgba.shape[:2]) <= 64 and d_std < 8.0))
            ):
                is_ao_only_diff = True

    _pattern_tokens = (
        "carbon", "alcnt", "alcantara", "leather", "pleather", "suede", "plastic",
        "fabric", "cloth", "carpet", "metal", "scratch", "noise", "grain", "woven",
        "mesh", "stitch", "foam", "rubber", "grip", "dash", "seat", "sw_",
        "grille", "grill", "perforat", "weave", "hex", "honeycomb",
    )
    is_repeating_pattern = (
        detail_mult >= 2.0
        or detail_norm_bytes is not None
        or any(k in det_name_l for k in _pattern_tokens)
        or any(k in mat_name_l for k in ("int_dash", "int_seat", "int_sw_", "alcantara", "leather", "suede", "carbon", "grille", "grill"))
    )

    # Bodywork2 must NEVER punch Alpha=0 carbon holes on BODY meshes (AC ports have no carbon sub-mesh underneath).
    # Carbon/matte/metallic finishes are handled via _spec + scalar fresnelFactor or dedicated pure-carbon meshes.
    is_mixed_paint_carbon = False

    # Activate D3D hardware WRAP tiling for ALL repeating micro-patterns (carbon, alcantara, leather,
    # interior plastic grain, grilles, scratches, brushed metal) — even when AC left detailUVMultiplier at 0 or 1!
    use_hw_detail = (
        bake_detail
        and (use_detail or (detail_mult >= 2.0 and is_repeating_pattern))
        and det_rgba is not None
        and not det_is_white
        and not det_is_colour_atlas
        and is_ao_only_diff
        and is_repeating_pattern
        and ams_shader not in ("bodywork2", "bodywork_plastic", "glass", "glass_windscreen", "dashboard_glass", "mirror", "hud_solid", "lightglow_billboard")
        and not keep_alpha
    )

    uv1_scale = 1.0
    if (
        not use_hw_detail
        and det_rgba is not None
        and not det_is_white
        and (use_detail or detail_mult >= 2.0)
        and detail_mult > 1.01
        and is_repeating_pattern
    ):
        uv1_scale = float(detail_mult)

    is_interior_fabric = is_alcantara or is_int_plastic or (
        use_hw_detail
        and not is_carbon
        and any(k in (det_name_l + " " + mat_name_l) for k in (
            "alcnt", "alcantara", "leather", "pleather", "suede", "plastic",
            "dash", "seat", "sw_", "handle", "grip", "fabric", "cloth", "carpet",
        ))
    )

    uv_scale = 1.0
    norm_extra_tile = 1.0
    raw_diff_rgba = diff_rgba
    ao_rgb = None
    out_mixed_vinyls = None
    will_bake_detail = (not use_hw_detail) and (det_rgba is not None) and (not det_is_white) and has_detail_mask

    if (
        not use_hw_detail
        and has_uvmult
        and ams_shader not in ("bodywork2", "glass", "glass_windscreen", "dashboard_glass", "mirror", "hud_solid", "display_lcd", "leds_emissive", "lightglow_billboard")
    ):
        if diff_uv_mult > 1.05:
            uv_scale = diff_uv_mult
            if norm_uv_mult > diff_uv_mult * 1.4:
                norm_extra_tile = min(norm_uv_mult / diff_uv_mult, 8.0)
        elif norm_uv_mult > 1.05:
            # Preserve 1x diffuse decals/logos (e.g. steering wheel leather grip with center emblem) while tiling normal micro-grain
            norm_extra_tile = min(norm_uv_mult, 12.0)

    # Compute AC ksDiffuse/ksAmbient albedo gain for non-paint, non-plastic, non-glass, non-light opaque materials
    eff_diff = 0.7 * ks_diff + 0.3 * ks_amb
    albedo_gain = 1.0
    if (
        ams_shader not in ("bodywork2", "bodywork_plastic", "glass", "glass_windscreen", "dashboard_glass", "mirror", "hud_solid", "lightglow_billboard")
        and not is_light
        and max(ks_emissive) < 0.1
        and eff_diff < 0.36
    ):
        albedo_gain = float(np.clip((max(eff_diff, 0.02) / 0.38) ** 0.72, 0.25, 1.0))

    # Detect non-light exhaust/grey/metal solid-white placeholders (e.g. EXHAUST sharing WHITE.dds on MAT GREY)
    is_brushed_metal = False
    if (
        not is_light
        and ams_shader in ("vehicles_basic", "vehicles_basic_chrome", "wheels")
        and not use_hw_detail
        and diff_rgba is not None
        and max(diff_rgba.shape[:2]) <= 32
        and float(diff_rgba[..., :3].mean()) > 248.0
        and float(diff_rgba[..., :3].std()) < 2.0
        and any(k in mat_name_l for k in ("grey", "gray", "exhaust", "metal", "steel", "chrome", "alu", "silver", "pipe", "muffler", "tip", "titan"))
    ):
        is_brushed_metal = True

    if use_hw_detail:
        if detail_mult >= 2.0:
            uv_scale = float(detail_mult)
        else:
            uv_scale = 24.0 if any(k in (det_name_l + " " + mat_name_l) for k in ("leather", "pleather", "alcnt", "alcantara", "suede", "dash")) else 20.0
        ao_rgb = diff_rgba[..., :3].copy()
        work = det_rgba.copy()
        # Preserve grain stored in txDetail alpha when RGB is completely uniform (e.g. plastic_dark.dds)
        if float(work[..., :3].std()) < 2.0 and float(work[..., 3].std()) > 5.0:
            a_mod = 0.84 + 0.32 * (work[..., 3:4].astype(np.float32) / 255.0)
            work[..., :3] = np.clip(work[..., :3].astype(np.float32) * a_mod + 0.5, 0, 255).astype(np.uint8)
        work[..., 3] = 255
        src_luma = float(work[..., :3].mean())
        src_std = float(work[..., :3].std())
        if is_interior_fabric and src_luma < 44.0:
            # Lift ultra-dark interior leather/alcantara/plastic (e.g. leather2.dds m=15.6, plastic_dark m=39)
            # to realistic shadowed charcoal while keeping fine grain contrast intact
            target_luma = 42.0 if "leather" in det_name_l or "dash" in mat_name_l else 46.0
            delta = target_luma - src_luma
            work[..., :3] = np.clip(work[..., :3].astype(np.float32) + delta + 0.5, 16, 255).astype(np.uint8)
        elif is_carbon and src_std >= 4.0:
            if src_luma < 48.0:
                delta = min(18.0, 50.0 - src_luma)
                work[..., :3] = np.clip(work[..., :3].astype(np.float32) + delta + 0.5, 14, 255).astype(np.uint8)
        else:
            gain = max(albedo_gain, 0.78) if src_luma < 60.0 else albedo_gain
            if gain < 0.99:
                work[..., :3] = np.clip(work[..., :3].astype(np.float32) * gain + 0.5, 0, 255).astype(np.uint8)
        if uv_scale > 1.05 and max(work.shape[:2]) <= 128:
            th_u = max(256, work.shape[0] * max(1, 256 // max(work.shape[:2])))
            tw_u = max(256, work.shape[1] * max(1, 256 // max(work.shape[:2])))
            from PIL import Image as _PilImg
            work = np.array(_PilImg.fromarray(work, "RGBA").resize((tw_u, th_u), _PilImg.NEAREST), dtype=np.uint8)
        out_diff = dds_encode(work, has_alpha=False, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024)
        diff_rgba = work
    elif is_brushed_metal:
        work = np.full((16, 16, 4), [122, 124, 128, 255], dtype=np.uint8)
        out_diff = dds_encode(work, has_alpha=False, compressed=compressed)
        diff_rgba = work
    else:
        if is_disc and diff_rgba is not None and not is_light:
            d_mean = float(diff_rgba[..., :3].mean())
            if d_mean > 140.0:
                albedo_gain = min(albedo_gain, 92.0 / d_mean)

        src_luma_d = float(diff_rgba[..., :3].mean()) if diff_rgba is not None else 255.0
        src_std_d = float(diff_rgba[..., :3].std()) if diff_rgba is not None else 0.0
        is_carbon_weave = is_carbon and diff_rgba is not None and src_std_d >= 4.0
        need_carbon_lift = is_carbon_weave and src_luma_d < 48.0
        need_tiny_tile_upscale = (uv_scale > 1.05) and diff_rgba is not None and max(diff_rgba.shape[:2]) <= 128
        need_albedo_scale = (albedo_gain < 0.96) and not is_carbon_weave
        need_black_lift = (
            not is_light
            and ams_shader in (
                "vehicles_basic", "vehicles_basic_alphatest", "vehicles_basic_alcantara",
                "vehicles_basic_plastic", "bodywork_plastic", "bodywork_carbon", "bodywork_carbon_cpit",
                "dash_plastic", "dash_carbon", "mechanical_metal", "openwheel_cockpit", "openwheel_cockpit_metal",
            )
            and diff_rgba is not None
            and src_luma_d < 8.0
            and src_std_d < 3.0
        )
        need_redlight_tint = bool(is_light and force_glow_rgb is not None)
        need_opaque_alpha_fix = (not keep_alpha) and (
            is_paint or (diff_rgba is not None and int(diff_rgba[..., 3].min()) < 255)
        )
        need_shader_diff_fix = is_glass or is_plastic or need_black_lift or need_carbon_lift or need_tiny_tile_upscale or need_redlight_tint or need_opaque_alpha_fix

        diff_passthrough = (
            diff_bytes is not None
            and is_ams2_dds(diff_bytes, require_mips=True)
            and not will_bake_detail
            and not need_albedo_scale
            and not need_shader_diff_fix
            and (keep_alpha or (dds_info(diff_bytes)["fourcc"] == "DXT1"))
            and (not max_dim or max(dds_info(diff_bytes)["width"], dds_info(diff_bytes)["height"]) <= max_dim)
        )
        if diff_passthrough:
            out_diff = diff_bytes
        else:
            if diff_rgba is None:
                g = int(np.clip(ks_diff * 180, 15, 220))
                diff_rgba = np.full((16, 16, 4), [g, g, g, 255], dtype=np.uint8)
            work = diff_rgba.copy()
            if will_bake_detail:
                dh, dw = det_rgba.shape[:2]
                h, w = work.shape[:2]
                if max(w, h) < min(max(dw, dh), 512):
                    tw, th = _pot_target_size(min(dw, 512), min(dh, 512), max_dim)
                    work = _resize_rgba(work, tw, th)
                    h, w = work.shape[:2]
                elif max_dim and max(w, h) > max_dim:
                    tw, th = _pot_target_size(w, h, max_dim)
                    work = _resize_rgba(work, tw, th)
                    h, w = work.shape[:2]
                tiled = _tile_detail(det_rgba, h, w, detail_mult).astype(np.float32) / 255.0
                alpha = work[..., 3:4].astype(np.float32) / 255.0
                base_f = work[..., :3].astype(np.float32) / 255.0
                det_mod = tiled[..., :3] * (1.0 - alpha) + alpha
                blended = base_f * det_mod
                work[..., :3] = np.clip(blended * 255.0 + 0.5, 0, 255).astype(np.uint8)
            if need_redlight_tint:
                # Rear brake/rain lamp sharing WHITE.dds -> smoked dark ruby when off, vivid red glow when lit
                if float(work[..., :3].mean()) > 200.0 and float(work[..., :3].std()) < 10.0:
                    work[..., 0] = 110
                    work[..., 1] = 16
                    work[..., 2] = 14
            elif need_black_lift:
                work[..., 0] = np.maximum(work[..., 0], 22)
                work[..., 1] = np.maximum(work[..., 1], 22)
                work[..., 2] = np.maximum(work[..., 2], 24)
            elif need_carbon_lift:
                # Preserve dark carbon weave contrast cleanly without crushing under AMS 2 cockpit lighting
                delta = min(18.0, 50.0 - float(work[..., :3].mean()))
                work[..., :3] = np.clip(work[..., :3].astype(np.float32) + delta + 0.5, 14, 255).astype(np.uint8)
            elif is_plastic:
                # Lift pure pitch-black exterior plastic (e.g. BLACK.dds / dark PLASTIC.dds) to DXT1-safe charcoal (~24)
                if float(work[..., :3].mean()) < 26.0:
                    work[..., 0] = np.maximum(work[..., 0], 24)
                    work[..., 1] = np.maximum(work[..., 1], 24)
                    work[..., 2] = np.maximum(work[..., 2], 26)
            elif is_glass:
                a_ch = work[..., 3]
                luma = work[..., :3].mean(axis=-1)
                if int(a_ch.max()) < 8:
                    # Empty transparent glass texture (e.g. GLASS.dds 16x16 all zeros) -> crystal glass tint
                    work[..., 0] = 24 if is_int_glass else 28
                    work[..., 1] = 28 if is_int_glass else 34
                    work[..., 2] = 30 if is_int_glass else 38
                    work[..., 3] = 18 if is_int_glass else 34
                elif is_int_glass:
                    # Keep interior cockpit windows clear so driver view is never overly dark
                    dark_pane = luma < 45.0
                    work[..., 3] = np.where(dark_pane, np.minimum(a_ch, 24), a_ch).astype(np.uint8)
                else:
                    # Soften overly opaque pitch-black headlight/taillight lenses (e.g. FRONT_GLASS_LIGHTS A=230)
                    # while preserving opaque bright logos/sunstrips/decals (luma >= 25)!
                    dark_lens = (luma < 25.0) & (a_ch > 120)
                    if dark_lens.any():
                        work[..., 3] = np.where(dark_lens, np.minimum(a_ch, 96), a_ch).astype(np.uint8)
                        work[..., 0] = np.where(dark_lens, np.maximum(work[..., 0], 18), work[..., 0]).astype(np.uint8)
                        work[..., 1] = np.where(dark_lens, np.maximum(work[..., 1], 22), work[..., 1]).astype(np.uint8)
                        work[..., 2] = np.where(dark_lens, np.maximum(work[..., 2], 26), work[..., 2]).astype(np.uint8)
            elif need_albedo_scale:
                src_luma = float(work[..., :3].mean())
                gain = max(albedo_gain, 0.72) if src_luma < 50.0 else albedo_gain
                work[..., :3] = np.clip(work[..., :3].astype(np.float32) * gain + 0.5, 0, 255).astype(np.uint8)
            if not keep_alpha:
                work[..., 3] = 255
            if uv_scale > 1.05 and max(work.shape[:2]) <= 128:
                th_u = max(256, work.shape[0] * max(1, 256 // max(work.shape[:2])))
                tw_u = max(256, work.shape[1] * max(1, 256 // max(work.shape[:2])))
                from PIL import Image as _PilImg
                work = np.array(_PilImg.fromarray(work, "RGBA").resize((tw_u, th_u), _PilImg.NEAREST), dtype=np.uint8)
            out_diff = dds_encode(work, has_alpha=keep_alpha, compressed=compressed, max_dim=max_dim)
            diff_rgba = work

    # --- 2. Specular & Fresnel (calibrated to AMS 2 Madness Engine shaders) ---
    maps_rgba = decode_image_bytes(maps_bytes) if maps_bytes else None
    refl_mean = 1.0
    out_fresnel = None

    if is_glass:
        # Crystal-clear automotive glass specular (matches generic_windows.mtx / generic_lightglass.mtx)
        sv, gv = (165, 220) if is_int_glass else (225, 240)
        spec_u8 = np.full((16, 16, 4), [sv, sv, sv, gv], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_brushed_metal or is_chrome:
        sv, gv = (205, 225) if is_chrome else (165, 190)
        spec_u8 = np.full((16, 16, 4), [sv, sv, sv + 3 if is_chrome else 168, gv], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_disc:
        conv_m = convert_txmaps_to_ams2(maps_rgba, props=props, ams_shader="wheels_disc", compressed=compressed, max_dim=max_dim)
        if conv_m[0] is not None:
            out_spec, _, refl_mean = conv_m
        else:
            spec_u8 = np.full((16, 16, 4), [104, 104, 104, 56], dtype=np.uint8)
            out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_alcantara:
        # Calibrated to common_darkgrey.dds used by generic_alcantara_black.mtx
        spec_u8 = np.full((16, 16, 4), [49, 50, 49, 48], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_int_plastic:
        # Calibrated to common_plastic_spec.dds used by generic_plastic.mtx (~130 RGB, ~52 A)
        spec_u8 = np.full((16, 16, 4), [128, 128, 128, 52], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_plastic:
        # Matches common_paint_spec.dds / plastic trim spec
        spec_u8 = np.full((16, 16, 4), [82, 82, 82, 110], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_paint:
        # Real AMS 2 bodywork2.fx paint uses controlled spec (~82 RGB, ~84 A) + raceCarPaint=true + fresnelFactor=0.67
        conv_m = convert_txmaps_to_ams2(maps_rgba, props=props, ams_shader="bodywork2", compressed=compressed, max_dim=max_dim)
        if conv_m[0] is not None:
            out_spec, out_fresnel, refl_mean = conv_m
        else:
            spec_u8 = np.full((16, 16, 4), [82, 82, 82, 84], dtype=np.uint8)
            out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif is_interior_fabric:
        # Soft satin sheen matching generic_alcantara_black.mtx so leather/alcantara/SW plastic grain reads cleanly
        spec_u8 = np.full((16, 16, 4), [62, 62, 62, 72], dtype=np.uint8)
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)
    elif maps_rgba is not None and not use_hw_detail:
        out_spec, out_fresnel, refl_mean = convert_txmaps_to_ams2(
            maps_rgba, props=props, ams_shader=ams_shader, diff_rgba=diff_rgba, compressed=compressed, max_dim=max_dim,
        )
    else:
        # Compact 16x16 spec/gloss map from scalar ksSpecular & ksSpecularEXP (also used for tiled detail mats)
        if is_carbon:
            s_val, g_val = 0.26, 0.34
        else:
            s_val = float(np.clip(ks_spec * 0.35, 0.06, 0.75))
            g_val = float(np.clip(math.log2(max(ks_exp, 1.0)) / 9.5, 0.08, 0.78))
        spec_u8 = np.empty((16, 16, 4), dtype=np.uint8)
        spec_u8[..., :3] = int(round(s_val * 255))
        spec_u8[..., 3] = int(round(g_val * 255))
        out_spec = dds_encode(spec_u8, has_alpha=True, compressed=compressed)

    # --- 3. Normal (prefer txNormalDetail when using hardware-tiled detail or flat base normal) ---
    src_norm = detail_norm_bytes if (use_hw_detail and detail_norm_bytes) else norm_bytes
    if (
        src_norm is not detail_norm_bytes
        and will_bake_detail
        and detail_norm_bytes
        and is_repeating_pattern
    ):
        base_n = decode_image_bytes(norm_bytes) if norm_bytes else None
        if base_n is None or float(base_n[..., :2].std()) < 3.0:
            src_norm = detail_norm_bytes
            norm_extra_tile = max(norm_extra_tile, min(max(detail_mult, 1.0), 12.0))
    out_norm = None
    has_norm = False
    if src_norm:
        n_rgba = decode_image_bytes(src_norm)
        needs_z_fix = (n_rgba is not None and float(n_rgba[..., 2].mean()) < 25.0)
        needs_norm_tile = (n_rgba is not None and norm_extra_tile > 1.05)
        needs_norm_upscale = (n_rgba is not None and uv_scale > 1.05 and max(n_rgba.shape[:2]) <= 128)
        if (
            not needs_z_fix
            and not needs_norm_tile
            and not needs_norm_upscale
            and is_ams2_dds(src_norm, require_mips=True)
            and (not max_dim or max(dds_info(src_norm)["width"], dds_info(src_norm)["height"]) <= max_dim)
        ):
            out_norm = src_norm
            has_norm = True
        elif n_rgba is not None:
            if needs_z_fix:
                nx = n_rgba[..., 0].astype(np.float32) / 127.5 - 1.0
                ny = n_rgba[..., 1].astype(np.float32) / 127.5 - 1.0
                nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
                n_rgba = n_rgba.copy()
                n_rgba[..., 2] = np.clip((nz * 0.5 + 0.5) * 255.0 + 0.5, 128, 255).astype(np.uint8)
                n_rgba[..., 3] = 255
            if needs_norm_tile:
                nt_dim = min(max_dim or 1024, max(512, n_rgba.shape[1], n_rgba.shape[0]))
                n_rgba = _tile_detail(n_rgba, nt_dim, nt_dim, norm_extra_tile)
                n_rgba[..., 2] = np.maximum(n_rgba[..., 2], 128)
                n_rgba[..., 3] = 255
            elif needs_norm_upscale:
                th_u = max(256, n_rgba.shape[0] * max(1, 256 // max(n_rgba.shape[:2])))
                tw_u = max(256, n_rgba.shape[1] * max(1, 256 // max(n_rgba.shape[:2])))
                from PIL import Image as _PilImg
                n_rgba = np.array(_PilImg.fromarray(n_rgba, "RGBA").resize((tw_u, th_u), _PilImg.NEAREST), dtype=np.uint8)
                n_rgba[..., 3] = 255
            out_norm = dds_encode(n_rgba, has_alpha=False, compressed=compressed, max_dim=max_dim)
            has_norm = True

    # --- 4. Emissive / Glow ---
    out_glow = None
    if is_light and force_glow_rgb is not None:
        r_g, g_g, b_g = (int(np.clip(c, 0, 255)) for c in force_glow_rgb[:3])
        em_rgba = decode_image_bytes(emissive_bytes) if emissive_bytes else None
        has_em_detail = em_rgba is not None and (float(em_rgba[..., :3].std()) > 4.0 or int(em_rgba[..., 3].min()) < 245)
        src_diff = raw_diff_rgba if raw_diff_rgba is not None else diff_rgba
        has_diff_detail = src_diff is not None and (float(src_diff[..., :3].std()) > 4.0 or int(src_diff[..., 3].min()) < 245)
        mask_src = em_rgba if has_em_detail else (src_diff if has_diff_detail else None)
        if mask_src is not None:
            lum = mask_src[..., :3].max(axis=-1).astype(np.float32) / 255.0
            if int(mask_src[..., 3].min()) < 245:
                lum *= (mask_src[..., 3].astype(np.float32) / 255.0)
            mask = np.clip((lum - 0.12) / 0.78, 0.0, 1.0)
            glow_rgb = np.array([r_g, g_g, b_g], dtype=np.float32)
            g_arr = np.zeros(mask_src.shape[:2] + (4,), dtype=np.uint8)
            g_arr[..., :3] = np.clip(mask[..., None] * glow_rgb[None, None, :], 0, 255).astype(np.uint8)
            g_arr[..., 3] = 255
            out_glow = dds_encode(g_arr, has_alpha=False, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024)
        else:
            g_arr = np.full((16, 16, 4), [r_g, g_g, b_g, 255], dtype=np.uint8)
            out_glow = dds_encode(g_arr, has_alpha=False, compressed=compressed)
    elif emissive_bytes:
        if is_ams2_dds(emissive_bytes, require_mips=True):
            out_glow = emissive_bytes
        else:
            e_rgba = decode_image_bytes(emissive_bytes)
            if e_rgba is not None:
                out_glow = dds_encode(e_rgba, has_alpha=False, compressed=compressed, max_dim=max_dim)
    elif is_disc:
        # Synthesize orange-red brake disc thermal glow matching common_disc_glow_02_diff.dds ([201, 54, 0])
        if diff_rgba is not None and min(diff_rgba.shape[:2]) >= 64 and float(diff_rgba[..., :3].std()) > 4.0:
            dl = diff_rgba[..., :3].mean(axis=-1).astype(np.float32)
            lo = float(np.percentile(dl, 28))
            hi = max(lo + 12.0, float(np.percentile(dl, 92)))
            mask = np.clip((dl - lo) / (hi - lo), 0.0, 1.0)
            glow = np.zeros(diff_rgba.shape[:2] + (4,), dtype=np.uint8)
            glow[..., 0] = np.clip(mask * 235.0, 0, 255).astype(np.uint8)
            glow[..., 1] = np.clip(mask * 64.0, 0, 255).astype(np.uint8)
            glow[..., 2] = np.clip(mask * 4.0, 0, 255).astype(np.uint8)
            glow[..., 3] = np.clip(mask * 240.0, 0, 255).astype(np.uint8)
            out_glow = dds_encode(glow, has_alpha=True, compressed=compressed, max_dim=min(max_dim, 512) if max_dim else 512)
        else:
            yy, xx = np.mgrid[0:64, 0:64].astype(np.float32) / 63.0 - 0.5
            rr = np.sqrt(xx * xx + yy * yy)
            ring = np.clip(1.0 - np.abs(rr - 0.34) / 0.14, 0.0, 1.0)
            glow = np.zeros((64, 64, 4), dtype=np.uint8)
            glow[..., 0] = np.clip(ring * 235.0, 0, 255).astype(np.uint8)
            glow[..., 1] = np.clip(ring * 64.0, 0, 255).astype(np.uint8)
            glow[..., 2] = np.clip(ring * 4.0, 0, 255).astype(np.uint8)
            glow[..., 3] = np.clip(ring * 240.0, 0, 255).astype(np.uint8)
            out_glow = dds_encode(glow, has_alpha=True, compressed=compressed)
    elif is_light:
        em_max = max(ks_emissive)
        src_diff = raw_diff_rgba if raw_diff_rgba is not None else diff_rgba
        if src_diff is not None:
            g_arr = src_diff.copy()
            if em_max > 0.05:
                scale = np.array([c / em_max for c in ks_emissive], dtype=np.float32)
                g_arr[..., :3] = np.clip(g_arr[..., :3].astype(np.float32) * scale[None, None, :], 0, 255).astype(np.uint8)
            if int(src_diff[..., 3].min()) < 245:
                alpha_f = src_diff[..., 3:4].astype(np.float32) / 255.0
                g_arr[..., :3] = np.clip(g_arr[..., :3].astype(np.float32) * alpha_f, 0, 255).astype(np.uint8)
            if float(src_diff[..., :3].std()) > 4.0:
                dark = src_diff[..., :3].max(axis=-1) < 28
                if dark.any():
                    g_arr[dark, :3] = 0
            g_arr[..., 3] = 255
            out_glow = dds_encode(g_arr, has_alpha=False, compressed=compressed, max_dim=min(max_dim, 1024) if max_dim else 1024)
        else:
            c = [int(np.clip((x / max(em_max, 1.0)) * 255, 0, 255)) for x in ks_emissive] if em_max > 0.05 else [255, 255, 255]
            g_arr = np.full((16, 16, 4), c + [255], dtype=np.uint8)
            out_glow = dds_encode(g_arr, has_alpha=False, compressed=compressed)

    # Derived scalar hints for .mtx XML generation (calibrated to Madness Engine + ELMS 2025 conventions!)
    extra_params = {}
    if is_glass:
        fresnel_factor = 0.67
        emap_factor = 0.42 if is_int_glass else 1.0
        max_spec_power = 1024.0
        spec_factor = 0.60 if is_int_glass else 1.0
    elif is_brushed_metal:
        fresnel_factor = 0.22
        emap_factor = 0.58
        max_spec_power = 512.0 if is_chrome else 256.0
        spec_factor = 0.95
        if is_chrome:
            extra_params["specularConstant"] = (0.702, 0.702, 0.702, 0.5)
            extra_params["specularConstantAlpha"] = 1.0
    elif is_chrome:
        fresnel_factor = 0.15
        emap_factor = 0.60
        max_spec_power = 512.0
        spec_factor = 1.0
        extra_params["specularConstant"] = (0.702, 0.702, 0.702, 0.5)
        extra_params["specularConstantAlpha"] = 1.0
    elif is_disc:
        fresnel_factor = 0.20
        emap_factor = 0.55
        max_spec_power = 256.0
        spec_factor = 1.0
    elif is_plastic:
        fresnel_factor = 0.67
        emap_factor = 0.35
        max_spec_power = 256.0
        spec_factor = 0.85
        extra_params["specularConstant"] = (0.219608, 0.219608, 0.219608, 0.7)
        extra_params["specularConstantAlpha"] = 0.5
        extra_params["clearCoatColour"] = (0.45098, 0.45098, 0.45098, 0.35)
    elif is_paint:
        fresnel_factor = 0.67
        emap_factor = 0.35
        max_spec_power = round(float(np.clip(max(ks_exp * 1.5, 48.0), 32.0, 512.0)), 1)
        spec_factor = round(float(np.clip(ks_spec * 0.75, 0.15, 0.95)), 3)
        extra_params["raceCarPaint"] = True
        if (fres_max >= 0.65 and ks_exp >= 120.0) or any(k in mat_name_l for k in ("metallic", "pearl", "flake")):
            extra_params["metallic"] = True
            mc = (0.74902, 0.74902, 0.74902, 1.0)
            if diff_rgba is not None:
                rgb_f = diff_rgba.reshape(-1, 4)[:, :3].astype(np.float32) / 255.0
                chroma = rgb_f.max(axis=1) - rgb_f.min(axis=1)
                vivid = rgb_f[chroma > 0.15]
                if len(vivid) >= 16:
                    med = np.median(vivid, axis=0)
                    mc = (round(float(med[0]), 4), round(float(med[1]), 4), round(float(med[2]), 4), 1.0)
            extra_params["metallicColour"] = mc
            extra_params["metallicPower"] = 10.0
    elif ams_shader == "bodywork_carbon":
        fresnel_factor = 0.67
        emap_factor = 0.25
        max_spec_power = 256.0
        spec_factor = 0.85
        extra_params["specularConstant"] = (0.25098, 0.25098, 0.25098, 0.7)
        extra_params["specularConstantAlpha"] = 0.75
        extra_params["clearCoatColour"] = (0.501961, 0.501961, 0.501961, 0.75)
    elif ams_shader == "bodywork_carbon_cpit":
        fresnel_factor = 0.67
        emap_factor = 0.04
        max_spec_power = 48.0
        spec_factor = 0.85
        extra_params["specularConstant"] = (0.2, 0.2, 0.2, 0.35)
        extra_params["specularConstantAlpha"] = 0.35
        extra_params["clearCoatColour"] = (0.4, 0.4, 0.4, 1.0)
    elif is_alcantara:
        # Calibrated to generic_alcantara_black.mtx & chev_corv_z06_plastic_dash.mtx
        fresnel_factor = 0.65
        emap_factor = 0.20
        max_spec_power = 256.0
        spec_factor = 0.90
        extra_params["alcantara"] = True
        extra_params["alcantaraColour"] = (0.11, 0.11, 0.11, 1.0)
        extra_params["specularConstant"] = (0.11, 0.11, 0.11, 0.024)
        extra_params["specularConstantAlpha"] = 0.024
    elif is_int_plastic:
        # Calibrated to generic_plastic.mtx
        fresnel_factor = 0.55
        emap_factor = 0.55
        max_spec_power = 256.0
        spec_factor = 0.95
        extra_params["specularConstant"] = (0.54, 0.54, 0.54, 0.2)
        extra_params["specularConstantAlpha"] = 0.19
    elif is_interior_fabric:
        # Calibrated to porsche_992_cup/generic_alcantara_black.mtx
        fresnel_factor = 0.55
        emap_factor = 0.22
        max_spec_power = 220.0
        spec_factor = 0.80
    elif fres_c >= 0.75:
        # True mirror / chrome surface
        fresnel_factor = 0.15
        emap_factor = 0.85
        max_spec_power = round(float(np.clip(max(ks_exp * 1.5, 128.0), 64.0, 512.0)), 1)
        spec_factor = round(float(np.clip(max(ks_spec * 0.85, 0.65), 0.35, 1.0)), 3)
    else:
        is_translucent_mesh = (ams_shader == "vehicles_basic_translucent")
        fresnel_factor = 0.20 if (is_translucent_mesh and any(k in mat_name_l for k in ("grill", "grille", "mesh", "net", "vent"))) else round(float(np.clip(0.35 + (1.0 - fres_max) * 0.30, 0.30, 0.70)), 3)
        emap_factor = round(float(np.clip(fres_max * refl_mean * 0.45, 0.05, 0.45)), 3)
        max_spec_power = round(float(np.clip(max(ks_exp * 1.5, 48.0), 32.0, 512.0)), 1)
        spec_factor = round(float(np.clip(ks_spec * 0.75, 0.15, 0.95)), 3)

    return {
        "diff": out_diff,
        "spec": out_spec,
        "norm": out_norm,
        "glow": out_glow,
        "fresnel": out_fresnel,
        "mixed_carbon_vinyls": out_mixed_vinyls,
        "has_normal": has_norm,
        "uv_scale": uv_scale,
        "uv1_scale": uv1_scale,
        "norm_tile_mult": round(float(norm_extra_tile), 2),
        "ao_rgb": ao_rgb,
        "params": {
            "fresnelFactor": fresnel_factor,
            "globalEMapFactor": emap_factor,
            "maxSpecPower": max_spec_power,
            "globalSpecularFactor": spec_factor,
            **extra_params,
        },
    }
