#!/usr/bin/env python3
"""
FuelState retrieval pipeline
============================

Pulls a real Sentinel-2 surface-reflectance composite over the Los Angeles
domain, derives NDVI / NDII / live fuel moisture, pulls live fire weather from
Open-Meteo, combines them into a fire-risk grid, and writes `fuelstate_data.json`.

Drop that JSON next to `fuelstate-live.html` (same folder, e.g. your GitHub
Pages repo) and the page swaps its in-browser model surface for the real
satellite-derived fuel field automatically. The weather stays live in the page.

This is the half that cannot run inside a static web page, because Sentinel-2
access needs an authenticated Earth Engine / Copernicus session. Run it once
locally, commit the JSON, and the deployed page shows real data.

Run
---
    pip install earthengine-api requests
    earthengine authenticate            # one time, uses your Google/EE account
    python fuelstate_pipeline.py --date 2025-01-07

The retrieval here uses the same transparent empirical NDVI/NDII relation the
web tool documents. For production you replace `lfmc_from_indices` with a model
trained on the Globe-LFMC database (a temporal CNN or RNN over multi-date
reflectance). Nothing else in the pipeline changes: same grid, same weather,
same combiner, same export.
"""

import argparse
import datetime
import json
import math
import os
import sys

import requests

# --------------------------------------------------------------------------
# Domain. These MUST match the constants in fuelstate-live.html so the grid
# lines up cell-for-cell when the page loads the export.
# --------------------------------------------------------------------------
BBOX = dict(lonMin=-119.05, lonMax=-117.65, latMin=33.70, latMax=34.55)
GW, GH = 128, 86

# --------------------------------------------------------------------------
# Science. Identical formulas to the web tool.
# --------------------------------------------------------------------------
def esat(t_c):                       # saturation vapour pressure, hPa
    return 6.112 * math.exp(17.67 * t_c / (t_c + 243.5))

def vpd(t_c, rh):                    # vapour pressure deficit, hPa
    return esat(t_c) * (1 - rh / 100.0)

def fuel_gate(lfmc):                 # -> 1 as fuel dries below ~79%
    return 1.0 / (1.0 + math.exp(-(79 - lfmc) / 12.0))

def wx_gate(hdw):                    # -> 1 as fire weather goes extreme
    return 1.0 / (1.0 + math.exp(-(hdw - 250) / 120.0))

def risk_of(lfmc, hdw):
    return 100.0 * fuel_gate(lfmc) * wx_gate(hdw)

def lfmc_from_indices(ndvi, ndii):
    """Empirical live fuel moisture retrieval (Chuvieco / Yebra lineage).

    Swap this single function for a Globe-LFMC-trained temporal model in
    production. The web tool documents the same relation.
    """
    val = 36.0 + 226.0 * ndii + 120.0 * ndvi
    return max(40.0, min(260.0, val))


# --------------------------------------------------------------------------
# Live fire weather from Open-Meteo (keyless, no auth).
# --------------------------------------------------------------------------
def daily_fire_weather(lat, lon, date):
    today = datetime.date.today()
    target = datetime.date.fromisoformat(date)
    host = (
        "https://archive-api.open-meteo.com/v1/archive"
        if (today - target).days > 6
        else "https://api.open-meteo.com/v1/forecast"
    )
    params = dict(
        latitude=round(lat, 3),
        longitude=round(lon, 3),
        hourly="temperature_2m,relative_humidity_2m,wind_speed_10m",
        wind_speed_unit="ms",
        timezone="auto",
        start_date=date,
        end_date=date,
    )
    resp = requests.get(host, params=params, timeout=30)
    resp.raise_for_status()
    hourly = resp.json()["hourly"]

    best = None
    for t_c, rh, ws in zip(
        hourly["temperature_2m"],
        hourly["relative_humidity_2m"],
        hourly["wind_speed_10m"],
    ):
        if None in (t_c, rh, ws):
            continue
        v = vpd(t_c, rh)
        hdw = v * ws
        if best is None or hdw > best["hdw"]:
            best = dict(hdw=hdw, vpd=v, t=t_c, rh=rh, ws=ws)
    if best is None:
        raise RuntimeError("Open-Meteo returned an empty hourly series")
    return best


# --------------------------------------------------------------------------
# Real Sentinel-2 retrieval via Earth Engine.
# --------------------------------------------------------------------------
def init_ee(project=None):
    """Initialize Earth Engine, using a Cloud project when one is provided.

    Current Earth Engine requires a Cloud project at init; pass it via
    --ee-project or the EE_PROJECT env var. Falls back to a plain
    ee.Initialize() when no project is given (works for legacy setups).
    """
    import ee

    if project:
        ee.Initialize(project=project)
    else:
        ee.Initialize()
    return ee


