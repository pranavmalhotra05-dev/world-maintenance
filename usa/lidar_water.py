"""Water holes in USGS 3DEP airborne LiDAR = swimming pools, City of Scottsdale AZ (independent of the NAIP pool scan).

  python usa/lidar_water.py prep            boundary, Overture footprints, EPT hierarchy, work units
  python usa/lidar_water.py fetch [--n N]   per EPT work unit: every laser point -> 0.5 m UTM rasters (resumable)
  python usa/lidar_water.py detect          per 1 km UTM tile: hole candidates + newest NAIP check -> json (resumable)
  python usa/lidar_water.py index           index.json (+ NAIP-lane agreement if that lane's output exists)
  python usa/lidar_water.py render TX_TY    local overview PNG for accuracy checks

Physics: the 1064 nm laser is absorbed / mirrored away by still water, so a pool is a patch with no returns.
Data (green only): USGS 3DEP EPT AZ_MaricopaPinal_1_2020 (public domain), USDA NAIP via Planetary Computer (public
domain), Overture buildings (ODbL / CDLA), TIGER 2024 Places (public domain). Method + limits: usa/research/lidar_water.md
"""
import argparse
import io
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import EPT_BASE, ROOT, get  # noqa: E402

PROJECT = "AZ_MaricopaPinal_1_2020"
EPT = f"{EPT_BASE}/{PROJECT}"
CACHE = ROOT / "usa" / "_cache" / "lidar_water"
UNITS = CACHE / "units"
ANC = CACHE / "anc"
TILES = CACHE / "tiles"
AC = CACHE                    # per-area cache (boundary, units.json, hierarchy, buildings); CACHE/units, anc, tiles are shared
AREA = "scottsdale"
FETCHER = ""
OUT = ROOT / "web" / "app" / "data" / "pools_area" / "scottsdale_lidar"
NAIP_LANE = ROOT / "web" / "app" / "data" / "pools_area" / "scottsdale"
GEOID = "0465000"
UTM = 32612
R = 0.5                       # raster cell, metres
UNIT_DEPTH = 8                # EPT depth of a work unit (~620 m on the ground at 33.6 N)
MARGIN = 40.0                 # detection margin around a 1 km tile, metres
MIN_M2, POOL_MAX, COMM_MAX = 8.0, 150.0, 1500.0
NOISE = (7, 18)
PROJECT_YEAR = 2021           # collection year of PROJECT (MaricopaPinal_1_2020 was flown in 2021, USGS WESM)
DENS_MIN = 5.0                # points/m2 a hole's surroundings must reach (scaled down for 1 m cells on sparser surveys)
ACA = None                    # area-level cache (boundary, places, Overture) when an area has several LiDAR parts

# Arizona urban areas beyond the Phoenix metro: slug -> 2020 Census Urban Area GEOIDs (TIGERweb ACS2024 layer 88),
# clipped to Arizona. Each area is split into parts, one per 3DEP project; every 1 km tile is scanned with one project.
AZ_AREAS = {
    "tucson": ["88732", "35245", "77158", "89910", "20247", "54295"],
    "yuma": ["98020", "79120", "82981", "16830"],
    "prescott": ["72112", "72122", "16561"],
    "flagstaff": ["29818", "60663"],
    "lake_havasu": ["46747"],
    "bullhead": ["11431"],
    "sierra_vista": ["81901"],
    "phoenix_fringe": ["14401", "54477", "33960", "11134", "11139", "33742", "30073", "29980", "19882", "03088", "68499"],
    "verde_valley": ["20595", "13170"],
    "kingman": ["45127"],
    "payson": ["68158"],
    "white_mountains": ["69562", "81712", "38060", "82684"],
    "nogales": ["63325"],
    "safford": ["77095"],
    "douglas_bisbee": ["24499", "07813"],
    "parker_quartzsite": ["67645", "72937"],
    "wickenburg": ["95158"],
    "globe": ["33679"],
    "winslow": ["96616"],
    "benson": ["06949"],
    "sedona": ["80470", "90640"],                 # Sedona + Village of Oak Creek: 2023 LAZ (AZ_NorthCentral_4_B23) only
    "rio_verde": ["75092"],                       # 2023 LAZ (AZ_NorthCentral_2_B23) only
    "page": ["66808"],                            # 2023 LAZ (AZ_NorthEast_4_D23), ~80% of the area
}
AZ_NAMES = {"tucson": "Tucson", "yuma": "Yuma", "prescott": "Prescott", "flagstaff": "Flagstaff", "lake_havasu": "Lake Havasu City",
            "bullhead": "Bullhead City", "sierra_vista": "Sierra Vista", "phoenix_fringe": "Phoenix-metro fringe towns",
            "verde_valley": "Verde Valley", "kingman": "Kingman", "payson": "Payson", "white_mountains": "White Mountains",
            "nogales": "Nogales", "safford": "Safford", "douglas_bisbee": "Douglas and Bisbee", "parker_quartzsite": "Parker and Quartzsite",
            "wickenburg": "Wickenburg", "globe": "Globe", "winslow": "Winslow", "benson": "Benson",
            "sedona": "Sedona and Village of Oak Creek", "rio_verde": "Rio Verde", "page": "Page"}
GOOD_DENSITY = 8.0            # points/m2 at which 0.5 m cells work; sparser surveys are gridded at 1 m
# National Map LAZ-only projects are served from rockyweb.usgs.gov, which (Nov 2026) answers scripted downloads with a
# browser challenge page; we do not work around that, so LAZ-only projects are listed but not used unless this is set.
ALLOW_LAZ = False


def aca():
    return ACA or AC


def project_year(name):
    """Collection year from a 3DEP project name: ..._2021 -> 2021, ..._D23 / _C23 -> 2023; LAS_2019 republishes count by survey year."""
    import re
    m = re.findall(r"_[A-Z](\d\d)$", name)
    if m:
        return 2000 + int(m[0])
    ys = [int(y) for y in re.findall(r"(20\d\d)", name)]
    if "LAS_" in name and len(ys) > 1:
        return ys[-2]
    return ys[-1] if ys else None


def set_project(name, density=None):
    """Point the fetch/detect code at one 3DEP EPT project; sparse surveys use 1 m cells."""
    global PROJECT, EPT, PROJECT_YEAR, R, DENS_MIN
    PROJECT, EPT = name, f"{EPT_BASE}/{name}"
    PROJECT_YEAR = 2021 if name == "AZ_MaricopaPinal_1_2020" else project_year(name)
    if density is not None and density < GOOD_DENSITY:
        R, DENS_MIN = 1.0, 1.5
    else:
        R, DENS_MIN = 0.5, 5.0


def az_parts(slug):
    return json.load(open(CACHE / slug / "parts.json"))["parts"]


def use_part(slug, part):
    """Select one LiDAR part of an Arizona area: its cache dir, project and cell size."""
    global AREA, AC, ACA, OUT, UNITS, ANC, UNIT_DEPTH
    UNIT_DEPTH = part.get("unit_depth", 8)          # EPT depth giving <= ~700 m work units for this project's cube
    AREA, ACA = slug, CACHE / slug
    AC = ACA / part["project"]
    UNITS, ANC = AC / "units", AC / "anc"          # unit rasters are per project (unit ids differ between projects)
    OUT = ROOT / "web" / "app" / "data" / "pools_area" / f"{slug}_lidar"
    set_project(part["project"], part.get("density"))


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    with open(AC / "run.log", "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().strftime('%H:%M:%S')} {msg}\n")


def tf(a, b):
    from pyproj import Transformer
    return Transformer.from_crs(a, b, always_xy=True)


# ---------------------------------------------------------------- prep
def _q(con, rel, W, S, E, N):
    return con.execute(f"""SELECT ST_AsWKB(geometry) FROM read_parquet('s3://overturemaps-us-west-2/release/{rel}/theme=buildings/type=building/*', hive_partitioning=1)
        WHERE bbox.xmin > {W - .005} AND bbox.xmax < {E + .005} AND bbox.ymin > {S - .005} AND bbox.ymax < {N + .005}""").fetchall()


def prep():
    import duckdb
    from shapely import wkb
    from shapely.geometry import box, shape
    from shapely.ops import transform
    CACHE.mkdir(parents=True, exist_ok=True)
    bf = CACHE / "boundary.geojson"
    if not bf.exists():
        r = get("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer/28/query",
                params={"where": f"GEOID='{GEOID}'", "outFields": "GEOID,NAME", "outSR": 4326, "f": "geojson"}, timeout=120)
        bf.write_text(r.text)
    g = shape(json.load(open(bf))["features"][0]["geometry"])
    W, S, E, N = g.bounds
    log("boundary", g.bounds)
    # Overture footprints (one query, cached)
    of = AC / "buildings.npz"
    if not of.exists():
        from usa.build_block import overture_release
        rel = overture_release()
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2'; SET http_retries=10; SET http_retry_wait_ms=2000; SET threads=4;")
        t0 = time.time()
        for attempt in range(4):
            try:
                rows = _q(con, rel, W, S, E, N)
                break
            except Exception as e:  # noqa: BLE001
                log(f"Overture query failed ({str(e)[:120]}), retry"); time.sleep(20)
        else:
            raise SystemExit("Overture query failed")
        log(f"Overture release {rel}: {len(rows)} footprints in {time.time() - t0:.0f}s")
        np.savez_compressed(of, wkb=np.array([bytes(r[0]) for r in rows], dtype=object), release=rel)
    z = np.load(of, allow_pickle=True)
    to_utm = tf(4326, UTM)
    cents = []
    for b in z["wkb"]:
        p = wkb.loads(b).representative_point()
        cents.append(p.coords[0])
    cents = np.array(cents)
    ce, cn = to_utm.transform(cents[:, 0], cents[:, 1])
    # EPT hierarchy inside the Scottsdale box (EPSG:3857)
    info = get(f"{EPT}/ept.json", timeout=60).json()
    root = info["bounds"]
    to_m = tf(4326, 3857)
    gm = transform(lambda x, y, z=None: to_m.transform(x, y), g)
    hf = AC / "hierarchy.json"
    if not hf.exists():
        t0 = time.time()
        found, sub = hier_walk(root, gm.bounds, "0-0-0-0", stop_depth=UNIT_DEPTH + 1)
        json.dump({"root": root, "nodes": found, "sub": sub}, open(hf, "w"))
        log(f"coarse hierarchy: {len(found)} nodes, {len(sub)} sub-hierarchy files deferred, {time.time() - t0:.0f}s")
    hj = json.load(open(hf)); H = hj["nodes"]
    # work units = EPT nodes at UNIT_DEPTH (x, y) that touch the city and hold >= 1 Overture building
    s = 2 ** UNIT_DEPTH; w = (root[3] - root[0]) / s; h = (root[4] - root[1]) / s
    cx, cy = to_m.transform(cents[:, 0], cents[:, 1])
    bx_, by_ = np.floor((cx - root[0]) / w).astype(int), np.floor((cy - root[1]) / h).astype(int)
    has_b = set(zip(bx_.tolist(), by_.tolist()))
    pts = {}
    for k, n in list(H.items()) + [(k, 1) for k in hj["sub"]]:
        d, x, y, _ = map(int, k.split("-"))
        if d >= UNIT_DEPTH:
            u = (x >> (d - UNIT_DEPTH), y >> (d - UNIT_DEPTH))
            pts[u] = pts.get(u, 0) + n
    units = []
    for (x, y), n in pts.items():
        ub = box(root[0] + x * w, root[1] + y * h, root[0] + (x + 1) * w, root[1] + (y + 1) * h)
        if not ub.intersects(gm):
            continue
        units.append({"x": x, "y": y, "points": n, "buildings": (x, y) in has_b, "bbox3857": list(ub.bounds)})
    units.sort(key=lambda u: (u["y"], u["x"]))
    keep = [u for u in units if u["buildings"]]
    json.dump({"depth": UNIT_DEPTH, "units": units}, open(AC / "units.json", "w"))
    log(f"units touching city: {len(units)}, with buildings: {len(keep)}, points {sum(u['points'] for u in keep) / 1e9:.2f} G")


