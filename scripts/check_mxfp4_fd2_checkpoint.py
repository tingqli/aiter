#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2024-2026, Advanced Micro Devices, Inc. All rights reserved.
"""Check an MXFP4 MoE checkpoint on the Hugging Face Hub against MegaMoEGfx942's fd2
weight form, shard by shard, without downloading the shards.

``weights.prepare_weights`` (aiter/ops/flydsl/kernels/mega_moe_gfx942) keeps each 32-K
group's e8m0 scale as its distance (delta) below its output channel's largest scale and
refuses a group more than FD2_MAX_DELTA binades below it that holds a nonzero FP4
magnitude (the FP8 decode would flush it), and any e8m0 NaN (0xFF). For every shard this
reads the safetensors header and each routed expert's ``weight_scale`` with HTTP range
requests, and ``weight_packed`` only of the tensors with a group past FD2_MAX_DELTA. One
JSON line per shard goes to ``<out>/shards.jsonl``; a rerun skips the shards already
there. ``--summary`` prints the per-layer table, ``--self-check`` compares this rule with
``prepare_weights`` on a few experts (needs aiter and a GPU).

    python3 scripts/check_mxfp4_fd2_checkpoint.py --out /tmp/scan --self-check
    python3 scripts/check_mxfp4_fd2_checkpoint.py --out /tmp/scan
    python3 scripts/check_mxfp4_fd2_checkpoint.py --out /tmp/scan --summary
"""

import argparse
import json
import os
import re
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

HUB = "https://huggingface.co"
# weights._predelta keeps delta = channel max code - group code up to 11 (the fd2 FP8
# table holds E2M1 * 2^(5 - delta)); a group past it decodes to 0.
FD2_MAX_DELTA = 11
E8M0_NAN = 0xFF
# E2M1 magnitude of each 3-bit code
E2M1 = np.array([0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0])
# A routed expert's scale tensor: (layer, expert, projection).
SCALE = re.compile(r"\.layers\.(\d+)\..*\.experts\.(\d+)\.([^.]+)\.weight_scale$")
# The Hub signs CDN URLs for an hour: sign again after this many seconds.
URL_TTL = 45 * 60
# Violating groups recorded per shard.
EXAMPLES = 64
INDEX = "model.safetensors.index.json"


class Shard:
    """A safetensors file of a Hub repo read with HTTP range requests (a session per
    thread, on the signed CDN URL the Hub redirects to)."""

    def __init__(self, repo, revision, name, token=None):
        self.name = name
        self.url = f"{HUB}/{repo}/resolve/{revision}/{name}"
        self.auth = {"Authorization": f"Bearer {token}"} if token else {}
        self._lock = threading.Lock()
        self._local = threading.local()
        self._signed, self._signed_at = None, 0.0
        self.bytes = self.requests = 0
        n = struct.unpack("<Q", self.read(0, 8))[0]
        self.header = json.loads(self.read(8, n))
        self.header.pop("__metadata__", None)
        self.base = 8 + n

    def _session(self):
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        return self._local.session

    def _sign(self, refused=None):
        """The signed URL, fetched again when old or when ``refused`` was refused."""
        with self._lock:
            old = time.time() - self._signed_at > URL_TTL
            if self._signed is None or old or self._signed == refused:
                r = self._session().get(
                    self.url,
                    headers={**self.auth, "Range": "bytes=0-0"},
                    timeout=60,
                )
                r.raise_for_status()
                self._signed, self._signed_at = r.url, time.time()
            return self._signed

    def read(self, offset, size, attempts=8):
        """``size`` bytes from ``offset``."""
        for attempt in range(attempts):
            url = self._sign()
            try:
                r = self._session().get(
                    url,
                    headers={"Range": f"bytes={offset}-{offset + size - 1}"},
                    timeout=(30, 300),
                )
                if r.status_code in (401, 403):
                    self._sign(refused=url)
                if r.status_code != 206 or len(r.content) != size:
                    raise OSError(
                        f"HTTP {r.status_code}, {len(r.content)} of {size} bytes"
                    )
                with self._lock:
                    self.bytes += size
                    self.requests += 1
                return r.content
            except (requests.RequestException, OSError) as e:
                if attempt + 1 == attempts:
                    raise OSError(f"{self.name} [{offset}, +{size}): {e}") from e
                time.sleep(min(60, 2**attempt))

    def tensor(self, name):
        """A U8 tensor as a read-only numpy array."""
        info = self.header[name]
        if info["dtype"] != "U8":
            raise ValueError(f"{name}: {info['dtype']}, expected U8")
        a, b = info["data_offsets"]
        data = self.read(self.base + a, b - a)
        return np.frombuffer(data, np.uint8).reshape(info["shape"])


