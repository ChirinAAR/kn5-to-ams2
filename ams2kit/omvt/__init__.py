"""Unified facade over Open-Madness-Vehicle-Tools (OMVT) codecs.

Provides lossless unpack/pack conversions between Madness Engine binary files
(`*_cockpit.bin`, `motecdisplay.bin`, `pitcontroller.bin`, `trackproperties.bin`,
`*.vdfm`, `*.csdbin`, `*dfbin`) and human-readable text representations.
"""
from __future__ import annotations

from pathlib import Path

from . import cockpit_bin, csdbin, dfbin, motecdisplay, pitcontroller, q02, trackproperties, vdfm

SUPPORTED_KINDS = (
    "cockpit",
    "motecdisplay",
    "pitcontroller",
    "trackproperties",
    "vdfm",
    "csdbin",
    "dfbin",
)

_KIND_TO_MOD = {
    "cockpit": cockpit_bin,
    "motecdisplay": motecdisplay,
    "pitcontroller": pitcontroller,
    "trackproperties": trackproperties,
    "vdfm": vdfm,
    "csdbin": csdbin,
    "dfbin": dfbin,
}

_MOTEC_FOOTERS = tuple(motecdisplay._FOOT.values())


def detect_kind(raw: bytes, filename: str | Path = "") -> str | None:
    """Detect OMVT codec kind from binary header/footer or filename."""
    name = Path(filename).name.lower() if filename else ""
    if raw[:4] == dfbin.MAGIC:
        return "dfbin"
    if raw[:4] == vdfm.MAGIC:
        return "vdfm"
    if raw[:3] == b"Q\x02\x01" and len(raw) >= 16 and raw[3] in (3, 5):
        try:
            _ver, _ident, secs = q02.parse(raw)
        except Exception:
            secs = {}
        foot = secs.get(80, b"")
        if foot == q02.FOOTER:
            return "cockpit"
        if foot in _MOTEC_FOOTERS:
            return "motecdisplay"
        if foot == pitcontroller.FOOTER:
            return "pitcontroller"
        if foot == trackproperties.FOOTER:
            return "trackproperties"
        if foot == csdbin._FP:
            return "csdbin"
    if "cockpit" in name and name.endswith(".bin"):
        return "cockpit"
    if name == "motecdisplay.bin":
        return "motecdisplay"
    if name == "pitcontroller.bin":
        return "pitcontroller"
    if name == "trackproperties.bin":
        return "trackproperties"
    if name.endswith(".csdbin"):
        return "csdbin"
    if name.endswith(".vdfm"):
        return "vdfm"
    if name.endswith("dfbin"):
        return "dfbin"
    return None


def detect_text_kind(text: str, filename: str | Path = "") -> str:
    """Detect OMVT codec kind from unpacked text content or filename."""
    name = Path(filename).name.lower() if filename else ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in ";#":
            continue
        if s == "[cockpit]":
            return "cockpit"
        if s == "[motecdisplay]":
            return "motecdisplay"
        if s == "[pitcontroller]":
            return "pitcontroller"
        if s == "[trackproperties]":
            return "trackproperties"
        if s == "[lookups]" or s.startswith("schema ="):
            return "vdfm"
        if s == "[links]" or s.startswith("sound_class =") or s.startswith("mix_set ="):
            return "csdbin"
    if name.endswith(".vdf") or name.endswith(".vdf.txt"):
        return "vdfm"
    if name.endswith(".csd") or name.endswith(".csd.txt"):
        return "csdbin"
    if "motecdisplay" in name:
        return "motecdisplay"
    if "pitcontroller" in name:
        return "pitcontroller"
    if "trackproperties" in name:
        return "trackproperties"
    if "cockpit" in name:
        return "cockpit"
    return "dfbin"


def unpack_bytes(raw: bytes, filename: str | Path = "") -> tuple[str, str]:
    """Unpack binary bytes to `(kind, text)`."""
    kind = detect_kind(raw, filename)
    if not kind:
        raise ValueError(f"Unsupported binary format for OMVT: {filename or '<bytes>'}")
    mod = _KIND_TO_MOD[kind]
    return kind, mod.unpack_bytes(raw)


def pack_bytes(text: str, kind: str | None = None, filename: str | Path = "") -> tuple[str, bytes]:
    """Pack readable text back to `(kind, raw_bytes)`."""
    resolved = (kind or "").strip().lower() or detect_text_kind(text, filename)
    mod = _KIND_TO_MOD.get(resolved)
    if mod is None:
        raise ValueError(f"Unsupported OMVT kind: {resolved!r}")
    return resolved, mod.pack_bytes(text)


