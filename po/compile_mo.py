#!/usr/bin/env python3
"""Pure Python .po to .mo compiler for btrfs-remote-backup."""

from __future__ import annotations

import re
import struct
from pathlib import Path


def compile_po_to_mo(po_path: Path, mo_path: Path) -> None:
    content = po_path.read_text(encoding="utf-8")
    entries: dict[str, str] = {}

    pattern = re.compile(
        r'msgid\s+"((?:[^"\\]|\\.)*)"\s*\nmsgstr\s+"((?:[^"\\]|\\.)*)"',
        re.MULTILINE,
    )
    for match in pattern.finditer(content):
        msgid = match.group(1).encode("utf-8").decode("unicode_escape")
        msgstr = match.group(2).encode("utf-8").decode("unicode_escape")
        if msgid or msgstr:
            entries[msgid] = msgstr

    keys = sorted(entries.keys())
    ids = []
    strs = []

    for k in keys:
        v = entries[k]
        ids.append(k.encode("utf-8") + b"\x00")
        strs.append(v.encode("utf-8") + b"\x00")

    keystr = b"".join(ids)
    valstr = b"".join(strs)

    num_strings = len(keys)
    o_offset = 28
    t_offset = o_offset + 8 * num_strings
    k_offset = t_offset + 8 * num_strings

    o_table = []
    curr = k_offset
    for s in ids:
        o_table.append((len(s) - 1, curr))
        curr += len(s)

    v_offset = curr
    t_table = []
    curr = v_offset
    for s in strs:
        t_table.append((len(s) - 1, curr))
        curr += len(s)

    output = bytearray()
    output.extend(struct.pack("I", 0x950412DE))
    output.extend(struct.pack("I", 0))
    output.extend(struct.pack("I", num_strings))
    output.extend(struct.pack("I", o_offset))
    output.extend(struct.pack("I", t_offset))
    output.extend(struct.pack("I", 0))
    output.extend(struct.pack("I", 0))

    for length, offset in o_table:
        output.extend(struct.pack("II", length, offset))
    for length, offset in t_table:
        output.extend(struct.pack("II", length, offset))

    output.extend(keystr)
    output.extend(valstr)

    mo_path.parent.mkdir(parents=True, exist_ok=True)
    mo_path.write_bytes(output)


def main() -> None:
    po_dir = Path(__file__).parent
    for po_file in po_dir.glob("*.po"):
        lang = po_file.stem
        mo_file = po_dir / lang / "LC_MESSAGES" / "btrfs-remote-backup.mo"
        compile_po_to_mo(po_file, mo_file)
        print(f"Compiled {po_file} -> {mo_file}")


if __name__ == "__main__":
    main()
