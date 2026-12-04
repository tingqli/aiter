"""Disassemble cached FlyDSL kernels whose names contain a filter:
python3 /tmp/kdis.py OUTDIR FILTER... (cache: ~/.flydsl/cache/*/*.pkl and *.pkl)"""
import glob, os, pickle, re, subprocess, sys, tempfile
sys.path.insert(0, "/tmp")
out, filters = sys.argv[1], sys.argv[2:]
os.makedirs(out, exist_ok=True)
LLVM = "/opt/rocm/llvm/bin"
from kinfo_unescape import unescape  # noqa
paths = glob.glob(os.path.expanduser("~/.flydsl/cache/**/*.pkl"), recursive=True)
done = set()
for path in sorted(paths, key=os.path.getmtime):
    try:
        o = pickle.load(open(path, "rb"))
    except Exception:
        continue
    ir = getattr(o, "_ir_text", "") or ""
    m = re.search(r'bin = "((?:[^"\\]|\\.)*)"', ir)
    if not m:
        continue
    blob = unescape(m.group(1))
    with tempfile.NamedTemporaryFile(suffix=".hsaco", delete=False) as f:
        f.write(blob)
        co = f.name
    syms = subprocess.run([f"{LLVM}/llvm-readelf", "-s", "-W", co], capture_output=True, text=True).stdout
    names = [l.split()[7] for l in syms.splitlines() if len(l.split()) >= 8 and l.split()[3] == "FUNC" and not l.split()[7].endswith(".kd")]
    for name in names:
        if all(f in name for f in filters):
            dis = subprocess.run([f"{LLVM}/llvm-objdump", "-d", "--no-show-raw-insn", co], capture_output=True, text=True).stdout
            fn = os.path.join(out, name[:150] + ".s")
            open(fn, "w").write(dis)
            print(fn, len(dis.splitlines()), os.path.getmtime(path))
    os.unlink(co)
