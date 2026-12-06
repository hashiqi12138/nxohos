#!/usr/bin/env python3
"""disasm_at — what is at a crash offset, and what the code around it does.

A crash report says `pc=main+0xef1018`. Answering "what is that" needs the game's own code, so this
reads an NSO/NRO and disassembles around a module offset, showing enough before and after to see the
function's shape: what the faulting instruction reads, which registers were set up, and whether the
address sits inside a region a patch rewrote.

    disasm_at.py <module.nso> 0xef1018
    disasm_at.py <module.nso> 0xef1018 --before 24 --after 24
    disasm_at.py <module.nso> 0xef1018 --patches dm/games/01007EF00011E000/patches.py

NSO and NRO both wrap the same text: an NSO header gives the segment layout (the text segment is
where module offsets count from), an NRO is a plain header then the text. The offset a crash report
prints is relative to the module's text start, which is what this maps back to a file offset.

Why the extra context matters: a fault at an offset is only half a story. Whether the instruction is
a load whose base register was clobbered, a store into a pool that moved, or a `br` into a stub a
patch wrote, is decided by the dozen instructions before it - so they are printed.
"""

from __future__ import annotations

import argparse
import re
import struct
import sys
from pathlib import Path

try:
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
except ImportError:
    sys.exit("capstone is required: pip install 'capstone>=5,<6'")


# ── module containers ────────────────────────────────────────────────────────────────────────────

def nso_text(data: bytes) -> tuple[int, int]:
    """(file offset, size) of an NSO's text segment, from its header."""
    if len(data) < 0x100 or data[:4] != b"NSO0":
        raise SystemExit("not an NSO (no NSO0 magic)")
    # NSO0: magic, version, reserved, flags, text{file_off, mem_off, size}, mod0, bss...
    text_off, _mem_off, text_size = struct.unpack_from("<III", data, 0x10)
    return text_off, text_size


def nro_text(data: bytes) -> tuple[int, int]:
    """(file offset, size) of an NRO's text: the header is 0x80 bytes, text starts at 0."""
    if len(data) < 0x80 or data[0x10:0x14] != b"NRO0":
        raise SystemExit("not an NRO (no NRO0 magic at 0x10)")
    return 0x0, len(data)


def load_text(path: Path) -> tuple[bytes, int, str]:
    """(text bytes, file offset of the text, kind).

    A container is unwrapped; a bare binary is used as it is. The bare case is what this port runs:
    `mods/main.patched.bin` is the rewritten module the loader maps, so its offsets are the module
    offsets a crash report prints - there is no header to skip."""
    data = path.read_bytes()
    if data[:4] == b"NSO0":
        off, size = nso_text(data)
        return data[off:off + size], off, "NSO"
    if len(data) > 0x14 and data[0x10:0x14] == b"NRO0":
        off, size = nro_text(data)
        return data[off:off + size], off, "NRO"
    return data, 0, "bare"


# ── disassembly ──────────────────────────────────────────────────────────────────────────────────

def disasm(text: bytes, at: int, before: int, after: int) -> list[tuple[int, str, bytes]]:
    """Instructions from at-before to at+after, each as (offset, text, raw bytes)."""
    start = max(0, at - before)
    end = min(len(text), at + after + 4)
    start &= ~3   # instructions are 4-byte aligned
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    out = []
    for ins in md.disasm(text[start:end], start):
        out.append((ins.address, f"{ins.mnemonic}\t{ins.op_str}", ins.bytes))
    return out


# ── patches that touch this area ─────────────────────────────────────────────────────────────────

def patch_sites(patches_py: Path) -> list[tuple[int, str]]:
    """Every (offset, description) a profile's patches.py names. Read by regex rather than importing:
    the file emits code when imported, and this only wants the offsets it mentions."""
    text = patches_py.read_text(encoding="utf-8", errors="replace")
    sites = []
    # The shape the file uses: (0xOFFSET, 'orig', ..., 'description') and bare 0xOFFSET mentions.
    for m in re.finditer(r"\(0x([0-9a-fA-F]+),\s*'[0-9a-fA-F]*'[^)]*?'([^']{6,})'\)", text):
        sites.append((int(m.group(1), 16), m.group(2)))
    for m in re.finditer(r"(?<![\w'])0x([0-9a-fA-F]{5,8})(?![\w'])", text):
        off = int(m.group(1), 16)
        if not any(s[0] == off for s in sites):
            sites.append((off, "(named in patches.py)"))
    return sorted(set(sites))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="disasm_at", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("module", help="an NSO or NRO file")
    ap.add_argument("offset", help="module offset, e.g. 0xef1018 or ef1018")
    ap.add_argument("--before", type=int, default=16, help="instructions before (default 16)")
    ap.add_argument("--after", type=int, default=16, help="instructions after (default 16)")
    ap.add_argument("--patches", help="a profile's patches.py, to show which patch sites are near")
    args = ap.parse_args(argv)

    text, file_off, kind = load_text(Path(args.module))
    at = int(args.offset, 0) if args.offset.lower().startswith("0x") else int(args.offset, 16)
    if at >= len(text):
        print(f"offset {at:#x} is past the text ({len(text):#x} bytes)")
        return 1

    print(f"{args.module}: {kind}, text {len(text):#x} bytes at file offset {file_off:#x}")
    print(f"offset {at:#x} -> file offset {file_off + at:#x}\n")

    ins = disasm(text, at, args.before * 4, args.after * 4)
    for addr, txt, raw in ins:
        mark = ">>>" if addr == at else "   "
        print(f"{mark} {addr:#08x}  {raw.hex():<8}  {txt}")

    if args.patches and Path(args.patches).is_file():
        sites = patch_sites(Path(args.patches))
        near = [(o, w) for o, w in sites if abs(o - at) <= 0x1000]
        if near:
            print(f"\npatch sites within 0x1000 of {at:#x}:")
            for o, why in sorted(near, key=lambda s: abs(s[0] - at)):
                d = o - at
                print(f"  {o:#x} ({d:+#x})  {why}")
        else:
            print(f"\nno patch site within 0x1000 of {at:#x} ({len(sites)} sites in the file)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
