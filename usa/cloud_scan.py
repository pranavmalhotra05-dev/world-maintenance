"""Phoenix-metro LiDAR pool scan, one slice per cloud runner (GitHub Actions), using usa/lidar_water.py unchanged.

  python usa/cloud_scan.py plan  --shards 60                   -> usa/_cache/lidar_water/cloud_plan.json (run locally)
  python usa/cloud_scan.py shard --shard 7 --sub 0 --subs 2    -> out/phoenix_metro_lidar/<tx>_<ty>.json

The plan lists every Phoenix-metro tile with buildings that is not yet in web/app/data/pools_area/phoenix_metro_lidar,
cut into spatially contiguous slices of about equal building count (neighbouring tiles share LiDAR units, so a slice
downloads each unit once). On the runner each sub-process has its own unit cache and deletes a unit as soon as no later
tile of its list needs it, so disk stays small. Stops starting new tiles after --deadline seconds (job limit is 6 h).
Same data and licences as lidar_water.py: USGS 3DEP (public domain), USDA NAIP via Planetary Computer (public domain),
Overture buildings (ODbL / CDLA), TIGER places (public domain).
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lidar_water as L  # noqa: E402

AREA = "phoenix_metro"


def setup(cache_name="", out=None):
    L.AREA = AREA
    L.AC = L.CACHE / AREA
    if cache_name:                                  # private unit / tile cache per sub-process
        base = L.CACHE / cache_name
        L.UNITS, L.ANC, L.TILES = base / "units", base / "anc", base / "tiles"
    L.OUT = Path(out) if out else L.ROOT / "web" / "app" / "data" / "pools_area" / f"{AREA}_lidar"


def plan(shards):
    setup()
    tb = L.tile_building_counts()
    tiles, _ = L.city_tiles()
    done = {p.stem for p in L.OUT.glob("*_*.json")}
    todo = sorted([t for t in tiles if t in tb and f"{t[0]}_{t[1]}" not in done], key=lambda t: (t[0] // 4, t[1], t[0]))
    total = sum(tb[t] for t in todo)
    parts, cur, acc = [], [], 0
    for t in todo:                                   # 4-tile-wide north-south strips, cut by building count
        cur.append(t); acc += tb[t]
        if acc >= total / shards * (len(parts) + 1) and len(parts) < shards - 1:
            parts.append(cur); cur = []
    parts.append(cur)
    out = {"area": AREA, "made": time.strftime("%Y-%m-%d %H:%M"), "tiles_left": len(todo), "buildings": total,
           "shards": [[f"{a}_{b}" for a, b in p] for p in parts]}
    f = L.CACHE / "cloud_plan.json"
    f.write_text(json.dumps(out))
    print(f"plan: {len(todo)} tiles left ({len(done)} done), {len(parts)} slices of "
          f"{min(map(len, parts))}-{max(map(len, parts))} tiles -> {f}")


def shard(i, sub, subs, out, deadline):
    t_start = time.time()
    setup(f"w{i}_{sub}", out)
    L.FETCHER = f"w{i}_{sub}"
    L.UNITS.mkdir(parents=True, exist_ok=True)
    plan_ = json.load(open(L.CACHE / "cloud_plan.json"))
    mine = plan_["shards"][i][sub::subs] if subs > 1 else plan_["shards"][i]
    mine = [tuple(map(int, k.split("_"))) for k in mine]
    units = json.load(open(L.AC / "units.json"))["units"]
    need = [{f"{u['x']}_{u['y']}" for u in L.tile_units(tx, ty, units) if u["buildings"]} for tx, ty in mine]
    print(f"shard {i}.{sub}: {len(mine)} tiles", flush=True)
    _, gu = L.city_tiles()
    n_ok = n_fail = 0
    for k, (tx, ty) in enumerate(mine):
        if time.time() - t_start > deadline:
            print(f"shard {i}.{sub}: deadline reached after {k} tiles", flush=True); break
        if (L.OUT / f"{tx}_{ty}.json").exists():
            continue
        if not need[k]:                                  # no LiDAR unit with buildings: an empty `only` would fetch the whole metro
            print(f"  tile {tx}_{ty} [{k + 1}/{len(mine)}] no units, skipped", flush=True)
            continue
        try:
            L.fetch(threads=12, only=need[k])
            idx = private_index()
            st = L.detect_tile(tx, ty, units, idx, gu)
            if not st.get("skipped"):
                n_ok += 1
            print(f"  tile {tx}_{ty} [{k + 1}/{len(mine)}] holes {st.get('holes')} confirmed {st.get('confirmed')} "
                  f"{st.get('skipped', '')} ({(time.time() - t_start) / 60:.0f} min)", flush=True)
        except Exception as e:  # noqa: BLE001
            n_fail += 1
            print(f"  tile {tx}_{ty} failed: {str(e)[:300]}", flush=True)
            if n_fail >= 5 and n_ok == 0:
                sys.exit(f"shard {i}.{sub}: first {n_fail} tiles failed, stopping")
        later = set().union(*need[k + 1:]) if k + 1 < len(need) else set()
        for key in need[k] - later:                     # free the disk: this unit is not needed again
            (L.UNITS / f"{key}.npz").unlink(missing_ok=True)
            _IDX.pop(key, None)
    print(f"shard {i}.{sub}: {n_ok} tiles detected in {(time.time() - t_start) / 60:.0f} min", flush=True)


_IDX = {}


def private_index():
    """Like lidar_water.unit_index(), kept in memory for this process's own unit folder."""
    import numpy as np
    for p in L.UNITS.glob("*_*.npz"):
        if p.name.endswith(".tmp.npz") or p.stem in _IDX:
            continue
        z = np.load(p)
        _IDX[p.stem] = [int(z["i0"]), int(z["j0"]), *z["cnt"].shape]
    return {k: v for k, v in _IDX.items() if (L.UNITS / f"{k}.npz").exists()}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan", "shard"])
    ap.add_argument("--shards", type=int, default=60)
    ap.add_argument("--shard", type=int)
    ap.add_argument("--sub", type=int, default=0)
    ap.add_argument("--subs", type=int, default=1)
    ap.add_argument("--out", default="out/phoenix_metro_lidar")
    ap.add_argument("--deadline", type=float, default=5.2 * 3600)
    a = ap.parse_args()
    if a.cmd == "plan":
        plan(a.shards)
    else:
        shard(a.shard, a.sub, a.subs, a.out, a.deadline)