METRO_UA = "Phoenix--Mesa--Scottsdale, AZ"


def tiger_query(layer, where=None, bbox=None):
    params = {"outFields": "GEOID,NAME", "outSR": 4326, "f": "geojson", "returnGeometry": "true", "where": where or "1=1"}
    if bbox:
        params.update(geometry=",".join(map(str, bbox)), geometryType="esriGeometryEnvelope", inSR=4326,
                      spatialRel="esriSpatialRelIntersects")
    feats, off = [], 0
    while True:
        params["resultOffset"] = off
        r = get(f"https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer/{layer}/query", params=params, timeout=300)
        js = r.json()
        fs = js.get("features", [])
        feats += fs
        if not fs or not (js.get("exceededTransferLimit") or (js.get("properties") or {}).get("exceededTransferLimit")):
            break
        off += len(fs)
    return {"type": "FeatureCollection", "features": feats}


def prep_metro():
    """Phoenix metro: TIGER Urban Area (ACS2024 vintage, 2020 UA) clipped to the 3DEP project, places, Overture, hierarchy, units."""
    import duckdb
    from shapely import wkb
    from shapely.geometry import box, shape, mapping
    from shapely.ops import transform, unary_union
    AC.mkdir(parents=True, exist_ok=True)
    bf = AC / "boundary.geojson"
    if not bf.exists():
        # Census 2020 splits the metro: Phoenix--Mesa--Scottsdale (69184) + Phoenix West--Goodyear--Avondale (69192)
        fc = tiger_query(88, where="GEOID IN ('69184','69192')")
        ua = unary_union([shape(f["geometry"]) for f in fc["features"]])
        ept = json.load(open(ROOT / "data" / "national" / "ept_boundaries.geojson"))
        pg = [shape(f["geometry"]) for f in ept["features"] if f["properties"]["name"] == PROJECT][0]
        clip = ua.intersection(pg)
        pr = {"NAME": " + ".join(sorted({f["properties"]["NAME"] for f in fc["features"]})),
              "GEOID": ",".join(sorted({f["properties"]["GEOID"] for f in fc["features"]}))}
        log(f"metro: UA {pr.get('NAME')} GEOID {pr.get('GEOID')}; share inside {PROJECT}: {clip.area / ua.area:.3f}")
        json.dump({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {
            "NAME": pr.get("NAME"), "GEOID": pr.get("GEOID"), "ua_share_in_lidar": round(clip.area / ua.area, 4)},
            "geometry": mapping(clip)}]}, open(bf, "w"))
    g = shape(json.load(open(bf))["features"][0]["geometry"])
    W, S, E, N = g.bounds
    pf = AC / "places.geojson"
    if not pf.exists():
        inc = tiger_query(28, bbox=(W, S, E, N)); cdp = tiger_query(30, bbox=(W, S, E, N))
        for f in inc["features"]:
            f["properties"]["kind"] = "incorporated"
        for f in cdp["features"]:
            f["properties"]["kind"] = "cdp"
        json.dump({"type": "FeatureCollection", "features": inc["features"] + cdp["features"]}, open(pf, "w"))
        log(f"metro: {len(inc['features'])} incorporated places, {len(cdp['features'])} CDPs")
    of = AC / "buildings.npz"
    if not of.exists():
        from usa.build_block import overture_release
        rel = overture_release()
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2'; SET http_retries=10; SET http_retry_wait_ms=2000; SET threads=4;")
        t0 = time.time()
        rows = None
        for attempt in range(4):
            try:
                rows = _q(con, rel, W, S, E, N)
                break
            except Exception as e:  # noqa: BLE001
                log(f"Overture query failed ({str(e)[:120]}), retry"); time.sleep(30)
        if rows is None:
            raise SystemExit("Overture query failed")
        log(f"metro: Overture {rel}: {len(rows)} footprints in {time.time() - t0:.0f}s")
        np.savez(of, wkb=np.array([bytes(r[0]) for r in rows], dtype=object), release=rel)
    hf = AC / "hierarchy.json"
    to_m = tf(4326, 3857)
    gm = transform(lambda x, y, z=None: to_m.transform(x, y), g)
    root = get(f"{EPT}/ept.json", timeout=60).json()["bounds"]
    if not hf.exists():
        t0 = time.time()
        found, sub = hier_walk(root, gm.bounds, "0-0-0-0", stop_depth=UNIT_DEPTH + 1)
        json.dump({"root": root, "nodes": found, "sub": sub}, open(hf, "w"))
        log(f"metro coarse hierarchy: {len(found)} nodes, {len(sub)} sub-hierarchy files deferred, {time.time() - t0:.0f}s")
    hj = json.load(open(hf)); H = hj["nodes"]
    z = np.load(of, allow_pickle=True)
    cents = np.array([wkb.loads(b).representative_point().coords[0] for b in z["wkb"]])
    s_ = 2 ** UNIT_DEPTH; w = (root[3] - root[0]) / s_; h = (root[4] - root[1]) / s_
    cx, cy = to_m.transform(cents[:, 0], cents[:, 1])
    has_b = set(zip(np.floor((np.asarray(cx) - root[0]) / w).astype(int).tolist(), np.floor((np.asarray(cy) - root[1]) / h).astype(int).tolist()))
    pts = {}
    for k, n in list(H.items()) + [(k, 1) for k in hj["sub"]]:
        d, x, y, _ = map(int, k.split("-"))
        if d >= UNIT_DEPTH:
            u = (x >> (d - UNIT_DEPTH), y >> (d - UNIT_DEPTH))
            pts[u] = pts.get(u, 0) + n
    units = []
    for (x, y), n in pts.items():
        ub = box(root[0] + x * w, root[1] + y * h, root[0] + (x + 1) * w, root[1] + (y + 1) * h)
        if ub.intersects(gm):
            units.append({"x": x, "y": y, "points": n, "buildings": (x, y) in has_b, "bbox3857": list(ub.bounds)})
    units.sort(key=lambda u: (u["y"], u["x"]))
    json.dump({"depth": UNIT_DEPTH, "units": units}, open(AC / "units.json", "w"))
    tiles, _ = city_tiles()
    tb = tile_building_counts()
    log(f"metro prep done: {len(units)} units ({sum(u['buildings'] for u in units)} with buildings), "
        f"{len([t for t in tiles if t in tb])} tiles with buildings of {len(tiles)}")


def tnm_products(bbox):
    """USGS National Map LiDAR point-cloud tiles (LAZ, public domain) intersecting bbox (lon/lat)."""
    out, off = [], 0
    while True:
        d = None
        for t in range(5):
            try:
                d = get("https://tnmaccess.nationalmap.gov/api/v1/products", params={"datasets": "Lidar Point Cloud (LPC)",
                        "bbox": ",".join(f"{v:.5f}" for v in bbox), "max": 500, "offset": off, "outputFormat": "JSON"}, timeout=180).json()
                break
            except Exception:  # noqa: BLE001
                time.sleep(10 * (t + 1))
        if d is None:
            raise SystemExit("TNM products query failed")
        it = d.get("items", [])
        out += it
        off += len(it)
        if not it or off >= d.get("total", 0):
            return out


def laz_project_density(url):
    """Median points/m2 of a National Map LAZ project, from its virtual point cloud index (.vpc, STAC items with
    pc:count and the tile footprint) on the USGS public S3 bucket prd-tnm."""
    import re
    from shapely.geometry import shape
    from shapely.ops import transform
    m = re.search(r"/Projects/([^/]+)/(?:([^/]+)/)?LAZ/", url)
    proj, sub = m.group(1), m.group(2) or m.group(1)
    eq = tf(4326, 6933)
    for pj in dict.fromkeys([proj, re.sub(r"_20\d\d_", "_", proj)]):
        v = f"https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/LPC/Projects/{pj}/{sub}/{sub}.vpc" if m.group(2) else             f"https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/LPC/Projects/{pj}/{sub}.vpc"
        try:
            r = get(v, timeout=300)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200:
            continue
        ds = []
        for f in r.json().get("features", []):
            n = (f.get("properties") or {}).get("pc:count")
            if n and f.get("geometry"):
                g = shape({"type": f["geometry"]["type"], "coordinates": [[c[:2] for c in ring] for ring in f["geometry"]["coordinates"]]})
                a = transform(eq.transform, g).area
                if a > 1000:
                    ds.append(n / a)
        if ds:
            return float(np.median(ds))
    return None


