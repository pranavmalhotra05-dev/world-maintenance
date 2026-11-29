"""Photo-only pool pass (USDA NAIP, newest flight 2025 + history) for Arizona towns whose only LiDAR is a 2023 National
Map LAZ project that cannot be downloaded (rockyweb.usgs.gov answers scripted downloads with a browser challenge; not in
the AWS EPT bucket either): Sedona + Village of Oak Creek, Rio Verde, Page, and the part of Kingman outside the EPT survey.

Runs the Scottsdale NAIP detector usa/pools_area_az.py unchanged (imported; its globals are pointed at each town):

  python usa/pools_naip_towns.py prep     [--town sedona]
  python usa/pools_naip_towns.py detect   [--town sedona] [--workers 4]
  python usa/pools_naip_towns.py finalize [--town sedona]

Boundaries: 2020 Census Urban Areas (TIGERweb ACS2024 layer 88, public domain) clipped to Arizona; Kingman = its urban
area minus the 1 km tiles the LiDAR scan covers (usa/_cache/lidar_water/kingman/parts.json). Outputs
web/app/data/pools_area/<town>_naip/ (same format as web/app/data/pools_area/scottsdale/). Data: NAIP via Microsoft
Planetary Computer (public domain), Overture buildings (ODbL / CDLA), Census TIGER (public domain).
"""
import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pools_area_az as PAZ  # noqa: E402
from common import ROOT  # noqa: E402

TOWNS = {
    "sedona": {"name": "Sedona and Village of Oak Creek, AZ", "ua": ["80470", "90640"]},
    "rio_verde": {"name": "Rio Verde, AZ", "ua": ["75092"]},
    "page": {"name": "Page, AZ", "ua": ["66808"]},
    "kingman": {"name": "Kingman, AZ (tiles the LiDAR scan does not cover)", "ua": ["45127"], "minus_lidar": "kingman"},
}


def configure(town):
    """Point the Scottsdale detector's module globals at one town (also called inside every worker process)."""
    slug = f"{town}_naip"
    PAZ.AREA, PAZ.NAME, PAZ.GEOID = slug, TOWNS[town]["name"], ",".join(TOWNS[town]["ua"])
    PAZ.CACHE = ROOT / "usa" / "_cache" / "pools_area" / slug
    PAZ.OUT = ROOT / "web" / "app" / "data" / "pools_area" / slug
    PAZ.LOG = ROOT / "usa" / "_cache" / "pools_area" / f"{slug}_run.log"
    PAZ.CACHE.mkdir(parents=True, exist_ok=True)


def boundary(town):
    """Write CACHE/boundary.geojson before PAZ.prep() (which then skips its own TIGER Places query)."""
    from shapely.geometry import box, mapping, shape
    from shapely.ops import transform, unary_union
    import lidar_water as LW
    bf = PAZ.CACHE / "boundary.geojson"
    if bf.exists():
        return
    t = TOWNS[town]
    fc = LW.tiger_query(88, where="GEOID IN (" + ",".join(f"'{g}'" for g in t["ua"]) + ")")
    az = shape(LW.tiger_query(80, where="NAME='Arizona'")["features"][0]["geometry"]).buffer(0)
    g = unary_union([shape(f["geometry"]).buffer(0) for f in fc["features"]]).intersection(az)
    if t.get("minus_lidar"):
        pj = json.load(open(LW.CACHE / t["minus_lidar"] / "parts.json"))
        keep = set(pj["tiles_without_lidar"])
        # plus planned LiDAR tiles the scan could not do (no points / no work unit at the survey edge)
        pf = LW.CACHE / t["minus_lidar"] / "cloud_plan.json"
        done = {p.stem for p in (ROOT / "web" / "app" / "data" / "pools_area" / f"{t['minus_lidar']}_lidar").glob("*_*.json")}
        if pf.exists():
            keep |= {k for s in json.load(open(pf))["shards"] for k in s if k not in done}
        inv = LW.tf(LW.UTM, 4326)
        tiles = unary_union([transform(lambda a, b, z=None: inv.transform(a, b),
                                       box(int(k.split("_")[0]) * 1000, int(k.split("_")[1]) * 1000,
                                           int(k.split("_")[0]) * 1000 + 1000, int(k.split("_")[1]) * 1000 + 1000)) for k in keep])
        g = g.intersection(tiles)
    km2 = transform(LW.tf(4326, LW.UTM).transform, g).area
    json.dump({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {
        "NAME": t["name"], "GEOID": ",".join(t["ua"]), "AREALAND": round(km2),
        "source": "US Census TIGER 2020 Urban Areas (TIGERweb ACS2024 layer 88) clipped to Arizona"
                  + ("; minus the tiles covered by the LiDAR scan" if t.get("minus_lidar") else "")},
        "geometry": mapping(g)}]}, open(bf, "w"))
    PAZ.log(f"{town}: boundary {km2 / 1e6:.1f} km2")


