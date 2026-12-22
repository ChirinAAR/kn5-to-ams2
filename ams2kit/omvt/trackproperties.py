"""trackproperties.bin codec (bundled from Open-Madness-Vehicle-Tools)."""
from __future__ import annotations

import struct

from .dfbin import _mix
from .q02 import build, cstr, f32, fmt_f32, parse, q, u32

FOOTER = bytes.fromhex("0100000066b65c8204005054")
_HDR = 0x28
_GROUP = 0x20
_CHILD = 0x18


def _hash(name: str) -> int:
    data = name.encode("latin-1")
    a = b = 0x9E3779B9
    c = 0
    i, n = 0, len(data)
    while n - i >= 12:
        a = (a + int.from_bytes(data[i : i + 4], "big")) & 0xFFFFFFFF
        b = (b + int.from_bytes(data[i + 4 : i + 8], "big")) & 0xFFFFFFFF
        c = (c + int.from_bytes(data[i + 8 : i + 12], "big")) & 0xFFFFFFFF
        a, b, c = _mix(a, b, c)
        i += 12
    c = (c + n) & 0xFFFFFFFF
    tail = data[i:]
    if len(tail) >= 11:
        c = (c + (tail[10] << 24)) & 0xFFFFFFFF
    if len(tail) >= 10:
        c = (c + (tail[9] << 16)) & 0xFFFFFFFF
    if len(tail) >= 9:
        c = (c + (tail[8] << 8)) & 0xFFFFFFFF
    if len(tail) >= 8:
        b = (b + (tail[7] << 24)) & 0xFFFFFFFF
    if len(tail) >= 7:
        b = (b + (tail[6] << 16)) & 0xFFFFFFFF
    if len(tail) >= 6:
        b = (b + (tail[5] << 8)) & 0xFFFFFFFF
    if len(tail) >= 5:
        b = (b + tail[4]) & 0xFFFFFFFF
    if len(tail) >= 4:
        a = (a + (tail[3] << 24)) & 0xFFFFFFFF
    if len(tail) >= 3:
        a = (a + (tail[2] << 16)) & 0xFFFFFFFF
    if len(tail) >= 2:
        a = (a + (tail[1] << 8)) & 0xFFFFFFFF
    if len(tail) >= 1:
        a = (a + tail[0]) & 0xFFFFFFFF
    return _mix(a, b, c)[2]


def _child(data: bytes, pool: bytes, off: int) -> tuple[str, str]:
    path = cstr(data, q(data, off + 16)) if q(data, off + 16) else ""
    if u32(data, off) == 0:
        return "file", path
    return cstr(pool, q(data, off + 8)), path


def unpack_bytes(raw: bytes) -> str:
    version, ident, secs = parse(raw)
    if version not in (3, 5):
        raise ValueError(f"unsupported trackproperties version {version}")
    data, pool = secs[1], secs.get(50, b"")
    lines = ["[trackproperties]", f"id = {ident.hex()}", f"bindings = {cstr(data, q(data, 0x18)) if q(data, 0x18) else ''}"]
    if q(data, 0x20):
        lines.append(f"unknown_32 = {q(data, 0x20)}")
    aux = q(data, 0)
    if aux:
        rows = []
        base = q(data, aux + 8)
        for i in range(q(data, aux)):
            at = base + i * _CHILD
            rows.append(f"{cstr(pool, q(data, at + 8))} = {fmt_f32(f32(data, at + 16))}")
        lines += ["", "[lines]", *rows]
    count, start = q(data, 8), q(data, 0x10)
    for i in range(count):
        at = start + i * _GROUP
        kids = q(data, at + 24)
        body = [_child(data, pool, kids + j * _CHILD) for j in range(q(data, at + 16))]
        lines += ["", f"[{cstr(pool, q(data, at + 8))}]"]
        lines += [f"{name} = {path}" for name, path in body]
    return "\n".join(lines) + "\n"