def prep_az(slug):
    """An Arizona urban area: Census UA boundary (clipped to AZ), places, Overture, and one part per 3DEP project.
    Projects are ranked newest first (then by share of the area); each 1 km tile goes to the newest project that covers
    at least half of its in-area land, else to the project covering most of it. Projects in the AWS EPT bucket are read
    as EPT; projects published only as LAZ tiles on the USGS National Map are read tile by tile."""
    import duckdb
    import re
    from shapely import wkb
    from shapely.geometry import box, shape, mapping
    from shapely.ops import transform, unary_union
    global ACA, AC
    ACA = AC = CACHE / slug
    ACA.mkdir(parents=True, exist_ok=True)
    bf = ACA / "boundary.geojson"
    if not bf.exists():
        ids = AZ_AREAS[slug]
        fc = tiger_query(88, where="GEOID IN (" + ",".join(f"'{g}'" for g in ids) + ")")
        az = shape(tiger_query(80, where="NAME='Arizona'")["features"][0]["geometry"])
        ua = unary_union([shape(f["geometry"]).buffer(0) for f in fc["features"]])
        g = ua.intersection(az.buffer(0))
        json.dump({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {
            "NAME": " + ".join(sorted(f["properties"]["NAME"] for f in fc["features"])), "GEOID": ",".join(ids),
            "slug": slug, "clipped_to": "Arizona (TIGER States)"}, "geometry": mapping(g)}]}, open(bf, "w"))
        log(f"{slug}: {len(fc['features'])} urban areas, {g.area * 111 * 111 * 0.85:.0f} km2 in AZ")
    g = shape(json.load(open(bf))["features"][0]["geometry"])
    W, S, E, N = g.bounds
    pf = ACA / "places.geojson"
    if not pf.exists():
        inc = tiger_query(28, bbox=(W, S, E, N)); cdp = tiger_query(30, bbox=(W, S, E, N))
        for f in inc["features"]:
            f["properties"]["kind"] = "incorporated"
        for f in cdp["features"]:
            f["properties"]["kind"] = "cdp"
        json.dump({"type": "FeatureCollection", "features": inc["features"] + cdp["features"]}, open(pf, "w"))
    of = ACA / "buildings.npz"
    if not of.exists():
        from usa.build_block import overture_release
        rel = overture_release()
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2'; SET http_retries=10; SET http_retry_wait_ms=2000; SET threads=4;")
        rows = None
        for attempt in range(4):
            try:
                rows = _q(con, rel, W, S, E, N); break
            except Exception as e:  # noqa: BLE001
                log(f"Overture query failed ({str(e)[:120]}), retry"); time.sleep(30)
        if rows is None:
            raise SystemExit("Overture query failed")
        log(f"{slug}: Overture {rel}: {len(rows)} footprints")
        np.savez(of, wkb=np.array([bytes(r[0]) for r in rows], dtype=object), release=rel)
    split_buildings()
    tb = tile_building_counts()
    to_utm = tf(4326, UTM)
    gu = transform(lambda a, b, z=None: to_utm.transform(a, b), g)
    tiles = [t for t in city_tiles()[0] if t in tb]
    # candidate projects: EPT bucket + National Map LAZ-only projects
    from pyproj import Transformer
    eq = Transformer.from_crs(4326, 6933, always_xy=True)
    cands = []
    ept_names = set()
    for f in json.load(open(ROOT / "data" / "national" / "ept_boundaries.geojson"))["features"]:
        n = f["properties"]["name"]; ept_names.add(n)
        pg = shape(f["geometry"]).buffer(0)
        if not pg.intersects(g):
            continue
        share = pg.intersection(g).area / g.area
        if share < 0.005:
            continue
        dens = f["properties"]["count"] / max(transform(eq.transform, pg).area, 1)
        cands.append({"project": n, "source": "ept", "year": project_year(n), "share": round(share, 4), "density": round(dens, 1),
                      "poly": transform(lambda a, b, z=None: to_utm.transform(a, b), pg.intersection(g))})
    lz = {}
    for i in (tnm_products((W, S, E, N)) if ALLOW_LAZ else []):
        m = re.search(r"/Projects/([^/]+)/(?:([^/]+)/)?LAZ/", i.get("downloadURL", ""))
        bb = i.get("boundingBox") or {}
        if not m or not bb or not i["downloadURL"].lower().endswith((".laz", ".la")):
            continue
        sub = m.group(2) or m.group(1)
        if sub in ept_names:
            continue
        b = box(bb["minX"], bb["minY"], bb["maxX"], bb["maxY"])
        if b.intersects(g):
            lz.setdefault(sub, []).append({"url": i["downloadURL"], "bbox": [bb["minX"], bb["minY"], bb["maxX"], bb["maxY"]],
                                           "size": i.get("sizeInBytes")})
    for sub, ts in lz.items():
        cov = unary_union([box(*t["bbox"]) for t in ts]).intersection(g)
        share = cov.area / g.area
        if share < 0.005:
            continue
        try:
            dens = laz_project_density(ts[0]["url"])
        except Exception:  # noqa: BLE001
            dens = None
        cands.append({"project": sub, "source": "laz", "year": project_year(sub), "share": round(share, 4),
                      "density": None if dens is None else round(dens, 1), "laz": ts,
                      "poly": transform(lambda a, b, z=None: to_utm.transform(a, b), cov)})
    cands.sort(key=lambda c: (-(c["year"] or 0), -c["share"]))
    log(f"{slug}: candidate projects " + "; ".join(f"{c['project']} ({c['source']}, {c['year']}, share {c['share']}, {c['density']} pts/m2)" for c in cands))
    assign = {}
    for t in tiles:
        land = box(t[0] * 1000, t[1] * 1000, t[0] * 1000 + 1000, t[1] * 1000 + 1000).intersection(gu)
        if land.is_empty:
            continue
        best, bov = None, 0.0
        for c in cands:
            ov = c["poly"].intersection(land).area / land.area
            if ov >= 0.5:
                best = c; break
            if ov > bov:
                best, bov = c, ov
        if best is not None and (best["poly"].intersection(land).area / land.area) > 0.02:
            assign.setdefault(best["project"], []).append(t)
    to_m = tf(UTM, 3857)
    parts = []
    for c in cands:
        ts = assign.get(c["project"])
        if not ts:
            continue
        pdir = ACA / c["project"]; pdir.mkdir(exist_ok=True)
        json.dump([f"{a}_{b}" for a, b in ts], open(pdir / "tiles.json", "w"))
        tu = unary_union([box(a * 1000 - MARGIN, b * 1000 - MARGIN, a * 1000 + 1000 + MARGIN, b * 1000 + 1000 + MARGIN) for a, b in ts])
        tm = transform(lambda a, b, z=None: to_m.transform(a, b), tu)
        part = {k: v for k, v in c.items() if k not in ("poly", "laz")}
        part["tiles"] = len(ts)
        parts.append(part)
        if (pdir / "units.json").exists():
            if c["source"] == "ept":
                part["unit_depth"] = json.load(open(pdir / "units.json")).get("depth", 8)
            continue
        bld = np.load(of, allow_pickle=True)["wkb"]
        cents = np.array([wkb.loads(b).representative_point().coords[0] for b in bld])
        to3857 = tf(4326, 3857)
        bx, by = to3857.transform(cents[:, 0], cents[:, 1])
        bx, by = np.asarray(bx), np.asarray(by)
        if c["source"] == "ept":
            global UNIT_DEPTH
            set_project(c["project"], c["density"])
            root = get(f"{EPT}/ept.json", timeout=60).json()["bounds"]
            # a work unit must stay small (~600 m) whatever the size of the project's EPT cube: big cubes need deeper units,
            # else one unit holds tens of millions of points and a cloud runner runs out of memory
            UNIT_DEPTH = 8
            while (root[3] - root[0]) / 2 ** UNIT_DEPTH * math.cos(math.radians((S + N) / 2)) > 700:
                UNIT_DEPTH += 1
            part["unit_depth"] = UNIT_DEPTH
            found, sub = hier_walk(root, tm.bounds, "0-0-0-0", stop_depth=UNIT_DEPTH + 1)
            json.dump({"root": root, "nodes": found, "sub": sub}, open(pdir / "hierarchy.json", "w"))
            s_ = 2 ** UNIT_DEPTH; w = (root[3] - root[0]) / s_; h = (root[4] - root[1]) / s_
            has_b = set(zip(np.floor((bx - root[0]) / w).astype(int).tolist(), np.floor((by - root[1]) / h).astype(int).tolist()))
            pts = {}
            for k, n in list(found.items()) + [(k, 1) for k in sub]:
                d, x, y, _ = map(int, k.split("-"))
                if d >= UNIT_DEPTH:
                    u = (x >> (d - UNIT_DEPTH), y >> (d - UNIT_DEPTH))
                    pts[u] = pts.get(u, 0) + n
            units = []
            for (x, y), n in pts.items():
                ub = box(root[0] + x * w, root[1] + y * h, root[0] + (x + 1) * w, root[1] + (y + 1) * h)
                if ub.intersects(tm):
                    units.append({"x": x, "y": y, "points": n, "buildings": (x, y) in has_b, "bbox3857": list(ub.bounds)})
        else:
            from shapely import STRtree
            from shapely.geometry import Point
            units = []
            for k, t in enumerate(c["laz"]):
                xs, ys = to3857.transform([t["bbox"][0], t["bbox"][2]], [t["bbox"][1], t["bbox"][3]])
                ub = box(min(xs), min(ys), max(xs), max(ys))
                if not ub.intersects(tm):
                    continue
                inb = bool(((bx >= ub.bounds[0]) & (bx < ub.bounds[2]) & (by >= ub.bounds[1]) & (by < ub.bounds[3])).any())
                units.append({"x": k, "y": 0, "url": t["url"], "size": t["size"], "buildings": inb, "bbox3857": list(ub.bounds)})
        units.sort(key=lambda u: (u["y"], u["x"]))
        json.dump({"depth": UNIT_DEPTH, "source": c["source"], "project": c["project"], "units": units}, open(pdir / "units.json", "w"))
        log(f"{slug}/{c['project']}: {len(ts)} tiles, {len(units)} units ({sum(u['buildings'] for u in units)} with buildings)")
    nocov = [f"{a}_{b}" for a, b in tiles if not any(f"{a}_{b}" in json.load(open(ACA / p["project"] / "tiles.json")) for p in parts)]
    json.dump({"slug": slug, "made": time.strftime("%Y-%m-%d %H:%M"), "parts": parts, "tiles_with_buildings": len(tiles),
               "tiles_without_lidar": nocov}, open(ACA / "parts.json", "w"), indent=1)
    log(f"{slug}: {len(tiles)} tiles with buildings, {len(parts)} parts, {len(nocov)} tiles without LiDAR")


_PLACES = None


def place_of(lon, lat):
    """Census place (incorporated first, then CDP) containing the point; None outside all places."""
    global _PLACES
    from shapely.geometry import shape, Point
    from shapely import STRtree
    if _PLACES is None:
        pf = aca() / "places.geojson"
        if not pf.exists():
            _PLACES = (None, [], [])
        else:
            fs = json.load(open(pf))["features"]
            fs.sort(key=lambda f: f["properties"].get("kind") != "incorporated")
            gs = [shape(f["geometry"]) for f in fs]
            _PLACES = (STRtree(gs), gs, [f["properties"] for f in fs])
    tree, gs, props = _PLACES
    if tree is None:
        return None
    pt = Point(lon, lat)
    hits = sorted(int(j) for j in tree.query(pt) if gs[j].contains(pt))
    if not hits:
        return None
    nm = props[hits[0]]["NAME"]
    for suf in (" city", " town", " CDP"):
        if nm.endswith(suf):
            nm = nm[: -len(suf)]
    return nm


def hier_walk(root, bx, start, stop_depth=None, threads=12):
    """Parallel EPT hierarchy walk inside box bx (3857). Nodes with count; with stop_depth, sub-hierarchy files whose
    root is deeper than stop_depth are returned unfetched (fetched later per work unit)."""
    found, sub, todo = {}, [], list(start) if isinstance(start, (list, tuple)) else [start]
    with ThreadPoolExecutor(threads) as ex:
        while todo:
            res = list(ex.map(lambda k0: (k0, _get(f"{EPT}/ept-hierarchy/{k0}.json", timeout=60).json()), todo))
            todo = []
            for k0, js in res:
                for k, n in js.items():
                    d, x, y, _ = map(int, k.split("-"))
                    s = 2 ** d; w = (root[3] - root[0]) / s; h = (root[4] - root[1]) / s
                    if root[0] + (x + 1) * w < bx[0] or root[0] + x * w > bx[2] or root[1] + (y + 1) * h < bx[1] or root[1] + y * h > bx[3]:
                        continue
                    if n == -1:
                        if k != k0:
                            (sub if stop_depth is not None and d > stop_depth else todo).append(k)
                    elif n > 0:
                        found[k] = n
    return found, sub


# ---------------------------------------------------------------- fetch: points -> rasters
_SESS = None


def _get(url, tries=4, timeout=300):
    global _SESS
    import requests
    if _SESS is None:
        _SESS = requests.Session()
        ad = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=64)
        _SESS.mount("https://", ad)
    for i in range(tries):
        try:
            r = _SESS.get(url, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504):
                raise RuntimeError(f"{r.status_code} {url}")
            r.raise_for_status()
            return r
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def read_node(key, box3857=None):
    import laspy
    b = _get(f"{EPT}/ept-data/{key}.laz").content
    las = laspy.read(io.BytesIO(b))
    x, y = np.asarray(las.x), np.asarray(las.y)
    m = slice(None) if box3857 is None else (x >= box3857[0]) & (x < box3857[2]) & (y >= box3857[1]) & (y < box3857[3])
    return len(b), {"x": x[m], "y": y[m], "z": np.asarray(las.z)[m].astype(np.float32),
                    "c": np.asarray(las.classification)[m].astype(np.uint8), "i": np.asarray(las.intensity)[m].astype(np.uint16)}


def ancestor(key):
    f = ANC / f"{key}.npz"
    if f.exists():
        z = np.load(f)
        return 0, {k: z[k] for k in z.files}
    nb, d = read_node(key)
    tmp = ANC / f"{key}.tmp.npz"
    np.savez(tmp, **d)
    tmp.replace(f)
    return nb, d


def grid_origin():
    """Global UTM grid origin (lower-left), multiple of 1 km, from the city box."""
    from shapely.geometry import shape
    g = shape(json.load(open(CACHE / "boundary.geojson"))["features"][0]["geometry"])
    to_utm = tf(4326, UTM)
    W, S, E, N = g.bounds
    xs, ys = to_utm.transform([W, W, E, E], [S, N, S, N])
    return math.floor(min(xs) / 1000 - 1) * 1000.0, math.floor(min(ys) / 1000 - 1) * 1000.0


def read_laz(url):
    """One National Map LAZ tile (every point) -> EPSG:3857 x/y, z in metres, class, intensity."""
    import laspy
    from pyproj import CRS
    b = None
    for i in range(10):                    # rockyweb.usgs.gov answers 429 when busy: back off up to ~10 min in total
        try:
            b = _get(url, tries=1, timeout=900).content
            break
        except Exception:  # noqa: BLE001
            if i == 9:
                raise
            time.sleep(min(15 * 2 ** i, 120))
    las = laspy.read(io.BytesIO(b))
    crs = las.header.parse_crs()
    if crs is None:
        raise RuntimeError(f"no CRS in {url}")
    hz = crs.sub_crs_list[0] if crs.is_compound else crs
    x, y = tf(hz, 3857).transform(np.asarray(las.x), np.asarray(las.y))
    z = np.asarray(las.z, dtype=np.float64)
    vu = None
    if crs.is_compound and len(crs.sub_crs_list) > 1:
        vu = (crs.sub_crs_list[1].axis_info[0].unit_name or "").lower()
    elif hz.axis_info:
        vu = (hz.axis_info[0].unit_name or "").lower()   # no vertical CRS: assume the horizontal unit
    if vu and "foot" in vu:
        z = z * (0.3048006096 if "us" in vu else 0.3048)
    return len(b), {"x": np.asarray(x), "y": np.asarray(y), "z": z.astype(np.float32),
                    "c": np.asarray(las.classification).astype(np.uint8), "i": np.asarray(las.intensity).astype(np.uint16)}