def _work(town, t):
    configure(town)
    try:
        return PAZ.detect_tile(t, False)
    except Exception as e:  # noqa: BLE001
        return t["id"], "FAILED " + repr(e)[:200] + " " + traceback.format_exc()[-400:]


def detect(town, workers):
    tiles = [t for t in json.load(open(PAZ.CACHE / "tiles.json"))["tiles"] if t["buildings_in_tile"] > 0]
    todo = sorted([t for t in tiles if not (PAZ.CACHE / "tiles" / f"{t['id']}.json").exists()], key=lambda t: -t["buildings_in_tile"])
    PAZ.log(f"{town} detect: {len(tiles)} tiles with buildings, {len(todo)} to run")
    t0 = time.time()
    with ProcessPoolExecutor(workers) as ex:
        futs = [ex.submit(_work, town, t) for t in todo]
        for n, f in enumerate(as_completed(futs), 1):
            tid, msg = f.result()
            PAZ.log(f"  {town} [{n}/{len(todo)}] {tid}: {str(msg)[:200]}  {(time.time() - t0) / 60:.1f} min")


def finalize(town):
    idx = PAZ.finalize()
    # the detector's source line names Scottsdale's Places boundary: restate the town's boundary source
    f = PAZ.OUT / "index.json"
    d = json.load(open(f))
    b = json.load(open(PAZ.CACHE / "boundary.geojson"))["features"][0]["properties"]
    d["boundary"]["source"] = b["source"]
    d["sources"] = [s for s in d["sources"] if "TIGER" not in s["name"]] + [
        {"name": b["source"], "licence": "public domain (US Government work)",
         "url": "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer/88"}]
    d["method"] = "usa/research/pools_area_scottsdale.md (same NAIP detector, run by usa/pools_naip_towns.py)"
    # stricter keep rule for these towns: without LiDAR there is no 'no laser return' test, and canyon shade, creeks and
    # stock tanks (Oak Creek, Sedona) pass the desert photo rules as 'dark' water. Keep a pool only if a building is within
    # 30 m (kind residential / community) and it shows clear pool water (blue, turquoise or algae green) on the newest flight.
    POOLISH = {"clean_blue", "turquoise", "green_algae"}
    newest = d["snapshots"][-1]["id"]
    kept = dropped = green_now = 0
    for t in d["tiles"]:
        if not t.get("file"):
            continue
        tf_ = PAZ.OUT / t["file"]
        doc = json.load(open(tf_))
        keep = [p for p in doc["pools"] if p["kind"] != "unknown" and p["states"].get(newest) in POOLISH]
        dropped += len(doc["pools"]) - len(keep)
        kept += len(keep)
        green_now += sum(p["latest_state"] == "green_algae" for p in keep)
        doc["pools"] = keep
        doc["counts"]["pools"] = len(keep)
        t["counts"]["pools"] = len(keep)
        if keep:
            json.dump(doc, open(tf_, "w", encoding="utf-8"), separators=(",", ":"))
        else:
            tf_.unlink(missing_ok=True); t["file"] = None
    d["totals"].update(pools=kept, green_now=green_now, dropped_by_town_rule=dropped)
    d["keep_rule"] = ("photo-only towns: a building within 30 m and clear pool water (blue, turquoise or algae green) on the "
                      f"newest NAIP flight ({newest}); counts other than pools / green_now are before this rule")
    d["lidar_note"] = "Photo-only: this area's newest LiDAR (2023, USGS National Map LAZ) could not be downloaded."
    json.dump(d, open(f, "w", encoding="utf-8"), separators=(",", ":"))
    return idx


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prep", "detect", "finalize", "all"])
    ap.add_argument("--town", choices=list(TOWNS))
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    for town in ([a.town] if a.town else list(TOWNS)):
        configure(town)
        if a.cmd in ("prep", "all"):
            boundary(town)
            PAZ.prep()
        if a.cmd in ("detect", "all"):
            detect(town, a.workers)
        if a.cmd in ("finalize", "all"):
            finalize(town)