def scale_delta(scale):
    """-> (row max codes [N, 1], delta [N, G]) of a [N, K/32] e8m0 scale."""
    row_max = scale.max(axis=1, keepdims=True)
    return row_max, row_max.astype(np.int16) - scale


def flushed(scale, delta, rows, groups, packed):
    """Of the candidate groups (``rows``, ``groups``: delta > FD2_MAX_DELTA), the ones
    holding a nonzero FP4 magnitude -> (rows, groups, delta, largest |w| relative to
    the largest E2M1 value at the channel's top scale)."""
    g = packed.reshape(scale.shape[0], scale.shape[1], 16)[rows, groups]
    mag = np.maximum((g & 7).max(axis=1), (g >> 4 & 7).max(axis=1))
    bad = mag > 0
    d = delta[rows[bad], groups[bad]].astype(np.int64)
    rel = E2M1[mag[bad]] / 6.0 * np.exp2(-d)
    return rows[bad], groups[bad], d, rel


def check_tensor(shard, name, layer, expert, proj):
    """The fd2 check of one routed expert's weight_scale (and weight_packed when a
    group is past FD2_MAX_DELTA)."""
    s = shard.tensor(name)
    row_max, delta = scale_delta(s)
    out = {
        "key": f"{layer}.{proj}",
        "rows": s.shape[0],
        "groups": s.size,
        "nan": int((s == E8M0_NAN).sum()),
        "hist": np.bincount(delta.ravel(), minlength=256),
        "row_max_min": int(row_max.min()),
        "row_max_max": int(row_max.max()),
        "code_min": int(s.min()),
        "cand": 0,
        "viol": 0,
        "viol_rows": 0,
        "viol_hist": np.zeros(256, np.int64),
        "max_rel": 0.0,
        "examples": [],
    }
    rows, groups = np.nonzero(delta > FD2_MAX_DELTA)
    out["cand"] = int(rows.size)
    if rows.size:
        packed = shard.tensor(name[: -len("scale")] + "packed")
        if packed.shape != (s.shape[0], s.shape[1] * 16):
            raise ValueError(f"{name}: packed {packed.shape}, scale {s.shape}")
        r, g, d, rel = flushed(s, delta, rows, groups, packed)
        out["viol"] = int(r.size)
        if r.size:
            out["viol_rows"] = int(np.unique(r).size)
            out["viol_hist"] = np.bincount(d, minlength=256)
            out["max_rel"] = float(rel.max())
            out["examples"] = [
                {
                    "layer": layer,
                    "expert": expert,
                    "proj": proj,
                    "row": int(r[i]),
                    "group": int(g[i]),
                    "delta": int(d[i]),
                    "rel": float(rel[i]),
                }
                for i in np.argsort(-rel)[:EXAMPLES]
            ]
    return out


def _sparse(hist):
    return {str(i): int(c) for i, c in enumerate(hist) if c}


