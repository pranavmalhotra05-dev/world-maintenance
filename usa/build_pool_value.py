"""High-value pool areas: every census tract in the Phoenix metro scored by the pools found in it and what they are worth.

Inputs (all green): pools from the LiDAR scan (web/app/data/pools_area/{phoenix_metro_lidar,scottsdale_lidar}, photo-confirmed
holes of kind "pool"), 2020 census tracts with ACS 2020-2024 median home value and income (web/usa/data/tracts/AZ.json,
US federal works).

Per tract:
  pools, green          photo-confirmed pools, of which green (algae) in the latest photo
  pools_km2             pools per km2 of tract land (route density: more stops per mile driven)
  value_yr              yearly weekly-service value if every pool were a customer:
                        pools x $170/month x 12 x premium, premium 1.0 / 1.15 / 1.3 for median home value
                        < $450k / $450-800k / > $800k (bigger pools, spas, water features cost more to service)
  value_km2             value_yr per km2: the map colour (money per area driven)
The $170/month is the 2026 Phoenix weekly full-service midpoint ($150-190, poolservicemap.com / pooldial.com); the premium
tiers are an assumption, stated as such in the viewer.

  .venv/Scripts/python.exe usa/build_pool_value.py

Writes phoenix_metro.json (metro tracts, as before) and arizona.json (every Arizona tract with scanned pools: Phoenix
metro plus the Arizona areas of usa/lidar_water.py AZ_AREAS that have been scanned, plus the photo-only towns of
usa/pools_naip_towns.py: their pools with water on the newest NAIP flight).
"""
import glob
import json
import math
from pathlib import Path

from shapely import STRtree
from shapely.geometry import Point, shape

ROOT = Path(__file__).resolve().parents[1]
PA = ROOT / "web/app/data/pools_area"
BBOX = (-112.95, 32.85, -111.25, 34.05)
PRICE = 170
NAIP_WATER = ("clean_blue", "turquoise", "green_algae", "dark")


def premium(hv):
    return 1.0 if hv is None or hv < 450000 else 1.15 if hv < 800000 else 1.3


def build(slug, bbox, areas):
    tr = json.load(open(ROOT / "web/usa/data/tracts/AZ.json"))["tracts"]
    tr = [t for t in tr if t.get("geom") and (bbox is None or (bbox[0] < t["c"][0] < bbox[2] and bbox[1] < t["c"][1] < bbox[3]))]
    geoms = [shape({"type": "MultiPolygon", "coordinates": t["geom"]}) for t in tr]
    tree = STRtree(geoms)
    cnt, grn = [0] * len(tr), [0] * len(tr)
    seen = set()
    for area in areas:
        for f in glob.glob(str(PA / area / "*_*.json")):
            name = Path(f).stem
            key = name if area in ("phoenix_metro_lidar", "scottsdale_lidar") else area + "/" + name
            if key in seen:                      # metro tiles copied from Scottsdale: count once
                continue
            seen.add(key)
            d = json.load(open(f))
            if area.endswith("_naip"):           # photo-only towns: pools with water on the newest NAIP flight
                items = [(p["centre"], p["latest_state"] == "green_algae") for p in d.get("pools", [])
                         if p.get("kind") != "community" and p.get("latest_state") in NAIP_WATER]
            else:
                items = [(h["centre"], (h.get("photo") or {}).get("state") == "green_algae") for h in d.get("holes", [])
                         if h.get("kind") == "pool" and h.get("label") == "water hole confirmed by photo"]
            for c, green in items:
                for i in tree.query(Point(c), predicate="within"):
                    cnt[i] += 1
                    grn[i] += green
                    break
    out = []
    for t, g, n, gn in zip(tr, geoms, cnt, grn):
        if not n:
            continue
        lat = math.radians(t["c"][1])
        km2 = g.area * (111.32 * math.cos(lat)) * 110.57
        m = t.get("m") or {}
        hv = m.get("home_value")
        vy = round(n * PRICE * 12 * premium(hv))
        out.append({"g": t["g"], "geom": t["geom"], "c": t["c"], "pools": n, "green": gn, "km2": round(km2, 2),
                    "pools_km2": round(n / max(km2, 0.01), 1), "home_value": hv, "income": m.get("income"),
                    "value_yr": vy, "value_km2": round(vy / max(km2, 0.01))})
    out.sort(key=lambda r: -r["value_km2"])
    dst = ROOT / "web/app/data/pool_value"
    dst.mkdir(parents=True, exist_ok=True)
    tot = {"tracts": len(out), "pools": sum(r["pools"] for r in out), "green": sum(r["green"] for r in out),
           "value_yr": sum(r["value_yr"] for r in out)}
    (dst / f"{slug}.json").write_text(json.dumps({
        "area": slug, "price_month": PRICE, "premium": {"<450k": 1.0, "450-800k": 1.15, ">800k": 1.3},
        "sources": "Pools: USGS 3DEP LiDAR + USDA NAIP 2025 (public domain), this project's scan. Tracts, home value, income: "
                   "US Census Bureau 2020 tracts + ACS 2020-2024 (public domain). Price: 2026 Phoenix weekly full-service midpoint "
                   "(poolservicemap.com, pooldial.com).",
        "totals": tot, "tracts": out}, separators=(",", ":")))
    print(slug, tot, "top:", [(r["g"], r["pools"], r["home_value"], r["value_km2"]) for r in out[:5]])


def main():
    build("phoenix_metro", BBOX, ("phoenix_metro_lidar", "scottsdale_lidar"))
    az = sorted(p.name for p in PA.glob("*_lidar") if p.is_dir() and p.name not in ("phoenix_metro_lidar", "scottsdale_lidar"))
    az += sorted(p.name for p in PA.glob("*_naip") if p.is_dir())      # photo-only towns (usa/pools_naip_towns.py)
    build("arizona", None, ("phoenix_metro_lidar", "scottsdale_lidar", *az))


if __name__ == "__main__":
    main()