def fetch_unit(u, H, root, E0, N0, to_utm, pool):
    x, y = u["x"], u["y"]
    if u.get("url"):                                  # National Map LAZ tile instead of EPT nodes
        keys, anc, res = [u["url"]], [], [read_laz(u["url"])]
        return _grid_unit(u, res, keys, anc, E0, N0, to_utm, time.time())
    keys, anc = list(H["by_unit"].get((x, y), [])), []
    bbu = u["bbox3857"]
    subs = H["sub_by_unit"].get((x, y), [])
    if subs:
        f2, _ = hier_walk(H["root"], (bbu[0] + 1e-3, bbu[1] + 1e-3, bbu[2] - 1e-3, bbu[3] - 1e-3), subs)
        keys += list(f2)
    for k, d, kx, ky in H["coarse"]:
        if (x >> (UNIT_DEPTH - d), y >> (UNIT_DEPTH - d)) == (kx, ky):
            anc.append(k)
    bb = u["bbox3857"]
    t0 = time.time()
    res = list(pool.map(lambda k: read_node(k), keys)) + list(pool.map(ancestor, anc))
    return _grid_unit(u, res, keys, anc, E0, N0, to_utm, t0)


def _grid_unit(u, res, keys, anc, E0, N0, to_utm, t0):
    x, y = u["x"], u["y"]
    bb = u["bbox3857"]
    nbytes = sum(r[0] for r in res)
    parts = []
    for _, d in res:
        m = (d["x"] >= bb[0]) & (d["x"] < bb[2]) & (d["y"] >= bb[1]) & (d["y"] < bb[3])
        parts.append({k: v[m] for k, v in d.items()})
    P = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    t1 = time.time()
    e, n = to_utm.transform(P["x"], P["y"])
    ix = np.floor((e - E0) / R).astype(np.int64); iy = np.floor((n - N0) / R).astype(np.int64)
    i0, j0 = int(ix.min()), int(iy.min())
    nx, ny = int(ix.max()) - i0 + 1, int(iy.max()) - j0 + 1
    lin = (iy - j0) * nx + (ix - i0)
    c = P["c"]
    valid = ~np.isin(c, NOISE)
    sz = nx * ny
    cnt = np.bincount(lin[valid], minlength=sz)
    noise = np.bincount(lin[~valid], minlength=sz)
    c9 = np.bincount(lin[c == 9], minlength=sz)
    gnd = np.bincount(lin[c == 2], minlength=sz)
    isum = np.bincount(lin[valid], weights=P["i"][valid].astype(np.float64), minlength=sz)
    zmin = np.full(sz, np.inf, np.float32)
    np.minimum.at(zmin, lin[valid], P["z"][valid])
    gz = np.full(sz, np.inf, np.float32)
    g2 = c == 2
    np.minimum.at(gz, lin[g2], P["z"][g2])
    # footprint of the unit (3857 square) on the UTM grid: cells whose centre falls inside, so empty cells inside
    # the unit are distinguishable from cells outside it
    from shapely.geometry import box
    from shapely import contains_xy
    from shapely.ops import transform
    poly = transform(lambda a, b, z=None: to_utm.transform(a, b), box(*bb))
    jj, ii = np.mgrid[0:ny, 0:nx]
    inside = contains_xy(poly, E0 + (ii + i0 + .5) * R, N0 + (jj + j0 + .5) * R)
    out = UNITS / f"{x}_{y}.npz"
    sh = (ny, nx)
    np.savez_compressed(UNITS / f"{x}_{y}.tmp.npz", i0=i0, j0=j0, cnt=np.minimum(cnt, 65535).astype(np.uint16).reshape(sh),
                        noise=np.minimum(noise, 255).astype(np.uint8).reshape(sh), c9=np.minimum(c9, 255).astype(np.uint8).reshape(sh),
                        gnd=np.minimum(gnd, 255).astype(np.uint8).reshape(sh), isum=isum.astype(np.float32).reshape(sh),
                        zmin=zmin.reshape(sh), gz=gz.reshape(sh), inside=inside)
    (UNITS / f"{x}_{y}.tmp.npz").replace(out)
    cls = dict(zip(*[a.tolist() for a in np.unique(c, return_counts=True)]))
    return {"points": int(len(c)), "bytes": nbytes, "nodes": len(keys), "anc": len(anc), "classes": cls,
            "t_dl": round(t1 - t0, 1), "t_grid": round(time.time() - t1, 1), "area_m2": float(inside.sum() * R * R)}