def scan_shard(args, name, token):
    """-> the JSON record of one shard."""
    t0 = time.time()
    shard = Shard(args.repo, args.revision, name, token)
    jobs = []
    for k, info in shard.header.items():
        m = SCALE.search(k)
        if m:
            jobs.append((info["data_offsets"][0], k, int(m[1]), int(m[2]), m[3]))
    jobs.sort()  # file order
    agg, examples = {}, []
    with ThreadPoolExecutor(args.workers) as pool:
        results = pool.map(lambda j: check_tensor(shard, *j[1:]), jobs)
        for r in results:
            a = agg.setdefault(
                r["key"],
                {
                    "tensors": 0,
                    "rows": 0,
                    "groups": 0,
                    "nan": 0,
                    "cand": 0,
                    "viol": 0,
                    "viol_rows": 0,
                    "viol_tensors": 0,
                    "hist": np.zeros(256, np.int64),
                    "viol_hist": np.zeros(256, np.int64),
                    "row_max_min": 255,
                    "row_max_max": 0,
                    "code_min": 255,
                    "max_rel": 0.0,
                },
            )
            a["tensors"] += 1
            a["viol_tensors"] += int(r["viol"] > 0)
            for f in ("rows", "groups", "nan", "cand", "viol", "viol_rows"):
                a[f] += r[f]
            a["hist"] += r["hist"]
            a["viol_hist"] += r["viol_hist"]
            a["row_max_min"] = min(a["row_max_min"], r["row_max_min"])
            a["row_max_max"] = max(a["row_max_max"], r["row_max_max"])
            a["code_min"] = min(a["code_min"], r["code_min"])
            a["max_rel"] = max(a["max_rel"], r["max_rel"])
            examples += r["examples"]
    for a in agg.values():
        a["hist"], a["viol_hist"] = _sparse(a["hist"]), _sparse(a["viol_hist"])
    examples.sort(key=lambda e: -e["rel"])
    return {
        "shard": name,
        "tensors": len(jobs),
        "bytes": shard.bytes,
        "requests": shard.requests,
        "seconds": round(time.time() - t0, 1),
        "layers": agg,
        "examples": examples[:EXAMPLES],
    }


def load_index(args, token):
    """The repo's safetensors index (cached in ``out``)."""
    path = os.path.join(args.out, INDEX)
    if not os.path.exists(path):
        r = requests.get(
            f"{HUB}/{args.repo}/resolve/{args.revision}/{INDEX}",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=300,
        )
        r.raise_for_status()
        with open(path + ".part", "wb") as f:
            f.write(r.content)
        os.replace(path + ".part", path)
    with open(path) as f:
        return json.load(f)["weight_map"]


def _wanted(spec):
    """'2,5-8' -> the set of 1-based shard numbers (None: all)."""
    if not spec:
        return None
    out = set()
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


def _shard_number(name, position):
    m = re.search(r"-(\d+)-of-\d+", name)
    return int(m[1]) if m else position


