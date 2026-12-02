"""Decode Texmod .tpf files. Format fully reverse-engineered + verified this session (see memory
project_mini_ninjas_texmod_tpf.md): the whole file is XOR'd with a repeating 4-byte key, and
underneath is a standard PKZIP archive whose entries are ZipCrypto-encrypted with a fixed password
(both constants below, sourced from the open TexModTools project's own TPF writer). Contains a
texmod.def (`{hash}|{filename}` lines) plus the actual replacement texture(s) (PNG or DDS).

Usage: python Tools/tpf_reader.py <path.tpf>   -- lists entries and their hashes
"""
import sys, os, zipfile, io

XOR_KEY = bytes([0xA4, 0x3F, 0xA4, 0x3F])

ZIPCRYPTO_PASSWORD = bytes([
    0x73, 0x2A, 0x63, 0x7D, 0x5F, 0x0A, 0xA6, 0xBD, 0x7D, 0x65,
    0x7E, 0x67, 0x61, 0x2A, 0x7F, 0x7F, 0x74, 0x61, 0x67, 0x5B,
    0x60, 0x70, 0x45, 0x74, 0x5C, 0x22, 0x74, 0x5D, 0x6E, 0x6A,
    0x73, 0x41, 0x77, 0x6E, 0x46, 0x47, 0x77, 0x49, 0x0C, 0x4B,
    0x46, 0x6F,
])


def read_tpf(path):
    """{hash_int: {"filename":str, "data":bytes}} for every non-.def entry in a .tpf.

    Also transparently unwraps a .tpf that's been packaged inside an ordinary .zip (GameBanana/
    the author's own downloads commonly zip a single .tpf up) -- a real PKZIP starts with "PK", whereas an
    XOR'd .tpf never does (its first bytes decode to "PK" only *after* XOR'ing), so this check can't
    false-positive on a genuine .tpf."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] == b"PK":
        wrapper = zipfile.ZipFile(io.BytesIO(raw))
        inner_name = next((n for n in wrapper.namelist() if n.lower().endswith(".tpf")), None)
        if inner_name is None:
            raise ValueError(f"{path}: zip contains no .tpf file")
        raw = wrapper.read(inner_name)
    decoded = bytes(b ^ XOR_KEY[i % 4] for i, b in enumerate(raw))
    z = zipfile.ZipFile(io.BytesIO(decoded))

    def_text = None
    entries = {}
    for info in z.infolist():
        data = z.read(info.filename, pwd=ZIPCRYPTO_PASSWORD)
        if info.filename.lower() == "texmod.def":
            def_text = data.decode("latin1", "ignore")
        else:
            entries[info.filename] = data

    result = {}
    if def_text:
        for line in def_text.splitlines():
            line = line.strip("\x00").strip()
            if "|" not in line:
                continue
            hash_str, filename = line.split("|", 1)
            try:
                h = int(hash_str, 16)
            except ValueError:
                continue
            if filename in entries:
                result[h] = {"filename": filename, "data": entries[filename]}
    return result


def texmod_hash(data: bytes) -> int:
    """The same hash Texmod/OpenTexMod computes: CRC32 (poly 0xEDB88320, init 0xFFFFFFFF) with NO
    final complement -- one bit different from zlib.crc32()'s public convention. Verified this
    session against a real texture+hash pair (Hiro's MiniNinja01 body -> 0xAE8A6F66, exact match)."""
    import zlib
    return (zlib.crc32(data) & 0xFFFFFFFF) ^ 0xFFFFFFFF


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    entries = read_tpf(sys.argv[1])
    for h, e in entries.items():
        print(f"{h:#010x}  {e['filename']}  ({len(e['data'])} bytes)")


if __name__ == "__main__":
    main()
