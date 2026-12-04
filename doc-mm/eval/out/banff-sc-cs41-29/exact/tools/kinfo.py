"""Extract the code objects of cached FlyDSL artifacts and print per-kernel code size and
register / spill metadata: python3 /tmp/kinfo.py CACHE_GLOB NAME_FILTER..."""

import glob
import os
import pickle
import re
import subprocess
import sys
import tempfile

pat = sys.argv[1]
filters = sys.argv[2:]
LLVM = "/opt/rocm/llvm/bin"


def unescape(s):
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            nxt = s[i + 1]
            if nxt == "\\":
                out.append(0x5C)
                i += 2
            elif nxt == '"':
                out.append(0x22)
                i += 2
            else:
                out.append(int(s[i + 1 : i + 3], 16))
                i += 3
        else:
            out.append(ord(c))
            i += 1
    return bytes(out)


seen = set()
for path in glob.glob(pat):
    try:
        o = pickle.load(open(path, "rb"))
    except Exception:  # noqa: BLE001
        continue
    ir = getattr(o, "_ir_text", "") or ""
    m = re.search(r'bin = "((?:[^"\\]|\\.)*)"', ir)
    if not m:
        continue
    blob = unescape(m.group(1))
    with tempfile.NamedTemporaryFile(suffix=".hsaco", delete=False) as f:
        f.write(blob)
        co = f.name
    syms = subprocess.run(
        [f"{LLVM}/llvm-readelf", "-s", "-W", co], capture_output=True, text=True
    ).stdout
    notes = subprocess.run(
        [f"{LLVM}/llvm-readelf", "--notes", "-W", co], capture_output=True, text=True
    ).stdout
    for line in syms.splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[3] == "FUNC" and not parts[7].endswith(".kd"):
            name, size = parts[7], int(parts[2], 0) if parts[2].startswith("0x") else int(parts[2])
            if filters and not any(f in name for f in filters):
                continue
            if name in seen:
                continue
            seen.add(name)

            def meta(key):
                mm = re.search(rf"\.name:\s+{re.escape(name)}\b.*?$", notes, re.S | re.M)
                block = notes[mm.start():] if mm else notes
                k = re.search(rf"\.{key}:\s+(\d+)", block)
                return k.group(1) if k else "?"

            # the kernel's metadata block: between '.name: <name>' and the next '- .'
            blk = ""
            idx = notes.find(f".name:           {name}")
            if idx < 0:
                idx = notes.find(name)
            if idx >= 0:
                start = notes.rfind("  - ", 0, idx)
                end = notes.find("\n  - ", idx)
                blk = notes[start:end if end > 0 else len(notes)]

            def get(key):
                k = re.search(rf"\.{key}:\s+(\d+)", blk)
                return k.group(1) if k else "?"

            print(
                f"{name[:80]:80s} code {size:7d} B  sgpr {get('sgpr_count'):>4} "
                f"vgpr {get('vgpr_count'):>4} agpr {get('agpr_count'):>4} "
                f"sgpr_spill {get('sgpr_spill_count'):>4} vgpr_spill "
                f"{get('vgpr_spill_count'):>4} lds {get('group_segment_fixed_size'):>6} "
                f"scratch {get('private_segment_fixed_size'):>5}"
            )
    os.unlink(co)