def _parse(text: str) -> tuple[dict[str, str], list[tuple[str, float]], list[tuple[str, list[tuple[str, str]]]]]:
    meta: dict[str, str] = {}
    weights: list[tuple[str, float]] = []
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in ";#":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section not in ("trackproperties", "lines"):
                groups.append((section, []))
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if section in (None, "trackproperties"):
            meta[key] = value
        elif section == "lines":
            weights.append((key, float(value)))
        else:
            groups[-1][1].append(("" if key == "file" else key, value))
    return meta, weights, groups


def pack_bytes(text: str) -> bytes:
    meta, weights, groups = _parse(text)
    cursor = _HDR + len(groups) * _GROUP
    child_at = []
    for _, kids in groups:
        child_at.append(cursor if kids else 0)
        cursor += len(kids) * _CHILD
    lines_at = cursor if weights else 0
    if weights:
        cursor += 16 + len(weights) * _CHILD
    found: dict[str, int] = {}
    pool = bytearray()

    def add(label: str) -> int:
        if not label:
            return 0
        if label not in found:
            found[label] = cursor + len(pool)
            pool.extend(label.encode("latin-1") + b"\x00")
        return found[label]

    bind = add(meta.get("bindings", ""))
    paths = [add(path) for _, kids in groups for _, path in kids]
    names = bytearray()
    name_at: dict[str, int] = {}

    def intern(label: str) -> int:
        if label not in name_at:
            name_at[label] = len(names)
            names.extend(label.encode("latin-1") + b"\x00")
        return name_at[label]

    for gname, kids in groups:
        intern(gname)
        for cname, _ in kids:
            if cname:
                intern(cname)
    for lname, _ in weights:
        intern(lname)

    data = bytearray(cursor + len(pool))
    slots: list[int] = []

    def put_ptr(off: int, val: int) -> None:
        struct.pack_into("<q", data, off, val)
        if val:
            slots.append(off)

    put_ptr(0, lines_at)
    struct.pack_into("<q", data, 8, len(groups))
    put_ptr(0x10, _HDR if groups else 0)
    put_ptr(0x18, bind)
    struct.pack_into("<q", data, 0x20, int(meta.get("unknown_32", "0")))
    named: list[tuple[int, int]] = []
    path_i = 0
    for i, (gname, kids) in enumerate(groups):
        at = _HDR + i * _GROUP
        struct.pack_into("<II", data, at, _hash(gname), 0)
        struct.pack_into("<qq", data, at + 8, intern(gname), len(kids))
        put_ptr(at + 24, child_at[i])
        named.append((at, intern(gname)))
        for j, (cname, _) in enumerate(kids):
            rec = child_at[i] + j * _CHILD
            if cname:
                struct.pack_into("<II", data, rec, _hash(cname), 0)
                struct.pack_into("<q", data, rec + 8, intern(cname))
                named.append((rec, intern(cname)))
            put_ptr(rec + 16, paths[path_i])
            path_i += 1
    if weights:
        struct.pack_into("<q", data, lines_at, len(weights))
        put_ptr(lines_at + 8, lines_at + 16)
        for i, (lname, val) in enumerate(weights):
            rec = lines_at + 16 + i * _CHILD
            struct.pack_into("<II", data, rec, _hash(lname), 0)
            struct.pack_into("<q", data, rec + 8, intern(lname))
            struct.pack_into("<f", data, rec + 16, val)
            named.append((rec, intern(lname)))
    data[cursor:] = pool
    named.sort()
    slots.sort()
    dmap = b"".join(struct.pack("<q", off) for off in slots)
    sections: list[tuple[int, bytes]] = [(1, bytes(data)), (16, dmap)]
    if named:
        sections += [(50, bytes(names)), (51, b"".join(struct.pack("<qq", at, no) for at, no in named))]
    sections.append((80, FOOTER))
    return build(5 if named else 3, bytes.fromhex(meta.get("id", "00" * 8)), sections)
