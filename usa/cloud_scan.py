"""LiDAR pool scan in slices on cloud runners (GitHub Actions), using usa/lidar_water.py.

  python usa/cloud_scan.py plan  --shards 60 [--area tucson]                -> slice plan (run locally)
  python usa/cloud_scan.py shard --shard 7 --sub 0 --subs 2 [--area tucson] -> out/<area>_lidar/<tx>_<ty>.json

Areas: phoenix_metro (one 3DEP project) or any Arizona area of lidar_water.AZ_AREAS (one part per 3DEP project, each 1 km
tile assigned to the newest project covering it; see lidar_water.prep_az). Plans: usa/_cache/lidar_water/cloud_plan.json
for phoenix_metro, usa/_cache/lidar_water/<area>/cloud_plan.json for the others.

The plan lists every tile with buildings that is not yet in web/app/data/pools_area/<area>_lidar, cut into spatially
contiguous slices of about equal building count (neighbouring tiles share LiDAR units, so a slice downloads each unit
once). On the runner each sub-process has its own unit cache and deletes a unit as soon as no later tile of its list needs
it, so disk stays small. Stops starting new tiles after --deadline seconds (job limit is 6 h).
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


def plan_file():
    return L.CACHE / "cloud_plan.json" if AREA == "phoenix_metro" else L.CACHE / AREA / "cloud_plan.json"


def parts():
    """[(part or None, [tiles])]: the metro is one part; an Arizona area has one per LiDAR project."""
    if AREA not in L.AZ_AREAS:
        return [(None, None)]
    return [(p, None) for p in L.az_parts(AREA)]


def setup(cache_name="", out=None, part=None):
    if AREA in L.AZ_AREAS:
        L.use_part(AREA, part)
    else:
        L.AREA = AREA
        L.AC = L.CACHE / AREA
    if cache_name:                                  # private unit / tile cache per sub-process (and per LiDAR part)
        base = L.CACHE / cache_name
        sub = part["project"] if part else ""
        L.UNITS, L.ANC, L.TILES = base / "units" / sub, base / "anc" / sub, base / "tiles"
    L.OUT = Path(out) if out else L.ROOT / "web" / "app" / "data" / "pools_area" / f"{AREA}_lidar"


def plan(shards):
    todo, tb_all, owner = [], {}, {}
    for part, _ in parts():
        setup(part=part)
        tb = L.tile_building_counts()
        tiles, _ = L.city_tiles()
        done = {p.stem for p in L.OUT.glob("*_*.json")}
        for t in tiles:
            if t in tb and f"{t[0]}_{t[1]}" not in done and t not in owner:
                todo.append(t); tb_all[t] = tb[t]; owner[t] = part["project"] if part else None
    todo.sort(key=lambda t: (t[0] // 4, t[1], t[0]))
    total = sum(tb_all[t] for t in todo)
    sl, cur, acc = [], [], 0
    for t in todo:                                   # 4-tile-wide north-south strips, cut by building count
        cur.append(t); acc += tb_all[t]
        if acc >= total / shards * (len(sl) + 1) and len(sl) < shards - 1:
            sl.append(cur); cur = []
    sl.append(cur)
    sl = [s for s in sl if s]
    out = {"area": AREA, "made": time.strftime("%Y-%m-%d %H:%M"), "tiles_left": len(todo), "buildings": total,
           "shards": [[f"{a}_{b}" for a, b in p] for p in sl]}
    if AREA in L.AZ_AREAS:
        out["project_of"] = {f"{a}_{b}": owner[(a, b)] for a, b in todo}
    f = plan_file()
    f.write_text(json.dumps(out))
    print(f"plan {AREA}: {len(todo)} tiles left, {len(sl)} slices of {min(map(len, sl)) if sl else 0}-"
          f"{max(map(len, sl)) if sl else 0} tiles -> {f}")


def shard(i, sub, subs, out, deadline):
    t_start = time.time()
    plan_ = json.load(open(plan_file()))
    if i >= len(plan_["shards"]):
        print(f"shard {i}: not in the plan ({len(plan_['shards'])} slices)"); return
    mine_all = plan_["shards"][i][sub::subs] if subs > 1 else plan_["shards"][i]
    print(f"shard {i}.{sub}: {len(mine_all)} tiles", flush=True)
    po = plan_.get("project_of", {})
    n_ok = n_fail = n_seen = 0
    for part, _ in parts():
        name = part["project"] if part else None
        mine = [tuple(map(int, k.split("_"))) for k in mine_all if po.get(k) == name]
        if not mine:
            continue
        setup(f"w{i}_{sub}", out, part)
        L.FETCHER = f"w{i}_{sub}"
        L.UNITS.mkdir(parents=True, exist_ok=True)
        _IDX.clear()
        units = json.load(open(L.AC / "units.json"))["units"]
        need = [{f"{u['x']}_{u['y']}" for u in L.tile_units(tx, ty, units) if u["buildings"]} for tx, ty in mine]
        _, gu = L.city_tiles()
        if name:
            print(f"  part {name}: {len(mine)} tiles, {L.R} m cells", flush=True)
        for k, (tx, ty) in enumerate(mine):
            n_seen += 1
            if time.time() - t_start > deadline:
                print(f"shard {i}.{sub}: deadline reached after {n_seen - 1} tiles", flush=True); return
            if (L.OUT / f"{tx}_{ty}.json").exists():
                continue
            if not need[k]:                              # no LiDAR unit with buildings: an empty `only` would fetch everything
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
            for key in need[k] - later:                 # free the disk: this unit is not needed again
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
    ap.add_argument("--area", default="phoenix_metro", choices=["phoenix_metro", *L.AZ_AREAS])
    ap.add_argument("--shards", type=int, default=60)
    ap.add_argument("--shard", type=int)
    ap.add_argument("--sub", type=int, default=0)
    ap.add_argument("--subs", type=int, default=1)
    ap.add_argument("--out", default="")
    ap.add_argument("--deadline", type=float, default=5.2 * 3600)
    a = ap.parse_args()
    AREA = a.area
    if a.cmd == "plan":
        plan(a.shards)
    else:
        shard(a.shard, a.sub, a.subs, a.out or f"out/{AREA}_lidar", a.deadline)