def _records(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def scan(args, token):
    names = sorted(set(load_index(args, token).values()))
    wanted = _wanted(args.shards)
    names = [
        n
        for i, n in enumerate(names, 1)
        if wanted is None or _shard_number(n, i) in wanted
    ]
    path = os.path.join(args.out, "shards.jsonl")
    done = {r["shard"] for r in _records(path)}
    todo = [n for n in names if n not in done]
    print(f"{len(names)} shards, {len(names) - len(todo)} already scanned", flush=True)
    failed = []
    for i, name in enumerate(todo, 1):
        try:
            rec = scan_shard(args, name, token)
        except (OSError, ValueError) as e:  # network or format: a rerun retries it
            failed.append(name)
            print(f"[{i}/{len(todo)}] {name}: FAILED {e!r}", flush=True)
            continue
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        layers = sorted({k.split(".")[0] for k in rec["layers"]}, key=int)
        cand = sum(a["cand"] for a in rec["layers"].values())
        viol = sum(a["viol"] for a in rec["layers"].values())
        print(
            f"[{i}/{len(todo)}] {name}: layers {','.join(layers) or '-'} "
            f"tensors {rec['tensors']} candidates {cand} violations {viol} "
            f"{rec['bytes'] / 1e6:.0f} MB in {rec['requests']} requests, "
            f"{rec['seconds']} s",
            flush=True,
        )
    if failed:
        print(f"{len(failed)} shards failed (rerun to retry): {failed}", flush=True)
    summary(args)
    return 1 if failed else 0


def summary(args):
    """Per layer and projection: tensors, the channels' top codes, groups by delta,
    candidates (delta > FD2_MAX_DELTA) and violations (candidates with a nonzero
    FP4)."""
    merged = {}
    for rec in _records(os.path.join(args.out, "shards.jsonl")):
        for key, a in rec["layers"].items():
            if key not in merged:
                merged[key] = {**a, "hist": {}, "viol_hist": {}}
            else:  # a layer split over two shards
                m = merged[key]
                for f in ("tensors", "rows", "groups", "nan", "cand", "viol"):
                    m[f] += a[f]
                m["viol_rows"] += a["viol_rows"]
                m["viol_tensors"] += a["viol_tensors"]
                m["row_max_min"] = min(m["row_max_min"], a["row_max_min"])
                m["row_max_max"] = max(m["row_max_max"], a["row_max_max"])
                m["code_min"] = min(m["code_min"], a["code_min"])
                m["max_rel"] = max(m["max_rel"], a["max_rel"])
            m = merged[key]
            for h in ("hist", "viol_hist"):
                for d, c in a[h].items():
                    m[h][d] = m[h].get(d, 0) + c
    if not merged:
        print("no shards scanned yet")
        return
    keys = sorted(merged, key=lambda k: (int(k.split(".")[0]), k.split(".")[1]))
    print(
        "| layer.proj | tensors | top code | max delta | delta 9-11 | delta > 11 "
        "| nonzero (violations) | violating rows | max rel | NaN |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|")
    total = {"tensors": 0, "cand": 0, "viol": 0, "nan": 0}
    bad_layers = set()
    for k in keys:
        a = merged[k]
        hist = {int(d): c for d, c in a["hist"].items()}
        near = sum(c for d, c in hist.items() if 9 <= d <= FD2_MAX_DELTA)
        print(
            f"| {k} | {a['tensors']} | {a['row_max_min']}-{a['row_max_max']} "
            f"| {max(hist)} | {near} | {a['cand']} | {a['viol']} | {a['viol_rows']} "
            f"| {a['max_rel']:.2e} | {a['nan']} |"
        )
        for f in total:
            total[f] += a[f]
        if a["viol"] or a["nan"]:
            bad_layers.add(int(k.split(".")[0]))
    print(
        f"\n{len(keys)} layer projections, {total['tensors']} tensors: "
        f"{total['cand']} groups past delta {FD2_MAX_DELTA}, {total['viol']} of "
        f"them nonzero, {total['nan']} NaN scales."
    )
    if bad_layers:
        print(f"prepare_weights refuses layers {sorted(bad_layers)}")
    else:
        print("prepare_weights accepts every scanned layer")


def _aiter_modules():
    """(aiter.ops.shuffle, mega_moe_gfx942.weights). Where the aiter package does not
    import (e.g. a FlyDSL below its pin), both files of this checkout by path, with
    stubs for the helpers shuffle.py imports that the a16w4 shuffles do not call."""
    try:
        from aiter.ops import shuffle
        from aiter.ops.flydsl.kernels.mega_moe_gfx942 import weights

        return shuffle, weights
    except ImportError as e:
        print(f"  aiter does not import ({e}): loading its files by path")
    import importlib.util
    import types

    def unused(*args, **kwargs):
        raise RuntimeError("stub: not available without the aiter package")

    stubs = {
        "aiter.jit.utils.build_targets": "is_gfx1250_family",
        "aiter.jit.utils.chip_info": "get_gfx_runtime",
        "aiter.ops.moe_nvfp4_common": "scale_gs",
    }
    for name, attr in stubs.items():
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)
            setattr(sys.modules[name], attr, unused)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = []
    for name, rel in (
        ("_fd2_shuffle", "aiter/ops/shuffle.py"),
        ("_fd2_weights", "aiter/ops/flydsl/kernels/mega_moe_gfx942/weights.py"),
    ):
        spec = importlib.util.spec_from_file_location(name, os.path.join(root, rel))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out.append(module)
    return tuple(out)


