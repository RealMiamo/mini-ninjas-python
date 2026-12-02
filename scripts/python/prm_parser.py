#!/usr/bin/env python3
"""
PRMReader — Mini Ninjas Glacier 1 .prm parser (v2, MN-aware).

Handles:
- 16B header (toc_offset, count, dup, 0)
- TOC at end
- VERTEX (0x10/0x24/0x28/0x34 strides), INDEX (u16 count + list)
- DESCRIPTION (pack=0/1, 0x44 header with ptrs/kind/tex)
- OLD 64B metadata records (00 01 07 00 magic, sub-chunk refs) — used for swords/props
- PrimId (from PRP) == chunk index resolution

Entity swap path: read PrimId from PRP BOUNDING block → this chunk index
  (see docs/formats/prm_format.md and prp_entity_blocks.py)
"""
import os
import struct
import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple, Any

MAGIC_OLD_META = 0x00070100


@dataclass
class Chunk:
    index: int
    offset: int
    size: int
    flags: int
    kind: int  # from TOC (usually 1)
    data: bytes = b""
    recognized: str = "UNKNOWN"
    header: Dict[str, Any] = field(default_factory=dict)


class PRMReader:
    def __init__(self, path: str):
        self.path = path
        self.data: bytes = b""
        self.toc_offset: int = 0
        self.num_chunks: int = 0
        self.chunks: List[Chunk] = []
        self.by_type: Dict[str, List[Chunk]] = defaultdict(list)

    def parse(self) -> "PRMReader":
        with open(self.path, "rb") as f:
            self.data = f.read()

        if len(self.data) < 16:
            raise ValueError("Too small for PRM")

        self.toc_offset, self.num_chunks, toc2, _ = struct.unpack_from("<IIII", self.data, 0)
        if self.toc_offset + self.num_chunks * 16 > len(self.data):
            raise ValueError("TOC out of range")

        self.chunks = []
        for i in range(self.num_chunks):
            ebase = self.toc_offset + i * 16
            off, sz, fl, _ = struct.unpack_from("<IIII", self.data, ebase)
            cdata = self.data[off : off + sz] if sz else b""
            ch = Chunk(index=i, offset=off, size=sz, flags=fl, kind=0, data=cdata)
            ch.recognized, ch.header = self._classify(cdata, i)
            if "kind" in ch.header:
                ch.kind = ch.header["kind"]
            self.chunks.append(ch)
            self.by_type[ch.recognized].append(ch)
        return self

    def _classify(self, data: bytes, idx: int) -> Tuple[str, Dict]:
        n = len(data)
        if idx == 0:
            return "ZERO", {}

        # OLD 64B metadata (00 01 07 00) — sword/table style
        if n == 64 and n >= 4:
            magic = struct.unpack_from("<I", data, 0)[0]
            if magic == MAGIC_OLD_META:
                # Parse simple ref list (first u32 after magic often count)
                cnt = struct.unpack_from("<I", data, 0x0C)[0] if n > 0x0C else 0
                refs = []
                for j in range(min(cnt, 6)):
                    off = 0x10 + j * 8
                    if off + 4 <= n:
                        r = struct.unpack_from("<I", data, off)[0]
                        refs.append(r)
                return "META_64", {"magic": hex(magic), "sub_count": cnt, "refs": refs}

        # DESCRIPTION (MN-aware: pack_type 0 or 1)
        if n >= 0x44:
            try:
                bone, pack, kind, tex, unk6, nextv, \
                uC, uD, uE, curv, ptrP, matI, totV, pLo, pHi, unk3 = struct.unpack_from(
                    "<BBHHHIBBBBHHIHHI", data, 0
                )
                bbox = struct.unpack_from("<6f", data, 0x20)
                if 0 <= ptrP < self.num_chunks and kind in (0,1,4,6,7,8,10,11,12,0x100b,0x808,0x1811):
                    return "DESCRIPTION", {
                        "boneDeclOffset": bone,
                        "primPackType": pack,  # 1 common in MN
                        "kind": kind,
                        "textureId": tex,
                        "materialIdx": matI,
                        "ptrParts": ptrP,
                        "ptrObjects_LO": pLo,
                        "ptrObjects_HI": pHi,
                        "totalVariations": totV,
                        "bbox_min": bbox[:3],
                        "bbox_max": bbox[3:],
                    }
            except struct.error:
                pass

        # INDEX
        if n > 4 and (n % 0x10 == 0):
            unk0, icnt = struct.unpack_from("<HH", data, 0)
            if 0 < icnt <= (n - 4) // 2:
                return "INDEX", {"unk0": unk0, "indexCount": icnt, "indices": list(struct.unpack_from(f"<{icnt}H", data, 4))}

        # VERTEX (stride by size)
        for stride, name in [(0x34, "VERTEX_52"), (0x28, "VERTEX_40"), (0x24, "VERTEX_36"), (0x10, "VERTEX_16")]:
            if n > 0 and n % stride == 0:
                vcount = n // stride
                extra = {}
                if stride == 0x28 and n >= 0x28:
                    magic = struct.unpack_from("<I", data, 0x24)[0]
                    extra["magic_0x24"] = hex(magic)
                return name, {"stride": stride, "count": vcount, **extra}

        return "UNKNOWN", {}

    # --- Public accessors for modding ---

    def get_chunk(self, idx: int) -> Optional[Chunk]:
        return self.chunks[idx] if 0 <= idx < len(self.chunks) else None

    def resolve_mesh(self, prim_id: int) -> Dict[str, Any]:
        """Given PRP PrimId (chunk index), return mesh data + refs.
        Follows DESCRIPTION or META_64 to V/I buffers.
        """
        ch = self.get_chunk(prim_id)
        if not ch:
            return {"error": "bad prim_id"}
        out = {"primId": prim_id, "chunk": {"rec": ch.recognized, "size": ch.size}, "refs": []}

        if ch.recognized == "DESCRIPTION":
            h = ch.header
            out["desc"] = h
            # Follow ptrParts (often INDEX in MN)
            for p in (h.get("ptrParts"), h.get("ptrObjects_LO"), h.get("ptrObjects_HI")):
                if isinstance(p, int) and 0 < p < len(self.chunks):
                    sub = self.chunks[p]
                    if sub.recognized in ("INDEX", "VERTEX_16", "VERTEX_40", "VERTEX_52"):
                        out["refs"].append({"idx": p, "type": sub.recognized, "count": sub.header.get("count") or sub.header.get("indexCount")})
        elif ch.recognized == "META_64":
            out["meta"] = ch.header
            for r in ch.header.get("refs", []):
                if 0 < r < len(self.chunks):
                    sub = self.chunks[r]
                    out["refs"].append({"idx": r, "type": sub.recognized})
        return out

    def extract_vertices(self, chunk_idx: int) -> List[Tuple[float, float, float]]:
        """Naive position extraction for simple 0x10/0x28/0x34 verts (first 3 floats)."""
        ch = self.get_chunk(chunk_idx)
        if not ch or not ch.recognized.startswith("VERTEX"):
            return []
        stride = ch.header.get("stride", 16)
        verts = []
        for i in range(ch.header.get("count", 0)):
            base = i * stride
            if base + 12 <= len(ch.data):
                x, y, z = struct.unpack_from("<fff", ch.data, base)
                verts.append((x, y, z))
        return verts

    def extract_indices(self, chunk_idx: int) -> List[int]:
        ch = self.get_chunk(chunk_idx)
        if ch and ch.recognized == "INDEX":
            return ch.header.get("indices", [])
        return []

    def summary(self) -> str:
        c = defaultdict(int)
        for ch in self.chunks:
            c[ch.recognized] += 1
        lines = [
            f"PRM: {os.path.basename(self.path)}  size={len(self.data):,}  chunks={self.num_chunks}",
            "Types: " + ", ".join(f"{k}:{v}" for k,v in sorted(c.items())),
        ]
        descs = self.by_type.get("DESCRIPTION", [])[:3]
        for d in descs:
            h = d.header
            lines.append(f"  DESC[{d.index}] kind={h.get('kind')} tex={h.get('textureId')} ptrP={h.get('ptrParts')}")
        metas = self.by_type.get("META_64", [])[:2]
        for m in metas:
            lines.append(f"  META64[{m.index}] refs={m.header.get('refs')}")
        return "\n".join(lines)


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    r = PRMReader(sys.argv[1]).parse()
    print(r.summary())
    if len(sys.argv) > 2:
        # Demo: resolve a known sword PrimId
        prim = int(sys.argv[2])
        print("\nResolve PrimId", prim, "->", r.resolve_mesh(prim))
    if len(sys.argv) > 3:
        out = sys.argv[3]
        with open(out, "w") as f:
            json.dump({"header": {"count": r.num_chunks, "toc": r.toc_offset},
                       "types": {k: len(v) for k,v in r.by_type.items()}}, f, indent=2)
        print("Wrote", out)