def retrieve_indices_grid(date, window_days=24):
    import ee

    geom = ee.Geometry.Rectangle(
        [BBOX["lonMin"], BBOX["latMin"], BBOX["lonMax"], BBOX["latMax"]]
    )
    d = ee.Date(date)
    col = (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(geom)
        .filterDate(d.advance(-window_days, "day"), d.advance(window_days, "day"))
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 45))
    )

    def mask_clouds(img):
        # SCL classes: 3 cloud shadow, 8/9 cloud med/high, 10 cirrus, 11 snow
        scl = img.select("SCL")
        good = (
            scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11))
        )
        return img.updateMask(good)

    comp = col.map(mask_clouds).median()
    red = comp.select("B4").divide(10000)
    nir = comp.select("B8").divide(10000)
    swir = comp.select("B11").divide(10000)
    ndvi = nir.subtract(red).divide(nir.add(red)).rename("NDVI")
    ndii = nir.subtract(swir).divide(nir.add(swir)).rename("NDII")

    # Reproject to a coarse grid roughly GW px wide so sampleRectangle returns
    # a small (~GW x GH) array instead of millions of native 10 m pixels.
    mid_lat = (BBOX["latMin"] + BBOX["latMax"]) / 2.0
    width_m = (BBOX["lonMax"] - BBOX["lonMin"]) * 111320 * math.cos(math.radians(mid_lat))
    scale = max(60.0, width_m / GW)

    stack = ndvi.addBands(ndii).reproject(crs="EPSG:4326", scale=scale)
    rect = stack.sampleRectangle(region=geom, defaultValue=-9999)
    ndvi_arr = rect.get("NDVI").getInfo()  # 2D list, row 0 = north
    ndii_arr = rect.get("NDII").getInfo()
    return ndvi_arr, ndii_arr


def resample_to_grid(arr, gw, gh):
    """Nearest-neighbour resample a 2D list to gw x gh."""
    h = len(arr)
    w = len(arr[0]) if h else 0
    out = []
    for j in range(gh):
        sj = min(h - 1, int(j / gh * h)) if h else 0
        row = []
        for i in range(gw):
            si = min(w - 1, int(i / gw * w)) if w else 0
            row.append(arr[sj][si])
        out.append(row)
    return out


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="FuelState satellite retrieval pipeline")
    ap.add_argument("--date", default="2025-01-07", help="YYYY-MM-DD")
    ap.add_argument("--out", default="fuelstate_data.json")
    ap.add_argument("--no-ee", action="store_true", help="weather only, skip Earth Engine")
    ap.add_argument(
        "--ee-project",
        default=os.environ.get("EE_PROJECT"),
        help="Earth Engine Cloud project id (or set EE_PROJECT). Current EE requires this.",
    )
    args = ap.parse_args()

    lat_c = (BBOX["latMin"] + BBOX["latMax"]) / 2.0
    lon_c = (BBOX["lonMin"] + BBOX["lonMax"]) / 2.0

    print(f"[weather] live fire weather for {lat_c:.3f},{lon_c:.3f} on {args.date} ...")
    fw = daily_fire_weather(lat_c, lon_c, args.date)
    print(
        f"[weather] peak HDW {fw['hdw']:.0f} "
        f"(T {fw['t']:.0f}C  RH {fw['rh']:.0f}%  wind {fw['ws'] * 2.237:.0f} mph)"
    )

    lfmc_grid = ndvi_grid = risk_grid = None
    ee_ready = False
    if not args.no_ee:
        try:
            tag = f" (project {args.ee_project})" if args.ee_project else ""
            print(f"[ee] initializing Earth Engine{tag} ...")
            init_ee(args.ee_project)
            ee_ready = True
        except Exception as exc:  # noqa: BLE001
            print(
                "\n[ee] Earth Engine could not initialize: "
                f"{exc}\n"
                "      To enable the real satellite fuel layer, run:\n"
                "          earthengine authenticate\n"
                "      then pass your EE-enabled Cloud project id, e.g.:\n"
                "          python fuelstate_pipeline.py --date "
                f"{args.date} --ee-project <my EE-enabled project id>\n"
                "      (or set EE_PROJECT). Writing weather-only export for now.\n",
                file=sys.stderr,
            )

    if ee_ready:
        try:
            print("[ee] building Sentinel-2 median composite and retrieving LFMC ...")
            ndvi_arr, ndii_arr = retrieve_indices_grid(args.date)
            ndvi_g = resample_to_grid(ndvi_arr, GW, GH)
            ndii_g = resample_to_grid(ndii_arr, GW, GH)
            lfmc_grid, ndvi_grid, risk_grid = [], [], []
            for j in range(GH):
                lr, nr, rr = [], [], []
                for i in range(GW):
                    nd = ndvi_g[j][i]
                    ni = ndii_g[j][i]
                    if nd is None or ni is None or nd <= -9990 or ni <= -9990:
                        lr.append(None); nr.append(None); rr.append(None)
                        continue
                    lf = lfmc_from_indices(nd, ni)
                    lr.append(round(lf, 1))
                    nr.append(round(nd, 3))
                    rr.append(round(risk_of(lf, fw["hdw"]), 1))
                lfmc_grid.append(lr); ndvi_grid.append(nr); risk_grid.append(rr)
            print(f"[ee] retrieved real {GW}x{GH} LFMC grid")
        except Exception as exc:  # noqa: BLE001
            print(f"[ee] skipped ({exc}); writing weather-only export", file=sys.stderr)

    out = dict(
        meta=dict(
            generated=datetime.datetime.utcnow().isoformat() + "Z",
            source="Sentinel-2 SR (Copernicus) + Open-Meteo reanalysis",
            retrieval="empirical NDVI/NDII; production = Globe-LFMC-trained temporal model",
        ),
        bbox=BBOX,
        grid=dict(w=GW, h=GH),
        date=args.date,
        weather=dict(
            hdw=round(fw["hdw"], 1), vpd=round(fw["vpd"], 2),
            t=fw["t"], rh=fw["rh"], ws=fw["ws"],
        ),
        lfmc=lfmc_grid,
        ndvi=ndvi_grid,
        risk=risk_grid,
    )
    with open(args.out, "w") as f:
        json.dump(out, f)
    n_real = sum(1 for row in (lfmc_grid or []) for v in row if v is not None)
    print(f"[done] wrote {args.out}  ({n_real} real fuel cells)")
    print("       commit it next to fuelstate-live.html and the page loads it on open.")


if __name__ == "__main__":
    main()
