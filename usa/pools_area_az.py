"""Every swimming pool in the City of Scottsdale, AZ, its water state on every NAIP snapshot (2010-2025), and the house
(nearest Overture building) it belongs to.

  python usa/pools_area_az.py prep                       # boundary (TIGER 2024), 1 km UTM-12N tiles, Overture per tile
  python usa/pools_area_az.py detect [--tiles 410_3720 ...] [--workers 3] [--keep-img]   # heavy per-tile pass (resumable)
  python usa/pools_area_az.py finalize                   # states (per-tile references), web JSON (fast, re-runnable)
  python usa/pools_area_az.py render --tiles ...         # overview PNGs for the local accuracy check (never published)

Arizona variant of usa/pools_area.py (Sacramento), which is imported read-only (Grid, rasterize, mask_ring, constants)
and NOT edited. Differences:
  * speed: sites are detected on the NEWEST NAIP year (2025) only, from one full-tile mosaic. Only sites with water or a
    pool-blue cover on that flight go on; each older year is read once over the bounding box of those sites + 20 m
    (windowed COG read, URL re-signed per read; 0.3 m flights read at their 0.6 m overview). Per-site 40 m chips were
    tried and dropped: the NAIP COGs use 512 px blocks (~300 m), so 30 chips cost as much as a whole tile (94 s vs 97 s).
    Tiles with no Overture building centroid are skipped (north Scottsdale desert / preserve).
  * water pixels: pools.features + the Sacramento shade / pool-blue rules, plus (a) green > 1.8 x red (1.6 for pool-blue):
    grey-world balance on red desert soil turns asphalt blue; (b) 'unmistakable water' (relative NDWI > 0.8, NDVI < -0.4,
    g > 2.5 r) also inside Overture footprints and in deep shade (resort footprints take in pool decks)
  * Overture footprint holes are kept (courtyard pools)
  * AZ 2010 / 2013 NIR barely separates pool water (relative NDWI ~0.2 on known pools): such a flight is judged on an
    RGB rule set from the colour of the known pools that flight; if even that is near neutral the flight is 'no_data'
  * keep rule: open water on the newest flight; or a pool-blue cover / partial water on it plus open water on an older
    flight. Pools covered on 2025 (non-blue covers) are missed by design.
  * ownership: no green parcel source for Maricopa County -> nearest building among all Overture footprints
    (outbuildings < 100 m2 count for their nearest main building), method label 'nearest building (no open parcel
    lines)', confidence medium when the runner-up owner is >= 4 m farther, else low. Pools > 150 m2: community, no owner.
    No addresses (no green address source): the owner building's centroid is given instead.
Outputs: web/app/data/pools_area/scottsdale/index.json + <tx>_<ty>.json.  Cache: usa/_cache/pools_area/scottsdale/.
Method, results and accuracy check: usa/research/pools_area_scottsdale.md
"""
import argparse
import json
import math
import os
import shutil
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pools as P  # noqa: E402
import pools_area as PA  # noqa: E402   (read-only use: Grid, rasterize, mask_ring)
from common import ROOT, _np_default, raster_to_block  # noqa: E402

AREA = "scottsdale"
NAME = "City of Scottsdale, AZ"
GEOID = "0465000"
EPSG_UTM = 32612
TIGER = PA.TIGER
CACHE = ROOT / "usa" / "_cache" / "pools_area" / AREA
OUT = ROOT / "web" / "app" / "data" / "pools_area" / AREA
LOG = ROOT / "usa" / "_cache" / "pools_area" / "scottsdale_run.log"
R = P.R
TILE, MARGIN = PA.TILE, PA.MARGIN
BLD_BUF = PA.BLD_BUF
MIN_M2, MAX_M2, BIG_MAX_M2 = PA.MIN_M2, PA.MAX_M2, PA.BIG_MAX_M2
WATER_STATES = PA.WATER_STATES
NAIP_LIC = PA.NAIP_LIC
SHIFT_MAX = 24         # px (12 m), as in Sacramento
AZ_GR_WATER, AZ_GR_BLUE = 1.8, 1.6   # green / red floor for water and pool-blue pixels (see snap_features)
NIR_WEAK = 0.35        # median relative NDWI of known open pools below this: the flight's NIR is not used
RETRIES = 6            # NAIP reads: back-off 10, 20, 40, 80, 120 s (transient 403 / read errors under load)
SKIP_YEARS = {2013}     # AZ NAIP 2013: NIR unusable AND pools colour-neutral on 53 of the first 54 tiles -> 'no_data'
                       # anyway; not downloaded (saves 1/7 of the older-year bandwidth)
OWNER_LABEL = "nearest building (no open parcel lines)"
GDAL_ENV = dict(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES", GDAL_CACHEMAX=768,
                VSI_CACHE=True, VSI_CACHE_SIZE=64_000_000, GDAL_HTTP_MAX_RETRY=4, GDAL_HTTP_RETRY_DELAY=2)


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def utm():
    from pyproj import Transformer
    return Transformer.from_crs(4326, EPSG_UTM, always_xy=True), Transformer.from_crs(EPSG_UTM, 4326, always_xy=True)


