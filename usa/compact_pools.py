"""Compact LiDAR pool tiles for the website (format v2), keeping everything the viewer shows.

The source tiles in web/app/data/pools_area/<area>/ stay full (scan diagnostics included). This writes slim copies for
publishing: outlines as whole-number decimetre offsets from the pool centre (10 cm, finer than the 0.5 m LiDAR grid),
repeated points and straight-line midpoints dropped, scan diagnostics (ndwi, rgb, cell counts...) dropped, and repeated
text values (city, kind, label, photo verdict/state/date) stored once per tile. web/app/poolsarea.js unpacks v2 back to
the same objects, so the map, tooltips and filters are unchanged.

  .venv/Scripts/python.exe usa/compact_pools.py SRC_DIR DST_DIR
"""
import glob
import json
import math
import os
import shutil
import sys

FIELDS = (("city", None), ("kind", None), ("label", None), ("verdict", "photo"), ("state", "photo"),
          ("date", "photo"), ("year", "photo"), ("project", "lidar"), ("year", "lidar"))


def ring_dm(ring, cx, cy):
    kx, ky = 111320 * math.cos(math.radians(cy)) * 10, 110574 * 10
    q = [(round((x - cx) * kx), round((y - cy) * ky)) for x, y in ring]
    o = [q[0]]
    for p in q[1:]:
        if p != o[-1]:
            o.append(p)
    out = [o[0]]
    for i in range(1, len(o) - 1):          # drop points on a straight line between neighbours (exact, integer test)
        a, b, c = out[-1], o[i], o[i + 1]
        if (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) != 0:
            out.append(b)
    out.append(o[-1])
    return [v for p in out for v in p]


def compact(d):
    tab = {f"{s or ''}{f}": [] for f, s in FIELDS}
    holes = []
    for h in d.get("holes", []):
        if not h.get("ring") or len(h["ring"]) < 3:
            continue
        cx, cy = h["centre"]
        o = {"i": h["id"], "c": [round(cx, 7), round(cy, 7)], "a": h.get("area_m2"), "r": ring_dm(h["ring"], cx, cy)}
        x = []
        for f, s in FIELDS:
            src = h.get(s) if s else h
            v = (src or {}).get(f) if s else h.get(f)
            k = f"{s or ''}{f}"
            if v is None:
                x.append(-1)
                continue
            t = tab[k]
            if v not in t:
                t.append(v)
            x.append(t.index(v))
        o["x"] = x
        holes.append(o)
    out = {k: v for k, v in d.items() if k != "holes"}
    out.update({"v": 2, "T": [tab[f"{s or ''}{f}"] for f, s in FIELDS], "holes": holes})
    return out


def main(src, dst):
    os.makedirs(dst, exist_ok=True)
    a = b = 0
    for f in glob.glob(os.path.join(src, "*.json")):
        name = os.path.basename(f)
        a += os.path.getsize(f)
        if name == "index.json":
            shutil.copy(f, os.path.join(dst, name))
            b += os.path.getsize(f)
            continue
        s = json.dumps(compact(json.load(open(f))), separators=(",", ":"))
        open(os.path.join(dst, name), "w").write(s)
        b += len(s)
    print(f"{src}: {a / 1e6:.0f} MB -> {b / 1e6:.0f} MB")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