def default_text_path(src: Path, out_dir: Path | None = None) -> Path:
    """Compute default readable output path for a packed binary file."""
    src = Path(src)
    base_dir = Path(out_dir) if out_dir else src.parent
    suf = src.suffix.lower()
    if suf in (".vdfm",):
        target = src.with_suffix(".vdf")
    elif suf in (".csdbin",):
        target = src.with_suffix(".csd")
    elif suf.endswith("dfbin") and len(suf) > 4:
        target = src.with_suffix(src.suffix[:-3])
    elif suf == ".bin":
        target = src.with_suffix(".ini")
    else:
        target = src.with_suffix(src.suffix + ".txt")
    return base_dir / target.name


def default_bin_path(src: Path, kind: str, out_dir: Path | None = None) -> Path:
    """Compute default packed binary path for a readable text file."""
    src = Path(src)
    base_dir = Path(out_dir) if out_dir else src.parent
    suf = src.suffix.lower()
    if kind == "vdfm":
        target = src.with_suffix(".vdfm")
    elif kind == "csdbin":
        target = src.with_suffix(".csdbin")
    elif kind == "dfbin":
        if suf == ".txt":
            target = src.with_suffix("")
        elif suf and not suf.endswith("bin"):
            target = src.with_suffix(src.suffix + "bin")
        else:
            target = src.with_suffix(src.suffix + ".bin")
    else:
        if suf == ".ini":
            target = src.with_suffix(".bin")
        elif suf == ".txt":
            target = src.with_suffix("")
        else:
            target = src.with_suffix(".bin")
    return base_dir / target.name


def unpack_file(src: str | Path, dst: str | Path | None = None) -> Path:
    """Unpack one binary vehicle file to human-readable text."""
    src_p = Path(src)
    raw = src_p.read_bytes()
    kind, text = unpack_bytes(raw, src_p.name)
    dst_p = Path(dst) if dst else default_text_path(src_p)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    dst_p.write_text(text, encoding="utf-8")
    return dst_p


def pack_file(src: str | Path, dst: str | Path | None = None, kind: str | None = None) -> Path:
    """Pack one human-readable text file back into its binary Madness format."""
    src_p = Path(src)
    text = src_p.read_text(encoding="utf-8")
    detected_kind, blob = pack_bytes(text, kind=kind, filename=src_p.name)
    dst_p = Path(dst) if dst else default_bin_path(src_p, detected_kind)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    dst_p.write_bytes(blob)
    return dst_p


def unpack_vehicle_dir(
    vehicle_dir: str | Path,
    out_dir: str | Path | None = None,
) -> dict[str, str]:
    """Unpack all supported OMVT binary files inside `vehicle_dir`."""
    vdir = Path(vehicle_dir)
    if not vdir.is_dir():
        raise FileNotFoundError(f"Carpeta de vehiculo no encontrada: {vdir}")
    dest = Path(out_dir) if out_dir else (vdir / "_omvt_unpacked")
    dest.mkdir(parents=True, exist_ok=True)
    results: dict[str, str] = {}
    for p in sorted(vdir.iterdir()):
        if not p.is_file():
            continue
        raw = p.read_bytes()
        kind = detect_kind(raw, p.name)
        if not kind:
            continue
        _, text = unpack_bytes(raw, p.name)
        out_p = default_text_path(p, dest)
        out_p.write_text(text, encoding="utf-8")
        results[p.name] = str(out_p)
    return results


def pack_vehicle_dir(
    text_dir: str | Path,
    out_dir: str | Path | None = None,
) -> dict[str, str]:
    """Pack all OMVT text files inside `text_dir` back to binary files."""
    tdir = Path(text_dir)
    if not tdir.is_dir():
        raise FileNotFoundError(f"Carpeta de textos OMVT no encontrada: {tdir}")
    dest = Path(out_dir) if out_dir else tdir
    dest.mkdir(parents=True, exist_ok=True)
    results: dict[str, str] = {}
    skip_suffixes = {".bin", ".vdfm", ".csdbin", ".bab", ".meb", ".dds", ".mtx", ".bff", ".vhf", ".json", ".py", ".xml", ".bgui"}
    for p in sorted(tdir.iterdir()):
        if not p.is_file():
            continue
        if p.suffix.lower() in skip_suffixes or p.suffix.lower().endswith("dfbin"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        kind = detect_text_kind(text, p.name)
        # Avoid falsely treating arbitrary non-dfbin files if suffix is unrelated when dfbin fallback triggers
        if kind == "dfbin" and p.suffix.lower() not in (".cdf", ".edf", ".gdf", ".sdf", ".tdf", ".txt", ".df"):
            continue
        _, blob = pack_bytes(text, kind=kind, filename=p.name)
        out_p = default_bin_path(p, kind, dest)
        out_p.write_bytes(blob)
        results[p.name] = str(out_p)
    return results