def self_check(args, token, experts):
    """The scan's rule against weights.prepare_weights on ``experts`` experts of the
    first routed-expert layer: the channels' top codes must equal tail_exp, and a group
    put 12 binades below its channel's top with a nonzero FP4 must be refused by
    both."""
    import torch

    shuffle, fd2 = _aiter_modules()

    wm = load_index(args, token)
    first = min(
        (k for k in wm if SCALE.search(k)), key=lambda k: int(SCALE.search(k)[1])
    )
    prefix = first.split(".experts.")[0]
    print(f"self-check on {prefix}, experts 0-{experts - 1}")
    shards = {}

    def get(e, proj, kind):
        name = f"{prefix}.experts.{e}.{proj}.weight_{kind}"
        if wm[name] not in shards:
            shards[wm[name]] = Shard(args.repo, args.revision, wm[name], token)
        return shards[wm[name]].tensor(name)

    def stack(projs, kind):
        return np.stack(
            [np.concatenate([get(e, p, kind) for p in projs]) for e in range(experts)]
        )

    # natural layout: w1 = [gate; up] [E, 2I, H/2], w2 [E, H, I/2]
    w = {"w1": stack(("w1", "w3"), "packed"), "w2": stack(("w2",), "packed")}
    s = {"w1": stack(("w1", "w3"), "scale"), "w2": stack(("w2",), "scale")}

    def rule(which):
        """-> (top codes [E, N], violating (expert, row, group) triples)."""
        found, tops = [], []
        for e in range(experts):
            top, delta = scale_delta(s[which][e])
            rows, groups = np.nonzero(delta > FD2_MAX_DELTA)
            r, g, _, _ = flushed(s[which][e], delta, rows, groups, w[which][e])
            found += [(e, int(i), int(j)) for i, j in zip(r, g)]
            tops.append(top[:, 0])
        return np.stack(tops).astype(np.int32), found

    def fd2_form(wv, sv):
        def dev(x, dtype):
            return torch.from_numpy(np.ascontiguousarray(x)).cuda().view(dtype)

        out = []
        for k in ("w1", "w2"):
            sw = shuffle.shuffle_weight_a16w4(
                dev(wv[k], torch.float4_e2m1fn_x2), 16, False
            )
            flat = sv[k].reshape(-1, sv[k].shape[-1])
            ss = shuffle.shuffle_scale_a16w4(
                dev(flat, torch.float8_e8m0fnu), experts, False
            )
            out += [sw, ss]
        return fd2.prepare_weights(*out)

    ok = True
    # this sample's own violations zeroed: prepare_weights must accept it
    for k in ("w1", "w2"):
        w[k] = w[k].copy()
        _, found = rule(k)
        for e, r, g in found:
            w[k][e, r, g * 16 : (g + 1) * 16] = 0
        if found:
            print(f"  {k}: {len(found)} real violations in the sample, zeroed")
    w1f, s1f, w2f, s2f = fd2_form(w, s)
    for k, (wf, sf) in (("w1", (w1f, s1f)), ("w2", (w2f, s2f))):
        top, _ = rule(k)
        tail = fd2.tail_exp(wf, sf).cpu().numpy()
        same = np.array_equal(top, tail)
        ok &= same
        print(f"  {k}: channel top codes == tail_exp: {same}")
    # one group 12 binades below the top of expert 0's first channel with a nonzero
    # FP4 (a group not holding the top, so the top stays)
    s["w1"] = s["w1"].copy()
    top = int(s["w1"][0, 0].max())
    g = int(np.argmin(s["w1"][0, 0]))
    if s["w1"][0, 0, g] == top or top < FD2_MAX_DELTA + 1:
        print("  cannot inject: the channel's codes are all equal or too small")
        return 1
    s["w1"][0, 0, g] = top - (FD2_MAX_DELTA + 1)
    w["w1"][0, 0, g * 16 : (g + 1) * 16] = 0x22
    _, found = rule("w1")
    try:
        fd2_form(w, s)
        refused = 0
    except ValueError as e:
        refused = int(str(e).split()[0])
    same = len(found) == 1 and refused == 1
    ok &= same
    print(
        f"  injected group: the scan finds {len(found)}, prepare_weights refuses "
        f"{refused}: {same}"
    )
    print("self-check", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--repo", default="moonshotai/Kimi-K3.1-Pro")
    p.add_argument("--revision", default="main")
    p.add_argument("--out", required=True, help="results directory")
    p.add_argument("--shards", default="", help="shard numbers, e.g. 2,5-8 (all)")
    p.add_argument("--workers", type=int, default=32, help="parallel range requests")
    p.add_argument("--summary", action="store_true", help="print the results only")
    p.add_argument(
        "--self-check",
        type=int,
        nargs="?",
        const=4,
        default=0,
        metavar="EXPERTS",
        help="compare the rule with prepare_weights on EXPERTS experts (4)",
    )
    args = p.parse_args()
    os.makedirs(args.out, exist_ok=True)
    token = os.environ.get("HF_TOKEN")
    if args.summary:
        summary(args)
        return 0
    if args.self_check:
        return self_check(args, token, args.self_check)
    return scan(args, token)


if __name__ == "__main__":
    sys.exit(main())