# ---------------------------------------------------------------- prep: boundary, tiles, buildings
def prep():
    import duckdb
    from shapely import wkb
    from shapely.geometry import box as sbox, shape
    from shapely.ops import transform
    from shapely.strtree import STRtree
    from common import get
    from usa.build_block import overture_release
    CACHE.mkdir(parents=True, exist_ok=True)
    bf = CACHE / "boundary.geojson"
    if not bf.exists():
        r = get(TIGER + "/query", params={"where": f"GEOID='{GEOID}'", "outFields": "GEOID,NAME,AREALAND,AREAWATER",
                                          "outSR": 4326, "f": "geojson"}, timeout=120)
        bf.write_text(r.text)
    fb = json.load(open(bf))["features"][0]
    city = shape(fb["geometry"])
    fwd, inv = utm()
    cu = transform(fwd.transform, city)
    x0, y0, x1, y1 = cu.bounds
    tiles = []
    for tx in range(int(x0 // TILE), int(x1 // TILE) + 1):
        for ty in range(int(y0 // TILE), int(y1 // TILE) + 1):
            b = sbox(tx * TILE, ty * TILE, (tx + 1) * TILE, (ty + 1) * TILE)
            if b.intersects(cu):
                ll = transform(inv.transform, b)
                lon, lat = inv.transform((tx + 0.5) * TILE, (ty + 0.5) * TILE)
                tiles.append({"id": f"{tx}_{ty}", "tx": tx, "ty": ty, "centre": [round(lon, 6), round(lat, 6)],
                              "bbox": [round(v, 6) for v in ll.bounds], "city_share": round(b.intersection(cu).area / b.area, 3)})
    log(f"prep: {len(tiles)} tiles touch the city boundary ({fb['properties']['NAME']}, land {fb['properties'].get('AREALAND')} m2)")
    bdir = CACHE / "buildings"
    bdir.mkdir(exist_ok=True)
    if not all((bdir / f"{t['id']}.json").exists() for t in tiles):
        rel = overture_release()
        W, S_, E, N = city.bounds
        pad = 0.002
        t0 = time.time()
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial; SET s3_region='us-west-2';")
        rows = con.execute(f"""SELECT id, ST_AsWKB(geometry) FROM read_parquet(
            's3://overturemaps-us-west-2/release/{rel}/theme=buildings/type=building/*', hive_partitioning=1)
            WHERE bbox.xmax > {W - pad} AND bbox.xmin < {E + pad} AND bbox.ymax > {S_ - pad} AND bbox.ymin < {N + pad}""").fetchall()
        log(f"prep: Overture {rel}: {len(rows)} buildings in the city bbox ({time.time() - t0:.0f}s)")
        geoms, ids = [], []
        for oid, gb in rows:
            gg = wkb.loads(bytes(gb))
            for k_, pg in enumerate([gg] if gg.geom_type == "Polygon" else list(gg.geoms)):
                geoms.append(pg); ids.append(oid if k_ == 0 else f"{oid}#{k_}")
        tree = STRtree(geoms)
        for t in tiles:
            g = PA.Grid(t)
            W_, S2, E_, N_ = g.bounds_ll
            sel = tree.query(sbox(W_, S2, E_, N_))
            # interior rings kept: courtyard pools of apartments / resorts sit in footprint holes
            out = [[ids[j], [[round(x, 7), round(y, 7)] for x, y in geoms[j].exterior.coords],
                    [[[round(x, 7), round(y, 7)] for x, y in h.coords] for h in geoms[j].interiors]] for j in sel]
            json.dump({"release": rel, "buildings": out}, open(bdir / f"{t['id']}.json", "w"))
        log(f"prep: buildings split into {len(tiles)} tile files")
    # buildings whose centroid lies in the tile square itself (skip rule: none -> desert / preserve, no pools)
    for t in tiles:
        ob = json.load(open(bdir / f"{t['id']}.json"))["buildings"]
        nb = 0
        for b_ in ob:
            c = np.asarray(b_[1])
            ux, uy = fwd.transform(float(c[:, 0].mean()), float(c[:, 1].mean()))
            nb += int(ux // TILE) == t["tx"] and int(uy // TILE) == t["ty"]
        t["buildings_in_tile"] = nb
    json.dump({"tiles": tiles}, open(CACHE / "tiles.json", "w"))
    log(f"prep: {sum(t['buildings_in_tile'] > 0 for t in tiles)} tiles with buildings, "
        f"{sum(t['buildings_in_tile'] == 0 for t in tiles)} without (skipped)")


# ---------------------------------------------------------------- imagery
def _items_by_year(g):
    items = list(P._stac().search(collections=["naip"], bbox=g.bounds_ll, max_items=300).items())
    by_year = {}
    for it in items:
        by_year.setdefault(int(it.properties["datetime"][:4]), []).append(it)
    return by_year


def _nbands(it):
    return len(it.assets["image"].extra_fields.get("eo:bands", [1, 2, 3, 4])) or 4


def _sign(href):
    """planetary_computer.sign with a fresh SAS token when the cached one has < 20 min left: the library reuses a token
    until 60 s before expiry, so a slow window read that starts on an old token ended in HTTP 403 part-way through."""
    import planetary_computer
    from planetary_computer import sas
    for k, tok in list(sas.TOKEN_CACHE.items()):
        if tok.ttl() < 1200:
            sas.TOKEN_CACHE.pop(k, None)
    return planetary_computer.sign(href)


def newest_mosaic(g, its):
    """Full-tile mosaic of the newest year (latest flight first, holes from the others) -> uint8 (n, n, 4), row 0 = south."""
    arr = None; used = []; nb = 4; failed = False
    for it in sorted(its, key=lambda i: i.properties["datetime"], reverse=True):
        nb = _nbands(it)
        a = None
        for attempt in range(RETRIES):
            try:
                a = raster_to_block(_sign(it.assets["image"].href), g.box, g.n, bands=list(range(1, min(nb, 4) + 1)), margin=0.02, env=GDAL_ENV)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == RETRIES - 1:
                    log(f"  NAIP {it.id} failed: {str(e)[:100]}")
                else:
                    time.sleep(min(10 * 2 ** attempt, 120))
        if a is None:
            failed = True
            continue
        if a.shape[0] == 3:
            a = np.concatenate([a, np.zeros((1, g.n, g.n), np.float32)])
        if arr is None:
            arr = a
        else:
            hole = arr[:3].sum(0) == 0
            arr[:, hole] = a[:, hole]
        used.append(it)
        if (arr[:3].sum(0) > 0).mean() > 0.995:
            break
    if arr is None or (failed and (arr[:3].sum(0) > 0).mean() < 0.98):
        return None, None
    arr = np.flipud(np.clip(arr, 0, 255).round().astype(np.uint8).transpose(1, 2, 0)).copy()
    return arr, _info(used, nb)


def _info(used, nb):
    return {"source": "USDA NAIP", "licence": NAIP_LIC, "gsd_m": float(used[0].properties.get("gsd") or 1.0),
            "date": used[0].properties["datetime"][:10], "year": int(used[0].properties["datetime"][:4]),
            "items": [i.id for i in used], "nir": nb >= 4}


def win_box(g, wn):
    r0, r1, c0, c1 = wn
    Rk = R * g.k
    return (g.box[0] + c0 * Rk, g.box[1] + r0 * Rk, g.box[0] + c1 * Rk, g.box[1] + r1 * Rk)


def read_window(g, its, wn):
    """One older NAIP year over a sub-window of the tile grid (rows/cols, row 0 = south): the bounding box of the
    candidate sites + 20 m. Latest flight first, holes filled from the others. 0.3 m flights are read at their 0.6 m
    COG overview (GDAL picks it when out_shape is decimated), so they cost no more than a 0.6 m year.
    Returns uint8 (h, w, 4), info."""
    import rasterio
    from rasterio.transform import Affine, from_bounds as tfb
    from rasterio.warp import Resampling, reproject, transform_bounds
    from rasterio.windows import Window, from_bounds
    from shapely.geometry import box as sbox
    r0, r1, c0, c1 = wn
    h, w = r1 - r0, c1 - c0
    x0, y0, x1, y1 = win_box(g, wn)
    W, S_ = g.to_ll.transform(x0, y0); E, N = g.to_ll.transform(x1, y1)
    wll = sbox(W, S_, E, N)
    out = None; used = []; nb = 4; failed = False
    for it in sorted(its, key=lambda i: i.properties["datetime"], reverse=True):
        if not sbox(*it.bbox).intersects(wll):
            continue
        nb = _nbands(it)
        idx = list(range(1, min(nb, 4) + 1))
        o = None
        for attempt in range(RETRIES):
            try:
                href = _sign(it.assets["image"].href)   # fresh SAS token per read (long tiles hit 403)
                with rasterio.Env(**GDAL_ENV), rasterio.open(href) as src:
                    dec = 2 if abs(src.transform.a) < 0.45 else 1
                    bb = transform_bounds("EPSG:3857", src.crs, x0, y0, x1, y1)
                    wi = from_bounds(*bb, src.transform).round_offsets().round_lengths()
                    wi = Window(wi.col_off - 4, wi.row_off - 4, wi.width + 8, wi.height + 8)
                    oh, ow = max(int(wi.height // dec), 1), max(int(wi.width // dec), 1)
                    a = src.read(idx, window=wi, out_shape=(len(idx), oh, ow), boundless=True, fill_value=0).astype(np.float32)
                    wt = src.window_transform(wi)
                    st = Affine(wt.a * wi.width / ow, wt.b, wt.c, wt.d, wt.e * wi.height / oh, wt.f)
                    o = np.zeros((len(idx), h, w), np.float32)
                    dt = tfb(x0, y0, x1, y1, w, h)
                    for k in range(len(idx)):
                        reproject(a[k], o[k], src_transform=st, src_crs=src.crs, dst_transform=dt, dst_crs="EPSG:3857",
                                  resampling=Resampling.bilinear)
                    del a
                break
            except Exception as e:  # noqa: BLE001
                if attempt == RETRIES - 1:
                    log(f"  NAIP {it.id} failed: {str(e)[:120]}")
                else:
                    time.sleep(min(10 * 2 ** attempt, 120))
        if o is None:
            failed = True
            continue
        if o.shape[0] == 3:
            o = np.concatenate([o, np.zeros((1, h, w), np.float32)])
        o = np.flipud(np.clip(o, 0, 255).round().astype(np.uint8).transpose(1, 2, 0))
        if out is None:
            out = o.copy()
        else:
            hole = out[..., :3].sum(2) == 0
            out[hole] = o[hole]
        used.append(it)
        if (out[..., :3].sum(2) > 0).mean() > 0.995:
            break
    if failed and (out is None or (out[..., :3].sum(2) > 0).mean() < 0.98):
        return None, None      # a flight that could not be read completely: the tile is retried later
    return out, (_info(used, nb) if used else None)


def snap_features(arr, nir, BLD):
    """pools_area.load_snap on an in-memory float array (h, w, 4)."""
    if not nir:
        arr[..., 3] = np.nan
    d = {"arr": arr, "nir": nir}
    P.features(d, BLD)
    d.pop("arr"); d.pop("ndwi_abs", None)
    brn_ = (d["rn"] + d["gn"] + d["bn"]) / 3
    d["blue"] = d["valid"] & (d["bn"] > 1.5 * d["rn"]) & (d["gn"] > 1.15 * d["rn"]) & (d["bn"] >= 0.85 * d["gn"]) \
        & ((d["bn"] - d["rn"]) > P.CHROMA * brn_) & (brn_ > P.DARK * d["ref_bright"]) & ~BLD
    if d["has_nir"] and PA.SHADE_WATER:
        rn, gn, bn = d["rn"], d["gn"], d["bn"]
        brn = (rn + gn + bn) / 3
        d["water"] |= d["valid"] & (d["ndwi"] > PA.NDWI_SHADE) & (d["ndvi"] < -0.15) & (bn > 1.15 * rn) & (gn > rn) \
            & (brn > 0.25 * d["ref_bright"]) & ~BLD
    # Arizona: grey-world balance on red desert soil turns dark asphalt / sealcoat blue (b/r ~2.3, relative NDWI 0.4-0.7),
    # so roads and parking lots passed the water and shade-water rules. Pool water absorbs red far more: g/r 3-6 on the
    # tuning tiles against 1.3-1.4 on asphalt.
    d["water"] &= d["gn"] > AZ_GR_WATER * d["rn"]
    d["blue"] &= d["gn"] > AZ_GR_BLUE * d["rn"]
    if d["has_nir"]:
        # unmistakable water, also inside an Overture footprint (resort / clubhouse footprints often take in the pool
        # deck) and in deep shade or with a dark-blue finish: NIR fully absorbed and red nearly absent
        rn, gn, bn = d["rn"], d["gn"], d["bn"]
        d["water"] |= d["valid"] & (d["ndwi"] > 0.8) & (d["ndvi"] < -0.4) & (gn > 2.5 * rn) & (bn >= 0.85 * gn)             & ((rn + gn + bn) / 3 > 0.15 * d["ref_bright"])
    return d


def _hp(a):
    x = a[..., :3].astype(np.float32).mean(2)
    return x - ndimage.gaussian_filter(x, 4)


def coreg(ref_hp, arr):
    """Integer shift (drow, dcol) of an older window onto the newest (phase correlation of high-passed brightness)."""
    b = _hp(arr)
    X = np.fft.rfft2(ref_hp) * np.conj(np.fft.rfft2(b))
    c = np.fft.fftshift(np.fft.irfft2(X / np.maximum(np.abs(X), 1e-6), s=ref_hp.shape))
    cy, cx = ref_hp.shape[0] // 2, ref_hp.shape[1] // 2
    win = c[cy - SHIFT_MAX:cy + SHIFT_MAX + 1, cx - SHIFT_MAX:cx + SHIFT_MAX + 1]
    iy, ix = np.unravel_index(np.argmax(win), win.shape)
    peak = round(float(win.max() / max(np.median(np.abs(win)), 1e-9)), 1)
    sh = [int(iy - SHIFT_MAX), int(ix - SHIFT_MAX)]
    return (sh if peak >= 4 else [0, 0]), peak


def site_year(d, st, off=(0, 0)):
    """per-year stats of a fixed site on feature dict d whose array starts at tile-grid (row, col) = off."""
    sl = (slice(st["sl"][0].start - off[0], st["sl"][0].stop - off[0]), slice(st["sl"][1].start - off[1], st["sl"][1].stop - off[1]))
    sub = {k: d[k][sl] for k in ("rn", "gn", "bn", "water", "valid", "blue")}
    sub.update(has_nir=d["has_nir"], ref_bright=d["ref_bright"],
               ndwi=d["ndwi"][sl] if d["has_nir"] else None, ndvi=d["ndvi"][sl] if d["has_nir"] else None)
    mm = st["core"] & sub["valid"]
    x = P.site_stats(sub, mm) if mm.sum() >= 0.6 * st["core"].sum() else None
    if x is not None:
        x["blue_frac"] = round(float((sub["blue"] | sub["water"])[mm].mean()), 2)
    return x, int((sub["water"] & st["mask"]).sum()), int(((sub["water"] | sub["blue"]) & st["mask"]).sum())


def rgb_rule_from_pools(dd, sites, off, BLDw):
    """Water test for a flight whose NIR is unusable (AZ 2010 / 2013): those flights are also low in contrast, so the
    fixed RGB-only rule of pools.py (b > 1.5 r, g > 1.15 r) rejects most open pools. Thresholds are set halfway between
    neutral (1.0) and the median colour of the cores of the sites that are open water on the newest flight (most pools
    are older than the flight, so the median is pool water; filled or not-yet-built sites only lower it)."""
    br, gr, ch = [], [], []
    for st in sites:
        if st["now"][0]["water_frac"] < 0.6:
            continue
        sl = (slice(st["sl"][0].start - off[0], st["sl"][0].stop - off[0]), slice(st["sl"][1].start - off[1], st["sl"][1].stop - off[1]))
        m = st["core"] & dd["valid"][sl]
        if m.sum() < 4:
            continue
        r_, g_, b_ = (float(np.median(dd[k][sl][m])) for k in ("rn", "gn", "bn"))
        br.append(b_ / max(r_, 1)); gr.append(g_ / max(r_, 1)); ch.append((b_ - r_) / max((r_ + g_ + b_) / 3, 1))
    if len(br) < 8 or np.median(br) < 1.1:
        return None
    k_br, k_gr, k_ch = 1 + 0.5 * (np.median(br) - 1), 1 + 0.5 * (max(np.median(gr), 1) - 1), 0.5 * max(np.median(ch), 0)
    rn, gn, bn = dd["rn"], dd["gn"], dd["bn"]
    brn = (rn + gn + bn) / 3
    w = dd["valid"] & (bn > k_br * rn) & (gn > k_gr * rn) & ((bn - rn) > k_ch * brn) & (brn > P.DARK * dd["ref_bright"]) & ~BLDw
    dd["water"] = w
    dd["blue"] = w.copy()
    return {"pools": len(br), "b_over_r": round(float(k_br), 3), "g_over_r": round(float(k_gr), 3), "chroma": round(float(k_ch), 3)}


# ---------------------------------------------------------------- detect: one tile -> cache/tiles/<id>.json
def detect_tile(t, keep_img=False):
    from shapely.geometry import MultiPoint, Point, Polygon, shape
    from shapely.strtree import STRtree
    tf = CACHE / "tiles" / f"{t['id']}.json"
    if tf.exists():
        return t["id"], "cached"
    t0 = time.time()
    g = PA.Grid(t)
    n = g.n
    fwd, inv = utm()
    city = shape(json.load(open(CACHE / "boundary.geojson"))["features"][0]["geometry"])
    ob = json.load(open(CACHE / "buildings" / f"{t['id']}.json"))
    bpolys = []
    for b_ in ob["buildings"]:
        oid, ring = b_[0], b_[1]
        c = np.asarray(ring)
        x, y = g.local(c[:, 0], c[:, 1])
        holes = []
        for h in (b_[2] if len(b_) > 2 else []):
            hc = np.asarray(h)
            hx, hy = g.local(hc[:, 0], hc[:, 1])
            holes.append(np.column_stack([hx, hy]))
        p = Polygon(np.column_stack([x, y]), holes).buffer(0)
        if p.area > 4:
            bpolys.append((oid, p))
    BLD = PA.rasterize(g, [p for _, p in bpolys], BLD_BUF)

    by_year = _items_by_year(g)
    years = sorted(by_year)
    ny = years[-1]
    idir = CACHE / "img"
    nf = idir / f"{t['id']}_{ny}.npz"
    if nf.exists():   # kept from a tuning pass
        z = np.load(nf, allow_pickle=True)
        newest, ninfo = z["arr"], json.loads(str(z["info"])) if "info" in z else _info(sorted(by_year[ny], key=lambda i: i.properties["datetime"])[-1:], 4)
    else:
        newest, ninfo = newest_mosaic(g, by_year[ny])
        if newest is None:
            raise RuntimeError(f"no newest NAIP mosaic ({ny})")
        if keep_img:
            idir.mkdir(exist_ok=True)
            np.savez(nf, arr=newest, info=json.dumps(ninfo))
    t_new = time.time() - t0
    # detection on the newest year (full-tile normalisation)
    d = snap_features(newest.astype(np.float32), ninfo["nir"], BLD)
    w = ndimage.binary_opening(d["water"] | d["blue"], iterations=1)
    lab, nl = ndimage.label(w)
    sites, rej = [], {"area": 0, "shape": 0, "outside_tile": 0, "not_water_now": 0}
    cands = []
    for i, sl in enumerate(ndimage.find_objects(lab), start=1):
        sl = (slice(max(sl[0].start - 2, 0), min(sl[0].stop + 2, n)), slice(max(sl[1].start - 2, 0), min(sl[1].stop + 2, n)))
        m = lab[sl] == i
        area = int(m.sum()) * R * R
        if area < MIN_M2 * 0.8 or area > BIG_MAX_M2 * 1.3:
            rej["area"] += 1; continue
        yy, xx = np.nonzero(m)
        pts_ = MultiPoint(np.column_stack([g.gx[xx + sl[1].start], g.gx[yy + sl[0].start]]))
        c = pts_.centroid
        lon, lat = g.ll(c.x, c.y)
        ux, uy = fwd.transform(float(lon), float(lat))
        if not (int(ux // TILE) == t["tx"] and int(uy // TILE) == t["ty"]):
            rej["outside_tile"] += 1; continue
        hull = pts_.convex_hull.buffer(R / 2, join_style=2)
        e_ = np.array(hull.minimum_rotated_rectangle.exterior.coords)
        sides = sorted([np.hypot(*(e_[1] - e_[0])), np.hypot(*(e_[2] - e_[1]))])
        aspect = sides[1] / max(sides[0], 0.1)
        fill = area / max(hull.area, 1)
        big = area > MAX_M2
        if aspect > (6 if big else 5) or fill < (0.5 if big else 0.6) or sides[0] < 1.8:
            rej["shape"] += 1; continue
        core = m.copy()
        if core.sum() > 80:
            ce = ndimage.binary_erosion(core)
            core = ce if ce.sum() >= 30 else core
        st = {"sl": sl, "mask": m, "core": core, "outline": m, "x": c.x, "y": c.y, "aspect": aspect, "fill": fill,
              "lon": float(lon), "lat": float(lat), "in_tile": True,
              "in_city": bool(city.contains(Point(float(lon), float(lat))))}
        x, wp, ap = site_year(d, st)
        cands.append({"lon": st["lon"], "lat": st["lat"], "kept": False})
        # only sites with open water or a pool-blue cover on the newest flight go on to the older years
        if not (x and (x["water_frac"] >= 0.1 or x["blue_frac"] >= 0.5)):
            rej["not_water_now"] += 1; continue
        st["now"] = (x, wp, ap)
        st["cand_i"] = len(cands) - 1
        sites.append(st)
    del lab, w, d
    t_detect = time.time() - t0 - t_new
    snaps = []
    years_old = [y for y in years[:-1] if y not in SKIP_YEARS]
    if sites:
        pad = int(20 / R)
        r0 = max(min(s_["sl"][0].start for s_ in sites) - pad, 0); r1 = min(max(s_["sl"][0].stop for s_ in sites) + pad, n)
        c0 = max(min(s_["sl"][1].start for s_ in sites) - pad, 0); c1 = min(max(s_["sl"][1].stop for s_ in sites) + pad, n)
        wn = (r0, r1, c0, c1)
        ref_hp = _hp(newest[r0:r1, c0:c1])
        del newest

        def one(y):
            f = idir / f"{t['id']}_{y}.npz"
            if f.exists():
                z = np.load(f, allow_pickle=True)
                if tuple(z["wn"]) == wn:
                    return y, z["arr"], json.loads(str(z["info"]))
            a, info = read_window(g, by_year[y], wn)
            if keep_img and a is not None:
                np.savez(f, arr=a, info=json.dumps(info), wn=np.array(wn))
            return y, a, info
        with ThreadPoolExecutor(3) as ex:
            got = {y: (a, info) for y, a, info in ex.map(one, years_old)}
        bad = [y for y, (a, info) in got.items() if a is None]
        if bad:
            raise RuntimeError(f"NAIP read failed for {bad}; tile left for a later pass")
        t_old = time.time() - t0 - t_new - t_detect
        for st in sites:
            st["stats"], st["water_px"], st["any_px"] = [], [], []
        for y in years_old:
            a, info = got.pop(y)
            if a is None:
                continue
            s = dict(info)
            s["shift"], s["shift_peak"] = coreg(ref_hp, a)
            if any(s["shift"]):
                a = np.roll(a, tuple(s["shift"]), axis=(0, 1))
            dd = snap_features(a.astype(np.float32), s["nir"], BLD[r0:r1, c0:c1])
            if dd["has_nir"]:
                # AZ 2010 / 2013 NAIP: pool water is barely darker than paving in NIR (relative NDWI ~0.2 on pools that
                # are open water in 2025 against ~0.85 on later flights), so the NDWI water test fails everywhere.
                # Such a flight is judged with the RGB-only rules instead (stricter colour test, no NDWI/NDVI).
                nd = [x["ndwi"] for x in (site_year(dd, st, (r0, c0))[0] for st in sites if st["now"][0]["water_frac"] >= 0.6)
                      if x and x["ndwi"] is not None]
                s["pool_ndwi_median"] = round(float(np.median(nd)), 3) if nd else None
                if len(nd) >= 8 and np.median(nd) < NIR_WEAK:
                    s["nir_ignored"] = True
                    dd = snap_features(a.astype(np.float32), False, BLD[r0:r1, c0:c1])
                    s["rgb_rule"] = rgb_rule_from_pools(dd, sites, (r0, c0), BLD[r0:r1, c0:c1])
            del a
            s["has_nir"] = dd["has_nir"]
            # NIR unusable and the pools' colour too close to neutral for an RGB rule: the flight is not judged
            s["unjudged"] = bool(s.get("nir_ignored") and not s.get("rgb_rule"))
            for st in sites:
                x, wp, ap = site_year(dd, st, (r0, c0)) if not s["unjudged"] else (None, 0, 0)
                st["stats"].append(x); st["water_px"].append(wp); st["any_px"].append(ap)
            snaps.append(s)
            del dd
        win_frac = (r1 - r0) * (c1 - c0) / n / n
    else:
        t_old, win_frac = 0.0, 0.0
        for st in sites:
            st["stats"], st["water_px"], st["any_px"] = [], [], []
    snaps.append(dict(ninfo, has_nir=ninfo["nir"], shift=[0, 0], shift_peak=1.0))
    for st in sites:
        x, wp, ap = st.pop("now")
        st["stats"].append(x); st["water_px"].append(wp); st["any_px"].append(ap)
    kept = []
    L = len(snaps) - 1
    for st in sites:
        xs = st["stats"]
        last = xs[L]
        old_hit = [i for i, x in enumerate(xs[:L]) if x and x["water_frac"] >= 0.4]
        old_any = [i for i, x in enumerate(xs[:L]) if x and (x["water_frac"] >= 0.4 or x["blue_frac"] >= 0.5)]
        part = any(x and x["water_frac"] >= 0.1 for x in xs)
        now_water = bool(last and last["water_frac"] >= 0.4)
        now_cover = bool(last and (last["blue_frac"] >= 0.5 or last["water_frac"] >= 0.1))
        # open water on the newest flight; or a pool-blue cover / partial water now and open water on an older flight;
        # or a blue cover now with some water once and blue/water on >= 3 older flights (solar cover)
        st["keep"] = now_water or (now_cover and len(old_hit) >= 1) or (now_cover and part and len(old_any) >= 3)
        hit = old_hit + ([L] if now_water else [])
        hit_any = old_any + ([L] if now_cover else [])
        wp = [st["water_px"][i] for i in hit] if len(hit) >= 2 else [st["any_px"][i] for i in hit_any]
        st["area_m2"] = float(np.median(wp)) * R * R if wp else st["core"].sum() * R * R
        if st["keep"] and MIN_M2 <= st["area_m2"] <= BIG_MAX_M2:
            kept.append(st)
            cands[st["cand_i"]]["kept"] = True

    # ownership: nearest Overture building (outbuildings < 100 m2 count for the nearest main building)
    mains = [(oid, p) for oid, p in bpolys if p.area >= 100]
    mtree = STRtree([p for _, p in mains]) if mains else None
    btree = STRtree([p for _, p in bpolys]) if bpolys else None

    def owner_key(j):
        oid, p = bpolys[j]
        if p.area >= 100:
            return oid
        if not mains:
            return oid
        return mains[int(mtree.nearest(p))][0]

    by_oid = {oid: p for oid, p in bpolys}
    out_sites = []
    for st in kept:
        pt = Point(st["x"], st["y"])
        own, bring, kind, ownership = None, None, None, None
        if btree is not None:
            near = btree.query(pt.buffer(60))
            ds = sorted((bpolys[int(j)][1].distance(pt), int(j)) for j in near)
            if ds:
                first_d, fj = ds[0]
                okey = owner_key(fj)
                ru = next((dd for dd, j in ds[1:] if owner_key(j) != okey), None)
                margin = (ru - first_d) if ru is not None else 99
                bp = by_oid[okey]
                c = bp.centroid
                blon, blat = g.ll(c.x, c.y)
                n_main = sum(1 for dd, j in ds if dd <= 25 and bpolys[j][1].area >= 100)
                own = {"method": OWNER_LABEL, "building_centroid": [round(float(blon), 6), round(float(blat), 6)],
                       "nearest_m": round(first_d, 1), "runner_up_m": round(ru, 1) if ru is not None else None,
                       "confidence": "medium" if margin >= 4 else "low",
                       "building_id": okey, "building_area_m2": round(bp.area)}
                bring = g.ring_ll(list(bp.exterior.coords))
                st["n_main_25m"] = n_main
        ring = PA.mask_ring(st["sl"], st["outline"])
        out_sites.append({"lon": round(st["lon"], 6), "lat": round(st["lat"], 6), "in_tile": True, "in_city": st["in_city"],
                          "area_m2": round(st["area_m2"], 1), "aspect": round(st["aspect"], 2), "fill": round(st["fill"], 2),
                          "ring": g.ring_ll(ring) if ring else None, "stats": st["stats"], "owner": own, "building_ring": bring,
                          "n_main_25m": st.get("n_main_25m", 0)})
    secs = time.time() - t0
    res = {"id": t["id"], "snapshots": [{k: s.get(k) for k in ("source", "licence", "gsd_m", "date", "year", "items", "nir", "has_nir",
                                                                "shift", "shift_peak", "pool_ndwi_median", "nir_ignored", "rgb_rule", "unjudged")} for s in snaps],
           "sites": out_sites, "candidates": len(sites), "rejected": rej, "dropped": len(sites) - len(kept),
           "buildings": len(bpolys), "secs": round(secs), "newest_secs": round(t_new), "old_secs": round(t_old),
           "detect_secs": round(t_detect), "old_window_frac": round(win_frac, 3)}
    (CACHE / "tiles").mkdir(exist_ok=True)
    tmp = tf.with_suffix(".tmp")
    json.dump(res, open(tmp, "w"), separators=(",", ":"), default=_np_default)
    os.replace(tmp, tf)
    if keep_img:
        json.dump({"candidates": cands}, open(idir / f"{t['id']}_cands.json", "w"))
    return t["id"], (f"{len(out_sites)} pools ({sum(s_['in_city'] for s_ in out_sites)} in city) of {len(sites)} sites / {len(cands)} cands, "
                     f"{len(snaps)} yrs, {res['secs']}s (newest {res['newest_secs']}s, older years {res['old_secs']}s, "
                     f"older window {win_frac:.2f} of tile)")


def _detect_safe(t, keep_img):
    try:
        return detect_tile(t, keep_img)
    except Exception as e:  # noqa: BLE001
        return t["id"], "FAILED " + repr(e)[:200] + " " + traceback.format_exc()[-400:]


def detect(tile_ids=None, workers=3, keep_img=False, finalize_every=0):
    tiles = json.load(open(CACHE / "tiles.json"))["tiles"]
    if tile_ids:
        tiles = [t for t in tiles if t["id"] in tile_ids]
    tiles = [t for t in tiles if t["buildings_in_tile"] > 0]
    todo = [t for t in tiles if not (CACHE / "tiles" / f"{t['id']}.json").exists()]
    todo.sort(key=lambda t: -t["buildings_in_tile"])
    log(f"detect: {len(tiles)} tiles with buildings, {len(tiles) - len(todo)} already done, {len(todo)} to run with {workers} workers")
    t0 = time.time()
    done = 0
    with ProcessPoolExecutor(workers) as ex:
        futs = [ex.submit(_detect_safe, t, keep_img) for t in todo]
        for f in as_completed(futs):
            tid, msg = f.result()
            done += 1
            el = time.time() - t0
            log(f"  [{done}/{len(todo)}] {tid}: {msg}   elapsed {el / 60:.1f} min, eta {el / done * (len(todo) - done) / 60:.0f} min")
            if finalize_every and done % finalize_every == 0:
                try:
                    finalize()
                except Exception as e:  # noqa: BLE001
                    log(f"  periodic finalize failed: {e!r}")


# ---------------------------------------------------------------- finalize: states with per-tile references -> web JSON
def finalize():
    from shapely.geometry import shape
    tiles = json.load(open(CACHE / "tiles.json"))["tiles"]
    data = {}
    for t in tiles:
        f = CACHE / "tiles" / f"{t['id']}.json"
        if f.exists():
            data[(t["tx"], t["ty"])] = json.load(open(f))
    years = sorted({s["year"] for d in data.values() for s in d["snapshots"]})
    yi = {y: i for i, y in enumerate(years)}
    for d in data.values():
        tyears = [s["year"] for s in d["snapshots"]]
        for st in d["sites"]:
            al = [None] * len(years)
            for y, x in zip(tyears, st["stats"]):
                al[yi[y]] = x
            st["ystats"] = al
            st["small"] = st["area_m2"] <= MAX_M2

    def window(tx, ty, r=1):
        return [st for dx in range(-r, r + 1) for dy in range(-r, r + 1) for st in data.get((tx + dx, ty + dy), {"sites": []})["sites"]
                if st["small"]]

    def refs_for(own, win, i):
        for pool_set, basis in ((own, "tile"), (win, "3x3 tiles")):
            good = [st["ystats"][i] for st in pool_set if st["ystats"][i] and st["ystats"][i]["water_frac"] > 0.6]
            if len(good) >= 4:
                return {"greenness": float(np.median([x["greenness"] for x in good])), "hue": float(np.median([x["hue"] or 0 for x in good])),
                        "greenness_q75": float(np.percentile([x["greenness"] for x in good], 75)), "n": len(good),
                        "basis": f"clean water this snapshot ({basis})"}
        good = [st["ystats"][i] for st in win if st["ystats"][i] and st["ystats"][i]["bright"] >= P.DARK]
        if len(good) >= 4:
            return {"greenness": float(np.median([x["greenness"] for x in good])), "hue": float(np.median([x["hue"] or 0 for x in good])),
                    "greenness_q75": float(np.percentile([x["greenness"] for x in good], 75)), "n": len(good), "basis": "all known pool sites (3x3 tiles)"}
        return None

    for (tx, ty), d in data.items():
        own = [st for st in d["sites"] if st["small"]]
        win = window(tx, ty)
        d["refs"] = [refs_for(own, win, i) for i in range(len(years))]
        for st in d["sites"]:
            st["states"] = [P.classify(x, r_) if x is not None else "no_data" for x, r_ in zip(st["ystats"], d["refs"])]
            st["states"] = [("dark" if z == "not_present" and x and x.get("blue_frac", 0) >= 0.3 else z)
                            for z, x in zip(st["states"], st["ystats"])]
    for (tx, ty), d in data.items():
        meds = [r_["greenness"] for r_ in d["refs"] if r_]
        ref_med = float(np.median(meds)) if len(meds) >= 3 else None
        d["cast"] = []
        for i in range(len(years)):
            judged = [st["states"][i] for st in d["sites"] if st["small"] and st["states"][i] in ("clean_blue", "turquoise", "green_algae")]
            if len(judged) < 6:
                judged = [st["states"][i] for st in window(tx, ty) if st["states"][i] in ("clean_blue", "turquoise", "green_algae")]
            share = sum(z == "green_algae" for z in judged) / max(len(judged), 1)
            shift = d["refs"][i]["greenness"] - ref_med if d["refs"][i] and ref_med is not None else 0.0
            d["cast"].append(len(judged) >= 6 and ((share > 0.25 and shift > 0.04) or share > 0.5))
    for (tx, ty), d in data.items():
        for st in d["sites"]:
            for i in range(len(years)):
                if d["cast"][i] and st["states"][i] == "green_algae":
                    st["states"][i] = "greenish_uncertain"
            wat = [i for i, z in enumerate(st["states"]) if z in WATER_STATES]
            st["first_i"] = wat[0] if wat else None
            for i in range(len(years)):
                x = st["ystats"][i] or {}
                if st["first_i"] is not None and i < st["first_i"] and st["states"][i] in ("covered_or_empty", "not_present", "green_algae") \
                        and x.get("water_frac", 0) < 0.1 and x.get("ndvi") is not None and x["ndvi"] > 0.15:
                    st["states"][i] = "not_present"
            if st["first_i"] is not None:
                for i in range(st["first_i"] + 1, len(years)):
                    if st["states"][i] == "not_present":
                        st["states"][i] = "filled_or_removed"
            st["confidence"] = round(min(0.35 + 0.12 * min(len(wat), 4) + (0.1 if st["fill"] > 0.8 else 0) + (0.05 if st["aspect"] < 3 else 0), 0.98), 2)

    snap_meta = {}
    for d in data.values():
        for s in d["snapshots"]:
            m = snap_meta.setdefault(s["year"], {"id": f"naip_{s['year']}", "source": "USDA NAIP", "dates": set(), "res_m": s["gsd_m"],
                                                 "nir": True, "licence": NAIP_LIC})
            m["dates"].add(s["date"]); m["nir"] = m["nir"] and bool(s["has_nir"]); m["res_m"] = max(m["res_m"], s["gsd_m"])
    snapshots = []
    for y in years:
        m = snap_meta[y]
        ds = sorted(m.pop("dates"))
        snapshots.append({**m, "date": ds[len(ds) // 2], "date_range": [ds[0], ds[-1]],
                          "judged_at_m": 0.5, "note": "0.3 m flight read at its 0.6 m overview" if m["res_m"] < 0.45 else None})
    sids = [s["id"] for s in snapshots]

    city = json.load(open(CACHE / "boundary.geojson"))["features"][0]
    sources = [{"name": "USDA NAIP aerial imagery (Microsoft Planetary Computer STAC 'naip')", "licence": NAIP_LIC,
                "url": "https://planetarycomputer.microsoft.com/dataset/naip"},
               {"name": "Overture Maps buildings", "licence": "ODbL 1.0 (OpenStreetMap-derived parts) / CDLA-Permissive-2.0",
                "url": "https://docs.overturemaps.org/attribution/"},
               {"name": f"US Census TIGER/Line 2024 Places (TIGERweb ACS2024 layer 28), Scottsdale city GEOID {GEOID}",
                "licence": "public domain (US Government work)", "url": TIGER}]
    licence_note = ("Pool outlines are detected water pixels on public-domain NAIP (no synthesized shapes). No parcel or assessor data "
                    "is used (Maricopa County / Scottsdale parcel licences are not open for commercial use): a pool's owner is the "
                    "nearest Overture building, a proximity test, not a lot line. Building rings: Overture Maps (ODbL - attribute and "
                    "share-alike for the building geometry). City boundary: Census TIGER (public domain). States describe the NAIP "
                    "capture day only, not how a pool is maintained.")
    OUT.mkdir(parents=True, exist_ok=True)
    totals = {"pools": 0, "residential": 0, "community": 0, "unknown": 0, "with_owner": 0, "owner_medium": 0, "owner_low": 0,
              "large_over_150m2": 0, "green_ever": 0, "green_now": 0, "latest_state": {}, "green_by_year": {}, "first_seen": {}}
    tiles_out = []
    for t in tiles:
        d = data.get((t["tx"], t["ty"]))
        if d is None:
            st_ = "skipped_no_buildings" if t.get("buildings_in_tile", 1) == 0 else "pending"
            tiles_out.append({"id": t["id"], "bbox": t["bbox"], "status": st_}); continue
        pools = []
        for st in sorted([s for s in d["sites"] if s["in_city"]], key=lambda s: (-s["lat"], s["lon"])):
            own = st["owner"]
            if st["area_m2"] > MAX_M2:
                kind, ownership, own = "community", "community / large pool (no owner)", None
            elif own is None or own["nearest_m"] > 30:
                kind, ownership = "unknown", "no building within 30 m"
                own = own if own and own["nearest_m"] <= 60 else None
            elif own["building_area_m2"] > 1500:
                kind, ownership = "community", "multi-unit / commercial building nearby"
            else:
                kind, ownership = "residential", "nearest house"
            if own:
                own = {k: own[k] for k in ("method", "building_centroid", "nearest_m", "runner_up_m", "confidence")}
            states = {sid: z for sid, z in zip(sids, st["states"])}
            last = next((z for z in reversed(st["states"]) if z != "no_data"), None)
            green = sorted({years[i] for i, z in enumerate(st["states"]) if z == "green_algae"})
            pools.append({"id": f"{t['id']}-{len(pools) + 1}", "ring": st["ring"], "area_m2": st["area_m2"], "centre": [st["lon"], st["lat"]],
                          "states": states, "latest_state": last, "green_years": green,
                          "first_seen": str(years[st["first_i"]]) if st["first_i"] is not None else None,
                          "confidence": st["confidence"], "owner": own, "building_ring": st["building_ring"] if own else None,
                          "kind": kind, "ownership": ownership})
        c = {"pools": len(pools), "residential": sum(p["kind"] == "residential" for p in pools),
             "community": sum(p["kind"] == "community" for p in pools), "unknown": sum(p["kind"] == "unknown" for p in pools),
             "with_owner": sum(p["owner"] is not None for p in pools),
             "owner_medium": sum(bool(p["owner"]) and p["owner"]["confidence"] == "medium" for p in pools),
             "owner_low": sum(bool(p["owner"]) and p["owner"]["confidence"] == "low" for p in pools),
             "large_over_150m2": sum(p["area_m2"] > MAX_M2 for p in pools), "green_ever": sum(bool(p["green_years"]) for p in pools),
             "green_now": sum(p["latest_state"] == "green_algae" for p in pools)}
        for k_ in c:
            totals[k_] += c[k_]
        for p in pools:
            totals["latest_state"][p["latest_state"]] = totals["latest_state"].get(p["latest_state"], 0) + 1
            for y in p["green_years"]:
                totals["green_by_year"][str(y)] = totals["green_by_year"].get(str(y), 0) + 1
            if p["first_seen"]:
                totals["first_seen"][p["first_seen"]] = totals["first_seen"].get(p["first_seen"], 0) + 1
        tile_doc = {"tile": t["id"], "bbox": t["bbox"], "area": NAME, "snapshots": sids,
                    "references": [{"snapshot": sid, "n": (r_ or {}).get("n", 0), "basis": (r_ or {}).get("basis"), "colour_cast": bool(cc)}
                                   for sid, r_, cc in zip(sids, d["refs"], d["cast"])],
                    "pools": pools, "counts": c}
        if pools:
            json.dump(tile_doc, open(OUT / f"{t['id']}.json", "w", encoding="utf-8"), separators=(",", ":"))
        else:
            (OUT / f"{t['id']}.json").unlink(missing_ok=True)
        tiles_out.append({"id": t["id"], "bbox": t["bbox"], "status": "done", "file": f"{t['id']}.json" if pools else None,
                          "counts": c, "secs": d.get("secs")})
    done = [t for t in tiles_out if t["status"] == "done"]
    totals["tiles_done"] = len(done)
    totals["tiles_skipped_no_buildings"] = sum(t["status"] == "skipped_no_buildings" for t in tiles_out)
    totals["tiles_total"] = len(tiles)
    totals["casts"] = {sid: sum(1 for d in data.values() if d["cast"][i]) for i, sid in enumerate(sids)}
    idx = {"name": NAME, "slug": AREA, "generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
           "boundary": {"source": "US Census TIGER/Line 2024 Places", "geoid": GEOID, "name": city["properties"]["NAME"],
                        "geometry": {"type": city["geometry"]["type"],
                                     "coordinates": _round_coords(city["geometry"]["coordinates"])}},
           "bbox": [round(v, 6) for v in shape(city["geometry"]).bounds], "tile_size_m": TILE,
           "tile_crs": "EPSG:32612 (UTM 12N), id = <E km>_<N km>",
           "tiles": tiles_out, "snapshots": snapshots, "sources": sources, "licence_note": licence_note,
           "owner_method": OWNER_LABEL + ": the Overture building nearest the pool (outbuildings < 100 m2 count for their nearest "
                           "main building); confidence medium when the next different owner is >= 4 m farther, else low",
           "method": "usa/research/pools_area_scottsdale.md", "totals": totals}
    json.dump(idx, open(OUT / "index.json", "w", encoding="utf-8"), separators=(",", ":"))
    log(f"finalize: {len(done)}/{len(tiles)} tiles, totals {json.dumps(totals)}")
    return idx


def _round_coords(c):
    if isinstance(c[0], (int, float)):
        return [round(c[0], 6), round(c[1], 6)]
    return [_round_coords(x) for x in c]


# ---------------------------------------------------------------- local accuracy check (never published)
def render(tile_ids):
    from PIL import Image, ImageDraw
    tiles = {t["id"]: t for t in json.load(open(CACHE / "tiles.json"))["tiles"]}
    for tid in tile_ids:
        t = tiles[tid]
        g = PA.Grid(t)
        fs = sorted((CACHE / "img").glob(f"{tid}_*.npz"))
        if not fs:
            log(f"render {tid}: no kept image"); continue
        a = np.load(fs[-1])["arr"][..., :3].astype(np.float32)
        lo, hi = np.percentile(a[a > 0], [1, 99.5])
        img = Image.fromarray(np.flipud(np.clip((a - lo) / (hi - lo) * 255, 0, 255).astype(np.uint8)))
        d = ImageDraw.Draw(img)
        n = g.n
        tf = OUT / f"{tid}.json"
        pools = json.load(open(tf))["pools"] if tf.exists() else []

        def px(lon, lat):
            x, y = g.local(lon, lat)
            return (float(x) + g.H) / R, n - (float(y) + g.H) / R
        cols = {"residential": (255, 0, 255), "community": (255, 160, 0), "unknown": (255, 255, 0)}
        letter = {"clean_blue": "B", "turquoise": "T", "green_algae": "G", "greenish_uncertain": "g", "covered_or_empty": "C",
                  "dark": "D", "filled_or_removed": "F", "not_present": "N", "no_data": "-"}
        fwd, inv = utm()
        sq = [inv.transform((t["tx"] + a_) * TILE, (t["ty"] + b_) * TILE) for a_, b_ in ((0, 0), (1, 0), (1, 1), (0, 1), (0, 0))]
        d.line([px(*c) for c in sq], fill=(255, 0, 0), width=1)
        cf = CACHE / "img" / f"{tid}_cands.json"
        if cf.exists():
            for c_ in json.load(open(cf))["candidates"]:
                if not c_["kept"]:
                    x, y = px(c_["lon"], c_["lat"])
                    d.ellipse((x - 5, y - 5, x + 5, y + 5), outline=(0, 255, 255))
        for k_, p in enumerate(pools, start=1):
            if p["ring"]:
                d.line([px(*c) for c in p["ring"]], fill=cols[p["kind"]], width=2)
                x, y = px(*p["centre"])
                d.text((x + 9, y - 6), f"{k_}{letter.get(p['latest_state'], '?')}", fill=(255, 255, 255))
                if p["owner"]:
                    bx, by = px(*p["owner"]["building_centroid"])
                    d.line([(x, y), (bx, by)], fill=(0, 255, 0) if p["owner"]["confidence"] == "medium" else (255, 80, 80), width=1)
        img.save(CACHE / f"render_{tid}_full.png")
        h = n // 2
        for nm, (x0, y0) in {"nw": (0, 0), "ne": (h, 0), "sw": (0, h), "se": (h, h)}.items():
            img.crop((x0, y0, x0 + h, y0 + h)).save(CACHE / f"render_{tid}_{nm}.png")
        log(f"render {tid}: {len(pools)} pools drawn on {fs[-1].name}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prep", "detect", "finalize", "render", "all"])
    ap.add_argument("--tiles", nargs="*")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--keep-img", action="store_true")
    ap.add_argument("--finalize-every", type=int, default=0)
    a = ap.parse_args()
    if a.cmd in ("prep", "all"):
        prep()
    if a.cmd in ("detect", "all"):
        detect(a.tiles, a.workers, a.keep_img, a.finalize_every)
    if a.cmd in ("finalize", "all"):
        finalize()
    if a.cmd == "render":
        render(a.tiles)


if __name__ == "__main__":
    main()
