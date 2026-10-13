#!/usr/bin/env python3
"""Pure Python .po to .mo compiler for btrfs-remote-backup."""

from __future__ import annotations

import re
import struct
from pathlib import Path

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
_ESCAPE = re.compile(r"\\(.)")
_QUOTED = re.compile(r'^"((?:[^"\\]|\\.)*)"$')


def _unescape(text: str) -> str:
    # unicode_escape would garble non-ASCII UTF-8, so only C escapes are decoded.
    return _ESCAPE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(0)), text)


def parse_po(content: str) -> dict[str, str]:
    """Return ``{msgid: msgstr}``, joining multi-line strings.

    The header (empty msgid) is kept: it declares the charset, without which
    gettext decodes the catalogue as ASCII and fails on the first non-ASCII
    translation.  Untranslated entries are dropped.
    """
    entries: dict[str, str] = {}
    msgid: list[str] | None = None
    msgstr: list[str] | None = None
    current: list[str] | None = None

    def flush() -> None:
        if msgid is not None and msgstr is not None:
            key, value = "".join(msgid), "".join(msgstr)
            if value:
                entries[key] = value

    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("msgid "):
            flush()
            msgid, msgstr = [], None
            current, line = msgid, line[len("msgid ") :].strip()
        elif line.startswith("msgstr "):
            msgstr = []
            current, line = msgstr, line[len("msgstr ") :].strip()
        match = _QUOTED.match(line)
        if match is None or current is None:
            raise ValueError(f"unsupported PO line: {raw!r}")
        current.append(_unescape(match.group(1)))
    flush()
    return entries


def compile_po_to_mo(po_path: Path, mo_path: Path) -> None:
    entries = parse_po(po_path.read_text(encoding="utf-8"))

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
    for po_file in sorted(po_dir.glob("*.po")):
        lang = po_file.stem
        mo_file = po_dir / lang / "LC_MESSAGES" / "btrfs-remote-backup.mo"
        compile_po_to_mo(po_file, mo_file)
        print(f"Compiled {po_file} -> {mo_file}")


if __name__ == "__main__":
    main()
