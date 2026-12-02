"""Binary-patch ninja.exe so the swap-menu populate fills all 5 slots
unconditionally (Hiro+Futo+Kunoichi+Shou+Suzume+Tora) on every level.

The patch replaces the entity-list iteration inside Display#6 (0x65c8f0) with
5 unrolled AddItem calls using the per-slot static label tables we identified
via Frida traces. The entity list is no longer consulted; the menu builds the
same way it does in late-game levels.

Args (from per-slot trace):
  slot 0: data=ebp+0x024  static=0x7a17dc   (Futo / appears as Hiro->Futo swap)
  slot 1: data=ebp+0x138  static=0x7a17d4
  slot 2: data=ebp+0x24c  static=0x7a17cc
  slot 3: data=ebp+0x360  static=0x7a17b8
  slot 4: data=ebp+0x474  static=0x7a17c0

Usage:
  python Tools/patch_c01_followers.py <path-to-ninja.exe>
  python Tools/patch_c01_followers.py --revert <path-to-ninja.exe>
"""
from __future__ import annotations
import sys, shutil, struct
from pathlib import Path

IMAGE_BASE = 0x400000

# Region to overwrite (covers original call to 0x401120, stack init, copy loop, iteration loop)
PATCH_VA   = 0x65c95d
PATCH_END  = 0x65ca61   # don't touch anything past here (post-iter finalize)
PATCH_SIZE = PATCH_END - PATCH_VA   # 260 bytes available

ADDITEM_VA = 0x660d50
STATIC_COMMON = 0x7a1780

# (slot_idx, data_displacement_from_ebp, per-type static)
SLOTS = [
    (0, 0x024,  0x7a17dc),
    (1, 0x138,  0x7a17d4),
    (2, 0x24c,  0x7a17cc),
    (3, 0x360,  0x7a17b8),
    (4, 0x474,  0x7a17c0),
]


def le32(v): return struct.pack("<I", v & 0xffffffff)
def le8(v):  return struct.pack("<b", v)  # signed for rel/disp8


def build_patch() -> bytes:
    """Build the byte sequence that goes at PATCH_VA."""
    out = bytearray()
    cur_va = PATCH_VA

    # The original entity-list iteration code does `push edi` at 0x65c999 to
    # balance the `pop edi` at 0x65ca6b inside the finalize block we jump to.
    # We're skipping the iteration, so push edi here to keep ESP balanced.
    out += bytes([0x57]); cur_va += 1  # push edi

    for slot, disp, static in SLOTS:
        # push imm32 (per-type static)
        out += bytes([0x68]) + le32(static); cur_va += 5
        # push imm32 (common static)
        out += bytes([0x68]) + le32(STATIC_COMMON); cur_va += 5
        # push imm8 (1) — sign-extended
        out += bytes([0x6a, 0x01]); cur_va += 2
        # push imm8 (0)
        out += bytes([0x6a, 0x00]); cur_va += 2
        # lea eax, [ebp + disp]
        if -128 <= disp <= 127:
            out += bytes([0x8d, 0x45, disp & 0xff]); cur_va += 3
        else:
            out += bytes([0x8d, 0x85]) + le32(disp); cur_va += 6
        # push eax
        out += bytes([0x50]); cur_va += 1
        # push imm8 (slot index)
        out += bytes([0x6a, slot & 0xff]); cur_va += 2
        # mov ecx, ebx
        out += bytes([0x8b, 0xcb]); cur_va += 2
        # call AddItem (rel32)
        call_next = cur_va + 5
        rel = ADDITEM_VA - call_next
        out += bytes([0xe8]) + struct.pack("<i", rel); cur_va += 5

    # jmp to post-iter finalize (PATCH_END)
    jmp_next = cur_va + 2
    rel8 = PATCH_END - jmp_next
    if -128 <= rel8 <= 127:
        out += bytes([0xeb]) + struct.pack("<b", rel8); cur_va += 2
    else:
        # rel32
        jmp_next = (cur_va - 2) + 5
        rel32 = PATCH_END - jmp_next
        out += bytes([0xe9]) + struct.pack("<i", rel32); cur_va += 5

    # Pad remaining region with int3 (0xCC) — harmless since we jmp over
    pad = PATCH_SIZE - len(out)
    if pad < 0:
        raise RuntimeError(f"patch too big: {len(out)} > {PATCH_SIZE}")
    out += bytes([0xcc]) * pad

    return bytes(out)


def va_to_file_offset(exe_path: Path, va: int) -> int:
    """Convert VA to file offset using PE section table."""
    with open(exe_path, "rb") as f:
        data = f.read()
    if data[:2] != b"MZ": raise RuntimeError("not a PE")
    pe_off = struct.unpack_from("<I", data, 0x3c)[0]
    if data[pe_off:pe_off+4] != b"PE\x00\x00": raise RuntimeError("bad PE")
    coff = pe_off + 4
    num_sections = struct.unpack_from("<H", data, coff + 2)[0]
    opt_size = struct.unpack_from("<H", data, coff + 16)[0]
    sect_table = coff + 24 + opt_size
    image_base = struct.unpack_from("<I", data, coff + 24 + 28)[0]
    rva = va - image_base
    for i in range(num_sections):
        s = sect_table + i * 40
        vsize  = struct.unpack_from("<I", data, s + 8)[0]
        vaddr  = struct.unpack_from("<I", data, s + 12)[0]
        rsize  = struct.unpack_from("<I", data, s + 16)[0]
        raddr  = struct.unpack_from("<I", data, s + 20)[0]
        if vaddr <= rva < vaddr + max(vsize, rsize):
            return raddr + (rva - vaddr)
    raise RuntimeError(f"VA 0x{va:x} not in any section")


def apply_patch(exe_path: Path, revert: bool):
    bak = exe_path.with_suffix(exe_path.suffix + ".preninjafix")
    if revert:
        if not bak.is_file():
            print(f"no backup at {bak} — nothing to revert"); return
        shutil.copy2(bak, exe_path)
        print(f"reverted {exe_path} from {bak.name}")
        return
    if not bak.is_file():
        shutil.copy2(exe_path, bak)
        print(f"backup saved to {bak.name}")
    off = va_to_file_offset(exe_path, PATCH_VA)
    patch = build_patch()
    print(f"patching VA 0x{PATCH_VA:x} (file offset 0x{off:x}), {len(patch)} bytes")
    # Read full file, modify, write to TEMP, then atomic-rename over the original.
    # This forces Windows to invalidate the cached image section so subsequent
    # process loads see the new bytes (in-place byte writes don't invalidate).
    with open(exe_path, "rb") as f:
        data = bytearray(f.read())
    existing = bytes(data[off:off+len(patch)])
    data[off:off+len(patch)] = patch
    tmp = exe_path.with_suffix(exe_path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    import os
    os.replace(tmp, exe_path)
    diff = sum(1 for a, b in zip(existing, patch) if a != b)
    print(f"  modified {diff}/{len(patch)} bytes (write+rename)")
    print(f"  first 32 bytes new: {patch[:32].hex(' ')}")


def main():
    args = sys.argv[1:]
    revert = False
    if "--revert" in args:
        revert = True
        args.remove("--revert")
    if not args:
        print("usage: patch_c01_followers.py [--revert] <path-to-ninja.exe>")
        sys.exit(1)
    exe = Path(args[0])
    if not exe.is_file():
        print(f"not found: {exe}"); sys.exit(1)
    apply_patch(exe, revert)


if __name__ == "__main__":
    main()