def fetch(limit=None, threads=12, only=None, order=None):
    UNITS.mkdir(parents=True, exist_ok=True); ANC.mkdir(parents=True, exist_ok=True)
    U = json.load(open(AC / "units.json"))["units"]
    hj = json.load(open(AC / "hierarchy.json")) if (AC / "hierarchy.json").exists() else {"root": None, "sub": [], "nodes": {}}
    root = hj["root"]
    H = {"by_unit": {}, "coarse": [], "sub_by_unit": {}, "root": root}
    for k in hj["sub"]:
        d, kx, ky, _ = map(int, k.split("-"))
        H["sub_by_unit"].setdefault((kx >> (d - UNIT_DEPTH), ky >> (d - UNIT_DEPTH)), []).append(k)
    for k in hj["nodes"]:
        d, kx, ky, _ = map(int, k.split("-"))
        if d >= UNIT_DEPTH:
            H["by_unit"].setdefault((kx >> (d - UNIT_DEPTH), ky >> (d - UNIT_DEPTH)), []).append(k)
        else:
            H["coarse"].append((k, d, kx, ky))
    E0, N0 = grid_origin()
    to_utm = tf(3857, UTM)
    import os
    statf = AC / ("unit_stats.json" if not FETCHER else f"unit_stats_{FETCHER}.json")
    stats = json.load(open(statf)) if statf.exists() else {}
    todo = [u for u in U if u["buildings"] and not (UNITS / f"{u['x']}_{u['y']}.npz").exists()]
    if only:
        todo = [u for u in todo if f"{u['x']}_{u['y']}" in only]
    if order:
        pos = {f"{u['x']}_{u['y']}": n for n, u in enumerate(order)}
        todo.sort(key=lambda u: pos.get(f"{u['x']}_{u['y']}", 1e9))
    if limit:
        todo = todo[:limit]
    log(f"fetch: {len(todo)} units to do")
    t0 = time.time(); tb = 0; tp = 0
    with ThreadPoolExecutor(threads) as pool:
        import os
        lk = UNITS / ".locks"
        lk.mkdir(exist_ok=True)
        for n, u in enumerate(todo):
            key = f"{u['x']}_{u['y']}"
            if (UNITS / f"{key}.npz").exists():
                continue
            lf = lk / f"{key}.lock"
            try:
                if lf.exists() and time.time() - lf.stat().st_mtime > 1800:
                    lf.unlink()
                os.close(os.open(lf, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                continue                      # another fetcher has it
            try:
                st = fetch_unit(u, H, root, E0, N0, to_utm, pool)
            except Exception as e:  # noqa: BLE001
                log(f"  unit {key} failed: {str(e)[:200]}"); continue
            finally:
                try:
                    lf.unlink()
                except FileNotFoundError:
                    pass
            stats[f"{u['x']}_{u['y']}"] = st
            tb += st["bytes"]; tp += st["points"]
            el = time.time() - t0
            log(f"  unit {u['x']}_{u['y']} [{n + 1}/{len(todo)}] {st['points'] / 1e6:.1f} M pts {st['points'] / max(st['area_m2'], 1):.1f}/m2 "
                f"{st['bytes'] / 1e6:.0f} MB dl {st['t_dl']}s grid {st['t_grid']}s | total {tb / 1e9:.2f} GB {tb / 1e6 / max(el, 1e-3):.1f} MB/s")
            if n % 5 == 0:
                json.dump(stats, open(statf, "w"))
    json.dump(stats, open(statf, "w"))
    log(f"fetch done: {tp / 1e9:.2f} G points, {tb / 1e9:.2f} GB, {(time.time() - t0) / 60:.1f} min")


# ---------------------------------------------------------------- detect
def unit_index():
    """(x, y) -> (i0, j0, ny, nx) of every fetched unit raster."""
    f = CACHE / "unit_index.json"
    idx = json.load(open(f)) if f.exists() else {}
    for p in UNITS.glob("*_*.npz"):
        if p.name.endswith(".tmp.npz") or p.stem in idx:
            continue
        z = np.load(p)
        idx[p.stem] = [int(z["i0"]), int(z["j0"]), *z["cnt"].shape]
    json.dump(idx, open(f, "w"))
    return idx


def assemble(i0, j0, nx, ny, idx):
    L = {k: np.zeros((ny, nx), t) for k, t in (("cnt", np.int32), ("noise", np.int32), ("c9", np.int32), ("gnd", np.int32),
                                                   ("isum", np.float64), ("inside", bool))}
    L["zmin"] = np.full((ny, nx), np.inf, np.float32); L["gz"] = np.full((ny, nx), np.inf, np.float32)
    used = []
    for k, (a0, b0, h, w) in idx.items():
        xa, xb = max(i0, a0), min(i0 + nx, a0 + w); ya, yb = max(j0, b0), min(j0 + ny, b0 + h)
        if xa >= xb or ya >= yb:
            continue
        z = np.load(UNITS / f"{k}.npz")
        dst = (slice(ya - j0, yb - j0), slice(xa - i0, xb - i0)); src = (slice(ya - b0, yb - b0), slice(xa - a0, xb - a0))
        for f in ("cnt", "noise", "c9", "gnd", "isum"):
            L[f][dst] += z[f][src]
        L["inside"][dst] |= z["inside"][src]
        L["zmin"][dst] = np.minimum(L["zmin"][dst], z["zmin"][src]); L["gz"][dst] = np.minimum(L["gz"][dst], z["gz"][src])
        used.append(k)
    return L, used


def tile_units(tx, ty, units, _=None):
    """Units whose 3857 box touches the tile (+margin)."""
    to_3857 = tf(UTM, 3857)
    xs, ys = to_3857.transform([tx * 1000 - MARGIN, tx * 1000 + 1000 + MARGIN] * 2,
                               [ty * 1000 - MARGIN] * 2 + [ty * 1000 + 1000 + MARGIN] * 2)
    W, S, E, N = min(xs), min(ys), max(xs), max(ys)
    return [u for u in units if not (u["bbox3857"][2] < W or u["bbox3857"][0] > E or u["bbox3857"][3] < S or u["bbox3857"][1] > N)]


def ring_ll(mask, e0, n0, to_ll):
    """Outline of a boolean cell mask (exterior, staircase), collinear/duplicate vertices dropped, lon/lat."""
    from rasterio.features import shapes
    from affine import Affine
    T = Affine(R, 0, e0, 0, R, n0)   # row 0 = south
    best = None
    for geom, v in shapes(mask.astype(np.uint8), mask=mask, transform=T, connectivity=4):
        ring = geom["coordinates"][0]
        if best is None or len(ring) > len(best):
            best = ring
    out = []
    for p in (tuple(q) for q in best):
        if out and p == out[-1]:
            continue
        out.append(p)
    if out[0] == out[-1]:
        out = out[:-1]
    keep = []
    n = len(out)
    for k in range(n):
        a, b, c = out[k - 1], out[k], out[(k + 1) % n]
        if (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]) != 0:
            keep.append(b)
    keep.append(keep[0])
    lon, lat = to_ll.transform([p[0] for p in keep], [p[1] for p in keep])
    return [[round(a, 7), round(b, 7)] for a, b in zip(lon, lat)]


def split_buildings():
    """One-time: Overture footprints (UTM WKB) per 1 km tile incl. MARGIN, so detect workers load only their tile."""
    import os
    from shapely import wkb
    from shapely.ops import transform
    d = aca() / "bld_tiles"
    if (d / "_done").exists():
        return d
    d.mkdir(exist_ok=True)
    z = np.load(aca() / "buildings.npz", allow_pickle=True)
    to_utm = tf(4326, UTM)
    per = {}
    for b in z["wkb"]:
        g = transform(lambda a, c, q=None: to_utm.transform(a, c), wkb.loads(b))
        x0, y0, x1, y1 = g.bounds
        gb = wkb.dumps(g)
        for tx in range(int((x0 - MARGIN) // 1000), int((x1 + MARGIN) // 1000) + 1):
            for ty in range(int((y0 - MARGIN) // 1000), int((y1 + MARGIN) // 1000) + 1):
                per.setdefault((tx, ty), []).append(gb)
    for (tx, ty), L in per.items():
        np.save(d / f"{tx}_{ty}.npy", np.array(L, dtype=object), allow_pickle=True)
    (d / "_done").write_text(str(len(per)))
    log(f"buildings split into {len(per)} tile files")
    return d


def buildings_raster(e0, n0, nx, ny, erode_m=1.0):
    """Footprints of the tile window (per-tile split files), rasterised full and eroded."""
    from rasterio.features import rasterize
    from affine import Affine
    from shapely import wkb
    from shapely.geometry import box
    d = aca() / "bld_tiles"
    if not (d / "_done").exists():
        return _buildings_raster_all(e0, n0, nx, ny, erode_m)
    tx, ty = int((e0 + MARGIN) // 1000), int((n0 + MARGIN) // 1000)
    f = d / f"{tx}_{ty}.npy"
    bb = box(e0, n0, e0 + nx * R, n0 + ny * R)
    sel = [g for g in (wkb.loads(b) for b in (np.load(f, allow_pickle=True) if f.exists() else [])) if g.intersects(bb)]
    T = Affine(R, 0, e0, 0, R, n0)
    full = rasterize([(g, 1) for g in sel], out_shape=(ny, nx), transform=T, dtype=np.uint8).astype(bool) if sel else np.zeros((ny, nx), bool)
    er = [g for g in (q.buffer(-erode_m) for q in sel) if not g.is_empty]
    ero = rasterize([(g, 1) for g in er], out_shape=(ny, nx), transform=T, dtype=np.uint8).astype(bool) if er else np.zeros((ny, nx), bool)
    return full, ero, len(sel)


def _buildings_raster_all(e0, n0, nx, ny, erode_m=1.0):
    from rasterio.features import rasterize
    from affine import Affine
    from shapely import wkb
    from shapely.ops import transform
    from shapely.geometry import box
    if not hasattr(buildings_raster, "B"):
        from shapely import STRtree
        z = np.load(aca() / "buildings.npz", allow_pickle=True)
        to_utm = tf(4326, UTM)
        geoms = [transform(lambda a, b, c=None: to_utm.transform(a, b), wkb.loads(b)) for b in z["wkb"]]
        buildings_raster.B = geoms; buildings_raster.T = STRtree(geoms)
    bb = box(e0, n0, e0 + nx * R, n0 + ny * R)
    sel = [buildings_raster.B[i] for i in buildings_raster.T.query(bb)]
    T = Affine(R, 0, e0, 0, R, n0)
    full = rasterize([(g, 1) for g in sel], out_shape=(ny, nx), transform=T, dtype=np.uint8).astype(bool) if sel else np.zeros((ny, nx), bool)
    er = [g.buffer(-erode_m) for g in sel]
    er = [g for g in er if not g.is_empty]
    ero = rasterize([(g, 1) for g in er], out_shape=(ny, nx), transform=T, dtype=np.uint8).astype(bool) if er else np.zeros((ny, nx), bool)
    return full, ero, len(sel)


def naip_window(e0, n0, nx, ny, cdir):
    """Newest NAIP year over the window, warped to the tile grid (row 0 = south). Returns (arr (ny,nx,4) float, info)."""
    import planetary_computer
    import rasterio
    from pystac_client import Client
    from rasterio.vrt import WarpedVRT
    from rasterio.enums import Resampling
    from affine import Affine
    f = cdir / "naip.npz"
    if f.exists():
        z = np.load(f, allow_pickle=True)
        a = z["arr"].astype(np.float32)
        a[~(a[..., :3].sum(2) > 0)] = np.nan
        a[a < 0] = np.nan
        return a, json.loads(str(z["info"]))
    to_ll = tf(UTM, 4326)
    lo, la = to_ll.transform([e0, e0 + nx * R], [n0, n0 + ny * R])
    cat = Client.open("https://planetarycomputer.microsoft.com/api/stac/v1", modifier=planetary_computer.sign_inplace)
    its = list(cat.search(collections=["naip"], bbox=[min(lo), min(la), max(lo), max(la)], max_items=100).items())
    if not its:
        return None, None
    yr = max(int(i.properties["datetime"][:4]) for i in its)
    its = sorted([i for i in its if int(i.properties["datetime"][:4]) == yr], key=lambda i: i.properties["datetime"], reverse=True)
    from shapely.geometry import shape as sshape, box as sbox
    tbox = sbox(min(lo), min(la), max(lo), max(la))
    its = [i for i in its if sshape(i.geometry).intersects(tbox)]
    K = 3                                  # sub-windows per side, read in parallel (latency-bound link)
    sw, sh = -(-nx // K), -(-ny // K)
    jobs = [(it, a, b) for it in its for a in range(K) for b in range(K)]

    def read(job):
        it, a, b = job
        w, h = min(sw, nx - a * sw), min(sh, ny - b * sh)
        T = Affine(R, 0, e0 + a * sw * R, 0, -R, n0 + ny * R - b * sh * R)
        for attempt in range(3):
            try:
                with rasterio.Env(GDAL_HTTP_MAX_RETRY=3, GDAL_HTTP_RETRY_DELAY=2, GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                                  GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES", GDAL_HTTP_MULTIPLEX="YES", GDAL_NUM_THREADS="4"):
                    with rasterio.open(it.assets["image"].href) as src:
                        with WarpedVRT(src, crs=f"EPSG:{UTM}", transform=T, width=w, height=h, resampling=Resampling.bilinear, nodata=0) as v:
                            return job, v.read(indexes=list(range(1, min(v.count, 4) + 1))).astype(np.float32)
            except Exception as e:  # noqa: BLE001
                err = e; time.sleep(3)
        log(f"    NAIP {it.id} window failed: {str(err)[:120]}")
        return job, None

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(read, jobs))
    arr = np.zeros((4, ny, nx), np.float32); have = np.zeros((ny, nx), bool); used = []
    for (it, a, b), d in res:              # its is newest first: earlier items win
        if d is None:
            continue
        ys_, xs_ = slice(b * sh, b * sh + d.shape[1]), slice(a * sw, a * sw + d.shape[2])
        ok = d[:3].sum(0) > 0
        new = ok & ~have[ys_, xs_]
        if new.any():
            blk = arr[:, ys_, xs_]
            blk[:d.shape[0], new] = d[:, new]
            if d.shape[0] < 4:
                blk[3, new] = -1
            have[ys_, xs_] |= new
            if it.id not in used:
                used.append(it.id)
    arr = np.flipud(arr.transpose(1, 2, 0)).copy()   # row 0 = south
    info = {"year": yr, "date": its[0].properties["datetime"][:10], "items": used, "gsd_m": float(its[0].properties.get("gsd") or 0.6)}
    np.savez_compressed(f, arr=arr.astype(np.int16), info=json.dumps(info))
    arr[~(arr[..., :3].sum(2) > 0)] = np.nan
    arr[arr < 0] = np.nan
    return arr, info


def detect_tile(tx, ty, units, idx, boundary_utm, force=False):
    """Lock wrapper: several detect loops may run on one area; a tile is worked on by one of them only."""
    import os
    OUT.mkdir(parents=True, exist_ok=True)
    if (OUT / f"{tx}_{ty}.json").exists() and not force:
        return {"cached": True}
    lk = OUT.parent / f".{OUT.name}_locks"
    lk.mkdir(exist_ok=True)
    lf = lk / f"{tx}_{ty}.lock"
    try:
        if lf.exists() and time.time() - lf.stat().st_mtime > 3600:
            lf.unlink()                       # stale lock (crashed / slept worker)
        fd = os.open(lf, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        return {"skipped": "locked"}
    try:
        return _detect_tile(tx, ty, units, idx, boundary_utm, force)
    finally:
        try:
            lf.unlink()
        except FileNotFoundError:
            pass


def _detect_tile(tx, ty, units, idx, boundary_utm, force=False):
    from shapely.geometry import Point, MultiPoint
    from pools import features, site_stats, classify
    cdir = TILES / f"{tx}_{ty}"; cdir.mkdir(parents=True, exist_ok=True)
    outf = OUT / f"{tx}_{ty}.json"
    if outf.exists() and not force:
        return {"cached": True}
    if AREA == "phoenix_metro":
        sf = ROOT / "web" / "app" / "data" / "pools_area" / "scottsdale_lidar" / f"{tx}_{ty}.json"
        if sf.exists() and scottsdale_covers(tx, ty):
            d = json.load(open(sf))
            for h in d["holes"]:
                h["city"] = place_of(*h["centre"])
            d["stats"]["reused_from"] = "scottsdale_lidar"
            OUT.mkdir(parents=True, exist_ok=True)
            tmp = OUT / f"{tx}_{ty}.json.tmp"
            json.dump(d, open(tmp, "w"), separators=(",", ":")); tmp.replace(outf)
            return {"reused": "scottsdale_lidar", "holes": len(d["holes"])}
    E0, N0 = grid_origin()
    e0, n0 = tx * 1000 - MARGIN, ty * 1000 - MARGIN
    nx = ny = int((1000 + 2 * MARGIN) / R)
    i0, j0 = int(round((e0 - E0) / R)), int(round((n0 - N0) / R))
    tu = tile_units(tx, ty, units)
    missing = [f"{u['x']}_{u['y']}" for u in tu if u["buildings"] and f"{u['x']}_{u['y']}" not in idx]
    if missing:
        return {"skipped": "units not fetched", "missing": len(missing)}
    sub = {f"{u['x']}_{u['y']}": idx[f"{u['x']}_{u['y']}"] for u in tu if f"{u['x']}_{u['y']}" in idx}
    T0 = time.time()
    L, used = assemble(i0, j0, nx, ny, sub)
    cnt, inside = L["cnt"], L["inside"]
    st = {"units": used}
    tm = {"assemble": round(time.time() - T0, 1)}
    if inside.sum() < 1000:
        return {**st, "skipped": "no lidar"}
    st["density_ppm2_median"] = round(float(np.median(ndimage.uniform_filter(cnt.astype(np.float32), 9)[inside]) / (R * R)), 1)
    medd = st["density_ppm2_median"]
    # hole cells: no non-noise return, or an isolated stray return inside a gap (3x3 sum <= 2), or class 9
    s3 = ndimage.uniform_filter(cnt.astype(np.float32), 3) * 9
    hole = inside & ((cnt == 0) | ((cnt <= 1) & (s3 <= 2.5)) | (L["c9"] > 0))
    filled = ndimage.binary_fill_holes(hole)   # enclosed islands of returns <= 2 m2 belong to the hole
    la, na = ndimage.label(filled & ~hole)
    if na:
        sz = ndimage.sum(np.ones_like(la), la, np.arange(1, na + 1))
        small = np.zeros(na + 1, bool); small[1:] = sz <= 8
        hole |= small[la]
    lab, nl = ndimage.label(hole)
    areas = ndimage.sum(np.ones_like(lab), lab, np.arange(1, nl + 1)) * R * R
    bfull, bero, nb = buildings_raster(e0, n0, nx, ny)
    st["buildings"] = nb
    to_ll = tf(UTM, 4326)
    gz = L["gz"].copy(); good = np.isfinite(gz)
    if good.sum() > 100:
        _, (ji, ii) = ndimage.distance_transform_edt(~good, return_indices=True)
        gz = gz[ji, ii]
    reasons, cands = {}, []
    objs = ndimage.find_objects(lab)
    for k, sl in enumerate(objs, start=1):
        if sl is None:
            continue
        a = areas[k - 1]
        if a < MIN_M2:
            continue
        if a > COMM_MAX:
            reasons["too_large"] = reasons.get("too_large", 0) + 1; continue
        pad = 14
        ys, xs = slice(max(sl[0].start - pad, 0), min(sl[0].stop + pad, ny)), slice(max(sl[1].start - pad, 0), min(sl[1].stop + pad, nx))
        m = lab[ys, xs] == k
        jj, ii = np.nonzero(m)
        cj, ci = jj.mean() + ys.start, ii.mean() + xs.start
        ce, cn = e0 + (ci + .5) * R, n0 + (cj + .5) * R
        if not (tx * 1000 <= ce < tx * 1000 + 1000 and ty * 1000 <= cn < ty * 1000 + 1000):
            continue
        if not boundary_utm.contains(Point(ce, cn)):
            reasons["outside_city"] = reasons.get("outside_city", 0) + 1; continue
        if m[0, :].any() or m[-1, :].any() or m[:, 0].any() or m[:, -1].any():
            reasons["touches_window"] = reasons.get("touches_window", 0) + 1; continue
        cov = np.cov(np.vstack([ii, jj]).astype(float)) if len(ii) > 2 else np.eye(2)
        ev = np.sort(np.linalg.eigvalsh(cov))
        elong = float(math.sqrt(ev[1] / max(ev[0], 1e-6)))
        hull = MultiPoint(np.c_[np.r_[ii, ii + 1, ii, ii + 1], np.r_[jj, jj, jj + 1, jj + 1]]).convex_hull.area * R * R
        fill = a / max(hull, 1e-6)
        cin = inside[ys, xs]
        c_ = cnt[ys, xs]
        r1 = ndimage.binary_dilation(m, iterations=3) & ~m
        r2 = ndimage.binary_dilation(m, iterations=12) & ~ndimage.binary_dilation(m, iterations=2)
        ring_cov = float(((c_ > 0) & r1).sum() / max(r1.sum(), 1))
        ring_in = float((cin & r1).sum() / max(r1.sum(), 1))
        dens_ring = float(c_[r2 & cin].sum() / max((r2 & cin).sum() * R * R, 1e-6))
        bov = float(bero[ys, xs][m].mean())
        bnear = float(bfull[ys, xs][m].mean())
        okr = r1 & (c_ > 0)
        zr = L["zmin"][ys, xs][okr]; g_ = gz[ys, xs][okr]
        ring_h = float(np.median(zr - g_)) if len(zr) and np.isfinite(g_).all() else None
        it_ring = float(L["isum"][ys, xs][r1].sum() / max(c_[r1].sum(), 1))
        rec = {"area_m2": round(float(a), 2), "ce": ce, "cn": cn, "elong": round(elong, 2), "fill": round(float(fill), 2),
               "ring_cov": round(ring_cov, 3), "dens_ring": round(dens_ring, 1), "bld_full": round(bnear, 2),
               "ring_h": None if ring_h is None else round(ring_h, 2), "c9": int((L["c9"][ys, xs][m] > 0).sum()),
               "empty": int(((c_ == 0) & m).sum()), "cells": int(m.sum()), "pts_in": int(c_[m].sum()),
               "noise_in": int(L["noise"][ys, xs][m].sum()), "int_ring": round(it_ring), "sl": (ys, xs), "mask": m}
        why = None
        if ring_in < 0.98:
            why = "edge_of_coverage"
        elif ring_cov < 0.85:
            why = "not_surrounded"
        elif elong > (6 if a <= POOL_MAX else 4) or fill < 0.55:
            why = "not_compact"
        elif dens_ring < max(DENS_MIN, 0.35 * medd):
            why = "low_density_area"
        elif bov > 0.3:
            why = "under_roof"
        elif ring_h is not None and ring_h > 2.0:
            why = "elevated_surface"
        if why:
            reasons[why] = reasons.get(why, 0) + 1
            continue
        cands.append(rec)
    st["rejected"] = reasons
    st["candidates"] = len(cands)
    tm["holes"] = round(time.time() - T0, 1)
    holes = []
    arr, ninfo = (None, None)
    if cands:
        arr, ninfo = naip_window(e0, n0, nx, ny, cdir)
    tm["naip"] = round(time.time() - T0, 1)
    s2 = None
    if arr is not None and np.isfinite(arr[..., :3]).any():
        s = features({"arr": arr, "nir": bool(np.isfinite(arr[..., 3]).any())}, bfull)
        water = s["water"]
        hm = np.zeros((ny, nx), bool)
        for c in cands:
            hm[c["sl"]] |= c["mask"]
        best, shift = -1, (0, 0)
        for dj in range(-8, 9):       # photo registration: +-4 m shift that best overlays photo water on the holes
            for di in range(-8, 9):
                sc = int((np.roll(np.roll(water, dj, 0), di, 1) & hm).sum())
                if sc > best:
                    best, shift = sc, (dj, di)
        st["naip_shift_m"] = [shift[1] * R, shift[0] * R]
        s2 = dict(s)
        for k2 in ("rn", "gn", "bn", "ndwi", "ndvi", "water", "valid", "ndwi_abs"):
            if s.get(k2) is not None:
                s2[k2] = np.roll(np.roll(s[k2], shift[0], 0), shift[1], 1)
    for c in cands:
        ys, xs = c["sl"]
        m = c["mask"]
        mm = ndimage.binary_erosion(m, iterations=1) if m.sum() > 60 else m
        if not mm.any():
            mm = m
        photo = {"year": ninfo["year"] if ninfo else None, "date": ninfo["date"] if ninfo else None}
        full = np.zeros((ny, nx), bool); full[ys, xs] = mm
        if s2 is None or s2["valid"][full].mean() < 0.8:
            photo["verdict"] = "no_photo"
        else:
            d = site_stats(s2, full)
            state = classify(d, None)
            wf = d["water_frac"]
            ndw = d["ndwi"]
            if state in ("clean_blue", "turquoise") and (wf >= 0.2 or (ndw is not None and ndw > 0.3)):
                verdict = "water"
            elif state == "green_algae" or (state in ("clean_blue", "turquoise") and ndw is not None and ndw > 0.15):
                verdict = "water_green_or_weak"
            else:
                verdict = {"covered_or_empty": "covered_or_empty", "dark": "dark_or_shadow", "not_present": "not_water_vegetation"}.get(state, "not_water")
            photo.update(verdict=verdict, state=state, ndwi_rel=ndw,
                         ndwi_abs=round(float(np.nanmedian(s2["ndwi_abs"][full])), 3) if s2.get("ndwi_abs") is not None else None,
                         water_frac=wf, rgb=d["rgb"], hue=d["hue"], bright=d["bright"])
        conf = photo["verdict"] in ("water", "water_green_or_weak")
        lon, lat = to_ll.transform(c["ce"], c["cn"])
        ring = ring_ll(m, e0 + xs.start * R, n0 + ys.start * R, to_ll)
        holes.append({"id": f"{tx}_{ty}_{len(holes)}", "ring": ring, "area_m2": c["area_m2"], "centre": [round(lon, 7), round(lat, 7)],
                      "lidar": {"project": PROJECT, "year": PROJECT_YEAR, "density_ppm2_around": c["dens_ring"], "class9_cells": c["c9"],
                                "empty_cells": c["empty"], "cells": c["cells"], "returns_inside": c["pts_in"], "noise_inside": c["noise_in"],
                                "ring_coverage": c["ring_cov"], "ring_height_m": c["ring_h"], "elongation": c["elong"], "hull_fill": c["fill"],
                                "on_footprint_frac": c["bld_full"], "ring_intensity": c["int_ring"]},
                      "photo": photo, **({"city": place_of(lon, lat)} if AREA != "scottsdale" else {}),
                      "kind": "pool" if c["area_m2"] <= POOL_MAX else "community",
                      "label": ("water hole confirmed by photo" if conf else
                                "water hole, no photo" if photo["verdict"] == "no_photo" else
                                "water hole, photo shows covered/dark/not water")})
    tm["photo"] = round(time.time() - T0, 1)
    st["t"] = tm
    st["holes"] = len(holes)
    st["confirmed"] = sum(h["label"] == "water hole confirmed by photo" for h in holes)
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = OUT / f"{tx}_{ty}.json.tmp"
    json.dump({"tile": [tx, ty], "crs_tile": f"EPSG:{UTM} 1 km", "naip": ninfo, "stats": st, "holes": holes}, open(tmp, "w"), separators=(",", ":"))
    tmp.replace(outf)
    if AREA != "scottsdale" and (cdir / "naip.npz").exists():
        (cdir / "naip.npz").unlink()        # metro: keep disk lean (holes + photo numbers are in the json)
    return st


_SCOT = None


def scottsdale_covers(tx, ty):
    """True when the whole 1 km tile lies inside the Scottsdale boundary (its scottsdale_lidar result is complete)."""
    global _SCOT
    from shapely.geometry import shape, box
    from shapely.ops import transform
    if _SCOT is None:
        g = shape(json.load(open(CACHE / "boundary.geojson"))["features"][0]["geometry"])
        to_utm = tf(4326, UTM)
        _SCOT = transform(lambda a, b, z=None: to_utm.transform(a, b), g)
    return _SCOT.contains(box(tx * 1000, ty * 1000, tx * 1000 + 1000, ty * 1000 + 1000))


def city_tiles():
    from shapely.geometry import shape, box
    from shapely.ops import transform
    g = shape(json.load(open(aca() / "boundary.geojson"))["features"][0]["geometry"])
    to_utm = tf(4326, UTM)
    gu = transform(lambda a, b, z=None: to_utm.transform(a, b), g)
    W, S, E, N = gu.bounds
    tiles = []
    for tx in range(int(W // 1000), int(E // 1000) + 1):
        for ty in range(int(S // 1000), int(N // 1000) + 1):
            if box(tx * 1000, ty * 1000, tx * 1000 + 1000, ty * 1000 + 1000).intersects(gu):
                tiles.append((tx, ty))
    if ACA is not None and AC != ACA and (AC / "tiles.json").exists():   # one LiDAR part of an Arizona area: its own tiles
        mine = set(json.load(open(AC / "tiles.json")))
        tiles = [t for t in tiles if f"{t[0]}_{t[1]}" in mine]
    return tiles, gu


def tile_building_counts():
    f = aca() / "tile_bcount.json"
    if f.exists():
        return {tuple(map(int, k.split("_"))): v for k, v in json.load(open(f)).items()}
    from shapely import wkb
    z = np.load(aca() / "buildings.npz", allow_pickle=True)
    cc = np.array([wkb.loads(b).representative_point().coords[0] for b in z["wkb"]])
    ce, cn = tf(4326, UTM).transform(cc[:, 0], cc[:, 1])
    tb = {}
    for a, b in zip((np.asarray(ce) // 1000).astype(int).tolist(), (np.asarray(cn) // 1000).astype(int).tolist()):
        tb[(a, b)] = tb.get((a, b), 0) + 1
    json.dump({f"{a}_{b}": v for (a, b), v in tb.items()}, open(f, "w"))
    return tb


_NOLIDAR = set()


def detect(only=None, force=False):
    TILES.mkdir(parents=True, exist_ok=True)
    units = json.load(open(AC / "units.json"))["units"]
    idx = unit_index()
    tiles, gu = city_tiles()
    tb = tile_building_counts()
    tiles = sorted([t for t in tiles if t in tb], key=lambda t: -tb[t])   # skip tiles without Overture buildings
    if only:
        tiles = [t for t in tiles if f"{t[0]}_{t[1]}" in only]
    t0 = time.time(); done = 0
    for tx, ty in tiles:
        try:
            st = detect_tile(tx, ty, units, idx, gu, force=force)
        except Exception as e:  # noqa: BLE001
            import traceback
            log(f"  tile {tx}_{ty} failed: {e}\n{traceback.format_exc()[-800:]}"); continue
        if st.get("reused"):
            done += 1
            continue
        if st.get("cached") or st.get("skipped"):
            if st.get("skipped") == "no lidar" and (tx, ty) not in _NOLIDAR:
                _NOLIDAR.add((tx, ty)); log(f"  tile {tx}_{ty} has buildings but no 3DEP coverage in {PROJECT}")
            continue
        done += 1
        log(f"  tile {tx}_{ty} {json.dumps({k: v for k, v in st.items() if k != 'units'})[:400]}  ({time.time() - t0:.0f}s)")
    return done


# ---------------------------------------------------------------- index + agreement
def naip_lane_pools():
    """Pool centres from the NAIP lane output (read only), if it exists."""
    if not NAIP_LANE.exists():
        return None
    pts = []
    for p in NAIP_LANE.glob("*.json"):
        if p.name == "index.json":
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        items = (d.get("pools") or d.get("sites") or []) if isinstance(d, dict) else d
        for it in items:
            if not isinstance(it, dict):
                continue
            c = it.get("centre") or it.get("center") or ([it["lon"], it["lat"]] if "lon" in it and "lat" in it else None)
            ring = it.get("ring") or it.get("outline")
            if c is None and ring:
                c = np.mean(np.array(ring)[:, :2], 0).tolist()
            if c is not None:
                st21 = (it.get("states") or {}).get("naip_2021")
                pts.append((float(c[0]), float(c[1]), st21 not in (None, "no_data", "not_present")))
    return pts


def agreement(holes, lane, tiles_done, tol=5.0):
    """Centre-to-centre matching within tol metres, restricted to the 1 km tiles both lanes cover."""
    from scipy.spatial import cKDTree
    if not lane or not holes:
        return None
    to_utm = tf(4326, UTM)
    H = np.c_[to_utm.transform([h["centre"][0] for h in holes], [h["centre"][1] for h in holes])]
    Lp = np.c_[to_utm.transform([p[0] for p in lane], [p[1] for p in lane])]
    td = set(map(tuple, tiles_done))
    lt = {(int(e // 1000), int(n // 1000)) for e, n in Lp}
    both = td & lt
    hk = np.array([(int(e // 1000), int(n // 1000)) in both for e, n in H])
    lk = np.array([(int(e // 1000), int(n // 1000)) in both for e, n in Lp])
    if not hk.any() or not lk.any():
        return {"tiles_in_common": 0}
    Hc, Lc = H[hk], Lp[lk]
    dh, _ = cKDTree(Lc).query(Hc); dl, _ = cKDTree(Hc).query(Lc)
    conf = np.array([h["label"] == "water hole confirmed by photo" for h in holes])[hk]
    out = {"tiles_in_common": len(both), "lidar_holes": int(len(Hc)), "lidar_confirmed": int(conf.sum()), "naip_pools": int(len(Lc)),
           "lidar_holes_matched_by_naip_within_5m": round(float((dh <= tol).mean()), 3),
           "naip_pools_matched_by_lidar_hole_within_5m": round(float((dl <= tol).mean()), 3)}
    p21 = np.array([p[2] for p in lane])[lk]
    if p21.any():
        out["naip_pools_with_water_2021"] = int(p21.sum())
        out["naip_pools_with_water_2021_matched_by_lidar_hole_within_5m"] = round(float((dl[p21] <= tol).mean()), 3)
    if conf.any():
        out["lidar_confirmed_matched_by_naip_within_5m"] = round(float((dh[conf] <= tol).mean()), 3)
        dl2, _ = cKDTree(Hc[conf]).query(Lc)
        out["naip_pools_matched_by_lidar_confirmed_within_5m"] = round(float((dl2 <= tol).mean()), 3)
    return out


def index():
    tiles, allh = [], []
    to_ll = tf(UTM, 4326)
    for p in sorted(OUT.glob("*_*.json")):
        d = json.load(open(p))
        hs = d["holes"]
        allh += hs
        tx_, ty_ = d["tile"]
        lo_, la_ = to_ll.transform([tx_ * 1000, tx_ * 1000 + 1000, tx_ * 1000, tx_ * 1000 + 1000],
                                   [ty_ * 1000, ty_ * 1000, ty_ * 1000 + 1000, ty_ * 1000 + 1000])
        tiles.append({"id": f"{tx_}_{ty_}", "bbox": [round(min(lo_), 6), round(min(la_), 6), round(max(lo_), 6), round(max(la_), 6)],
                      "status": "done", **({"city": place_of((lo_[0] + lo_[3]) / 2, (la_[0] + la_[3]) / 2) or "unincorporated"}
                                           if AREA != "scottsdale" else {}),
                      "tile": d["tile"], "file": p.name, "holes": len(hs),
                      "confirmed": sum(h["label"] == "water hole confirmed by photo" for h in hs),
                      "not_water": sum(h["label"].startswith("water hole, photo shows") for h in hs),
                      "community": sum(h["kind"] == "community" for h in hs), "density_ppm2": d["stats"].get("density_ppm2_median"),
                      "naip_year": (d.get("naip") or {}).get("year"), "naip_shift_m": d["stats"].get("naip_shift_m"),
                      "rejected": d["stats"].get("rejected")})
    stats = {}
    for sf in {CACHE / "unit_stats.json", AC / "unit_stats.json", *AC.glob("unit_stats_*.json")}:
        if sf.exists():
            stats.update(json.load(open(sf)))
    C = "water hole confirmed by photo"
    tot = {"tiles_done": len(tiles), "holes": len(allh),
           "confirmed_by_photo": sum(h["label"] == C for h in allh),
           "photo_not_water": sum(h["label"].startswith("water hole, photo shows") for h in allh),
           "no_photo": sum(h["label"] == "water hole, no photo" for h in allh),
           "pool": sum(h["kind"] == "pool" for h in allh), "community": sum(h["kind"] == "community" for h in allh),
           "confirmed_pool": sum(h["kind"] == "pool" and h["label"] == C for h in allh),
           "confirmed_community": sum(h["kind"] == "community" and h["label"] == C for h in allh),
           "photo_verdicts": {}, "lidar_units_read": len(stats), "lidar_points_read": sum(s["points"] for s in stats.values()),
           "lidar_bytes_read": sum(s["bytes"] for s in stats.values())}
    for h in allh:
        v = h["photo"].get("verdict"); tot["photo_verdicts"][v] = tot["photo_verdicts"].get(v, 0) + 1
    rej = {}
    for t in tiles:
        for k, v in (t["rejected"] or {}).items():
            rej[k] = rej.get(k, 0) + v
    tot["candidates_rejected"] = rej
    if AREA != "scottsdale":
        pc = {}
        for h in allh:
            c = h.get("city") or "unincorporated"
            e = pc.setdefault(c, {"holes": 0, "confirmed": 0})
            e["holes"] += 1; e["confirmed"] += h["label"] == C
        tot["per_city"] = dict(sorted(pc.items(), key=lambda kv: -kv[1]["holes"]))
    if AREA in AZ_AREAS:                    # Arizona area: tile totals from its parts (one per LiDAR project)
        pj = json.load(open(aca() / "parts.json"))
        tot["tiles_total"] = pj["tiles_with_buildings"]
        tot["tiles_without_lidar_coverage"] = len(pj["tiles_without_lidar"])
        tot["tiles_without_lidar_coverage_ids"] = pj["tiles_without_lidar"]
        tot["per_project"] = {}
        for h in allh:
            e = tot["per_project"].setdefault(h["lidar"]["project"], {"holes": 0, "confirmed": 0})
            e["holes"] += 1; e["confirmed"] += h["label"] == C
    else:
        all_tiles = tile_building_counts()
        ct, _ = city_tiles()
        tot["tiles_total"] = len([t for t in ct if t in all_tiles])
        U_ = json.load(open(AC / "units.json"))["units"]
        have_u = {f"{u['x']}_{u['y']}" for u in U_}
        idx_u = unit_index()
        done_ids = {t["id"] for t in tiles}
        nocov = [f"{a}_{b}" for a, b in ct if (a, b) in all_tiles and f"{a}_{b}" not in done_ids
                 and (not any(f"{u['x']}_{u['y']}" in have_u for u in tile_units(a, b, U_))
                      or (AREA == "scottsdale" and all(f"{u['x']}_{u['y']}" in idx_u for u in tile_units(a, b, U_) if u["buildings"])))]
        tot["tiles_without_lidar_coverage"] = len(nocov)
        tot["tiles_without_lidar_coverage_ids"] = nocov
    lane = naip_lane_pools()
    agr = agreement(allh, lane, [t["tile"] for t in tiles]) if lane else None
    rel = str(np.load(aca() / "buildings.npz", allow_pickle=True)["release"])
    lidar_meta = {"project": PROJECT, "collection_year": 2021, "year_source": "USGS WESM collect_end (project named 2020)",
                  "srs": "EPSG:3857 EPT, gridded in EPSG:32612"}
    lidar_srcs = [{"name": f"USGS 3D Elevation Program LiDAR, {PROJECT} (Entwine Point Tiles on AWS)", "licence": "public domain (US Government work)",
                   "url": f"{EPT}/ept.json"}]
    if AREA in AZ_AREAS:
        pj = json.load(open(aca() / "parts.json"))
        bp = json.load(open(aca() / "boundary.geojson"))["features"][0]["properties"]
        nm = f"{AZ_NAMES.get(AREA, AREA)} AZ water holes in airborne LiDAR (independent pool detector)"
        area = {"place": bp.get("NAME"), "geoid": bp.get("GEOID"), "slug": AREA,
                "boundary": "TIGER 2020 Urban Areas (TIGERweb ACS2024 layer 88) clipped to Arizona",
                "city_field": "Census place (incorporated place, else CDP) containing the tile centre / hole centre; TIGERweb ACS2024 layers 28 + 30",
                "lidar_choice": "per 1 km tile the newest 3DEP project covering at least half of its land in the area"}
        bsrc = {"name": "US Census TIGER 2020 Urban Areas + 2024 Places / CDPs + States", "licence": "public domain (US Government work)",
                "url": "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer"}
        lidar_meta = {"projects": [{k: p[k] for k in ("project", "source", "year", "density", "tiles")} for p in pj["parts"]],
                      "year_source": "project name (_2021, _D23 = 2023)", "srs": "gridded in EPSG:32612 (0.5 m cells; 1 m on surveys under 8 points/m2)"}
        lidar_srcs = [{"name": f"USGS 3D Elevation Program LiDAR, {p['project']} ("
                       + ("Entwine Point Tiles on AWS" if p["source"] == "ept" else "LAZ tiles, USGS National Map") + ")",
                       "licence": "public domain (US Government work)",
                       "url": f"{EPT_BASE}/{p['project']}/ept.json" if p["source"] == "ept" else "https://apps.nationalmap.gov/lidar-explorer/"}
                      for p in pj["parts"]]
    elif AREA == "scottsdale":
        nm = "Scottsdale AZ water holes in airborne LiDAR (independent pool detector)"
        area = {"place": "Scottsdale city, AZ", "geoid": GEOID, "boundary": "TIGER 2024 Places (TIGERweb ACS2024 layer 28)"}
        bsrc = {"name": "US Census TIGER/Line 2024 Places, GEOID 0465000", "licence": "public domain (US Government work)",
                "url": "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer/28"}
    else:
        bp = json.load(open(AC / "boundary.geojson"))["features"][0]["properties"]
        nm = "Phoenix metro AZ water holes in airborne LiDAR (independent pool detector)"
        area = {"place": bp.get("NAME"), "geoid": bp.get("GEOID"), "slug": "phoenix_metro",
                "boundary": f"TIGER 2020 Urban Area (TIGERweb ACS2024 layer 88) clipped to 3DEP {PROJECT} coverage",
                "ua_share_in_lidar": bp.get("ua_share_in_lidar"),
                "city_field": "Census place (incorporated place, else CDP) containing the tile centre / hole centre; TIGERweb ACS2024 layers 28 + 30",
                "reused": "tiles fully inside Scottsdale are copied from scottsdale_lidar (same method, same data)"}
        bsrc = {"name": "US Census TIGER 2020 Urban Areas + 2024 Places / CDPs", "licence": "public domain (US Government work)",
                "url": "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_ACS2024/MapServer"}
    idx = {"name": nm,
           "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "status": "complete" if len(tiles) + tot["tiles_without_lidar_coverage"] >= tot["tiles_total"] else "partial (densest residential tiles first)",
           "area": area,
           "tile_grid": f"EPSG:{UTM} 1 km, file <tx>_<ty>.json = easting km, northing km",
           "method": "Every 3DEP laser point (all EPT levels, no thinning) binned on a 0.5 m UTM 12N grid; a hole is a 4-connected patch of cells with no "
                     "non-noise return (or one stray return in a gap, or class 9), 8-1500 m2, compact, ringed by returns, inside survey coverage, "
                     "normal point density around it, not on an Overture roof (eroded 1 m), ringed by ground-level returns. Each hole checked on the "
                     "newest NAIP year (NDWI/colour test of usa/pools.py, photo registered to the holes per tile). Details: usa/research/lidar_water.md",
           "kinds": {"pool": f"{MIN_M2:g}-{POOL_MAX:g} m2", "community": f"{POOL_MAX:g}-{COMM_MAX:g} m2 (community / HOA / hotel pools, small ponds)"},
           "labels": ["water hole confirmed by photo", "water hole, photo shows covered/dark/not water", "water hole, no photo"],
           "lidar": lidar_meta,
           "photo": {"source": "USDA NAIP", "years": sorted({t["naip_year"] for t in tiles if t["naip_year"]})},
           "totals": tot,
           "agreement_with_naip_lane": agr if agr else "NAIP lane output (web/app/data/pools_area/scottsdale) not available when this index was written",
           "tiles": tiles,
           "sources": [
               *lidar_srcs,
               {"name": "USDA NAIP aerial imagery (Microsoft Planetary Computer 'naip')", "licence": "public domain (USDA FSA)",
                "url": "https://planetarycomputer.microsoft.com/dataset/naip"},
               {"name": f"Overture Maps buildings, release {rel}", "licence": "ODbL 1.0 (OpenStreetMap-derived) / CDLA Permissive 2.0",
                "url": "https://docs.overturemaps.org/attribution/"},
               bsrc]}
    OUT.mkdir(parents=True, exist_ok=True)
    import os
    lf = OUT.parent / f".{OUT.name}_index.lock"
    for _ in range(120):                    # one writer at a time (several detect workers per area)
        try:
            if lf.exists() and time.time() - lf.stat().st_mtime > 600:
                lf.unlink()
            os.close(os.open(lf, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            time.sleep(2)
    else:
        log("index: lock busy, skipped"); return
    try:
        tmp = OUT / f"index.json.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(idx, f, indent=1)
        json.load(open(tmp))                # validate before publishing
        os.replace(tmp, OUT / "index.json")
    finally:
        try:
            lf.unlink()
        except FileNotFoundError:
            pass
    log("index", json.dumps(tot), json.dumps(agr))


# ---------------------------------------------------------------- run: densest residential tiles first, publish as it goes
def run(batch=40, threads=12, publish_every=50, fetch_only=False):
    U = json.load(open(AC / "units.json"))["units"]
    tb = tile_building_counts()
    tiles, _ = city_tiles()
    tiles = [t for t in tiles if t in tb]
    if AREA != "scottsdale":
        to_ll = tf(UTM, 4326)
        city = {t: (place_of(*to_ll.transform((t[0] + .5) * 1000, (t[1] + .5) * 1000)) or "unincorporated") for t in tiles}
        cb = {}
        for t in tiles:
            cb[city[t]] = cb.get(city[t], 0) + tb[t]
        first = ["Phoenix", "Mesa", "Chandler", "Gilbert", "Tempe", "Glendale", "Peoria"]
        order = first + sorted([c for c in cb if c not in first], key=lambda c: -cb[c])
        rank = {c: i for i, c in enumerate(order)}
        tiles.sort(key=lambda t: (rank.get(city[t], 999), -tb[t]))
        log("run: city order " + ", ".join(f"{c} ({sum(1 for t in tiles if city[t] == c)})" for c in order))
    else:
        tiles.sort(key=lambda t: -tb[t])
    seen, todo = set(), []
    for t in tiles:
        for u in tile_units(t[0], t[1], U):
            k = f"{u['x']}_{u['y']}"
            if u["buildings"] and k not in seen and not (UNITS / f"{k}.npz").exists():
                seen.add(k); todo.append(u)
    log(f"run: {len(todo)} units left for {len(tiles)} tiles, densest tile first ({tb[tiles[0]]} buildings)")
    t0 = time.time(); since = 0
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        if all((UNITS / f"{u['x']}_{u['y']}.npz").exists() for u in part):
            continue
        fetch(threads=threads, only={f"{u['x']}_{u['y']}" for u in part}, order=part)
        if not fetch_only:
            since += detect()
            if since >= publish_every or i + batch >= len(todo):
                index(); since = 0
        done = min(i + batch, len(todo))
        el = time.time() - t0
        log(f"run: {done}/{len(todo)} units, {el / 60:.0f} min, eta {(len(todo) - done) * el / max(done, 1) / 60:.0f} min")
    if not fetch_only:
        detect(); index()
    log("run: complete")


def detect_loop(publish_every=50):
    """Runs beside `run --fetch-only`: detects every tile whose units are fetched, publishes index.json every N tiles."""
    since, idle = 0, 0
    while True:
        n = detect()
        since += n
        if since >= publish_every:
            index(); since = 0
        fetching = any(p.stat().st_mtime > time.time() - 900 for p in UNITS.glob("*.npz"))
        if n == 0:
            if not fetching:
                idle += 1
                if idle >= 2:
                    break
            time.sleep(60)
        else:
            idle = 0
    index()
    log("detect loop: complete")


# ---------------------------------------------------------------- render (local accuracy check)
def render(key, out=None, crop=None):
    from PIL import Image, ImageDraw
    tx, ty = map(int, key.split("_"))
    E0, N0 = grid_origin()
    e0, n0 = tx * 1000 - MARGIN, ty * 1000 - MARGIN
    nx = ny = int((1000 + 2 * MARGIN) / R)
    i0, j0 = int(round((e0 - E0) / R)), int(round((n0 - N0) / R))
    units = json.load(open(AC / "units.json"))["units"]
    idx = unit_index()
    keys = [f"{u['x']}_{u['y']}" for u in tile_units(tx, ty, units, None)]
    L, _ = assemble(i0, j0, nx, ny, {k: idx[k] for k in keys if k in idx})
    cnt = L["cnt"]
    a = np.clip(cnt * 30, 0, 255).astype(np.uint8)
    rgb = np.stack([a, a, a], -1)
    arr = None
    nf = TILES / key / "naip.npz"
    if nf.exists():
        arr = np.load(nf)["arr"][..., :3].astype(np.float32)
        arr = np.clip(arr / np.percentile(arr[arr > 0], 99) * 255, 0, 255).astype(np.uint8)
    d = json.load(open(OUT / f"{key}.json"))
    to_utm = tf(4326, UTM)
    imgs = [Image.fromarray(rgb[::-1])] + ([Image.fromarray(arr[::-1])] if arr is not None else [])
    for im in imgs:
        dr = ImageDraw.Draw(im)
        for h in d["holes"]:
            xs, ys = to_utm.transform([p[0] for p in h["ring"]], [p[1] for p in h["ring"]])
            pts = [((x - e0) / R, ny - (y - n0) / R) for x, y in zip(xs, ys)]
            col = (0, 255, 0) if h["label"] == "water hole confirmed by photo" else (255, 0, 0) if "photo shows" in h["label"] else (255, 255, 0)
            dr.line(pts + [pts[0]], fill=col, width=1)
        # known block pools (houses.json) in yellow crosses
        try:
            m = json.load(open(ROOT / "web/usa/blocks/scottsdale-az/meta.json"))
            hs = json.load(open(ROOT / "web/usa/blocks/scottsdale-az/houses.json"))
            from common import block_box_3857  # noqa: F401
            to_m = tf(4326, 3857); to_u = tf(3857, UTM)
            ox, oy = to_m.transform(*m["origin"])
            k = 1 / math.cos(math.radians(m["origin"][1]))
            for hh in hs:
                p = hh.get("pool") or {}
                if p.get("present"):
                    ex, ey = to_u.transform(ox + p["x"] * k, oy + p["y"] * k)
                    px, py = (ex - e0) / R, ny - (ey - n0) / R
                    dr.line([(px - 6, py), (px + 6, py)], fill=(255, 255, 0)); dr.line([(px, py - 6), (px, py + 6)], fill=(255, 255, 0))
        except Exception:  # noqa: BLE001
            pass
    if crop:
        cx, cy, half = crop
        imgs = [im.crop((cx - half, cy - half, cx + half, cy + half)).resize((2 * half * 2, 2 * half * 2), Image.NEAREST) for im in imgs]
    W = sum(im.width for im in imgs)
    canvas = Image.new("RGB", (W, imgs[0].height))
    x = 0
    for im in imgs:
        canvas.paste(im, (x, 0)); x += im.width
    out = out or CACHE / f"render_{key}{'_crop' if crop else ''}.png"
    canvas.save(out)
    print(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prep", "fetch", "detect", "index", "render", "run", "detectloop", "splitbld"])
    ap.add_argument("keys", nargs="*")
    ap.add_argument("--n", type=int)
    ap.add_argument("--threads", type=int, default=12)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--fetch-only", action="store_true")
    ap.add_argument("--crop", type=int, nargs=3)
    ap.add_argument("--area", default="scottsdale", choices=["scottsdale", "phoenix_metro", *AZ_AREAS])
    ap.add_argument("--ac-dir", default="", help="override the area cache dir name (staging a re-prep)")
    ap.add_argument("--fetcher", default="", help="name of this fetch process (several may share one area)")
    a = ap.parse_args()
    global FETCHER
    FETCHER = a.fetcher
    CACHE.mkdir(parents=True, exist_ok=True)
    global AREA, AC, OUT, ACA
    AREA = a.area
    if AREA in AZ_AREAS:                     # Arizona area: prep and index run on the whole area, fetch/detect per LiDAR part
        ACA = AC = CACHE / AREA
        OUT = ROOT / "web" / "app" / "data" / "pools_area" / f"{AREA}_lidar"
        AC.mkdir(parents=True, exist_ok=True)
        if a.cmd == "prep":
            prep_az(AREA)
        elif a.cmd == "index":
            index()
        elif a.cmd in ("fetch", "detect"):
            for part in az_parts(AREA):
                use_part(AREA, part)
                fetch(a.n, a.threads, set(a.keys) or None) if a.cmd == "fetch" else detect(set(a.keys) or None, a.force)
        else:
            raise SystemExit(f"{a.cmd} is not supported for Arizona areas (use usa/cloud_scan.py)")
        return
    if AREA != "scottsdale":
        AC = CACHE / (a.ac_dir or AREA)
        OUT = ROOT / "web" / "app" / "data" / "pools_area" / f"{AREA}_lidar"
        AC.mkdir(parents=True, exist_ok=True)
    if a.cmd == "prep":
        prep() if AREA == "scottsdale" else prep_metro()
    elif a.cmd == "fetch":
        fetch(a.n, a.threads, set(a.keys) or None)
    elif a.cmd == "detect":
        detect(set(a.keys) or None, a.force)
    elif a.cmd == "index":
        index()
    elif a.cmd == "run":
        run(a.n or 25, a.threads, fetch_only=a.fetch_only)
    elif a.cmd == "detectloop":
        detect_loop()
    elif a.cmd == "splitbld":
        split_buildings()
    else:
        render(a.keys[0], crop=a.crop)


if __name__ == "__main__":
    main()
