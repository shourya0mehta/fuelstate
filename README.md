# FuelState — live fire-weather + satellite fuel moisture

A two-part fire-risk tool for the Los Angeles region. Live fire **weather** is
always computed in the browser from keyless Open-Meteo reanalysis. The **fuel**
layer (live fuel moisture, LFMC) is the part a static page can't fetch itself —
it needs an authenticated Sentinel-2 / Earth Engine session — so it's produced
offline by a Python pipeline and committed as a JSON the page loads on open.

## The two pieces

| File | What it is |
| --- | --- |
| `index.html` (`fuelstate-live.html`) | Self-contained web tool. Pulls **live** Open-Meteo weather for any point/date, computes VPD / HDW / FFWI, and renders the fire-risk surface. If `fuelstate_data.json` is present next to it, it swaps its built-in chaparral climatology fuel model for the real satellite-derived field and shows a "real Sentinel-2" badge. |
| `fuelstate_pipeline.py` | Offline retrieval. Pulls a real Sentinel-2 surface-reflectance composite over the LA domain via Google Earth Engine, derives NDVI / NDII / LFMC, pulls live fire weather, and writes `fuelstate_data.json`. |
| `fuelstate_data.json` | The committed satellite fuel export the page auto-loads. |

The page and pipeline share the exact same domain (`BBOX`), grid (`128×86`), and
formulas, so the export lines up cell-for-cell.

> The page works **without** the pipeline. With no `fuelstate_data.json`, it
> still runs on its built-in chaparral fuel climatology plus live weather — you
> just don't get the real satellite fuel layer or its badge.

## Regenerating the satellite fuel data

You need a Google Earth Engine account and a Cloud project with the Earth Engine
API enabled.

```bash
# 1. Install dependencies into a virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Authenticate once (opens a browser)
earthengine authenticate

# 3. Run the retrieval — pass your EE-enabled Cloud project id
python fuelstate_pipeline.py --date 2025-01-07 --ee-project YOUR_PROJECT_ID
#   or:  EE_PROJECT=YOUR_PROJECT_ID python fuelstate_pipeline.py --date 2025-01-07
```

This writes/overwrites `fuelstate_data.json`. Commit it next to `index.html` and
the deployed page picks it up automatically.

Useful flags:

- `--date YYYY-MM-DD` — target date for the composite + weather (default `2025-01-07`).
- `--ee-project ID` / `EE_PROJECT` env var — your EE-enabled Cloud project (required by current Earth Engine).
- `--no-ee` — skip Earth Engine entirely and write a weather-only export.
- `--out PATH` — output path (default `fuelstate_data.json`).

If `ee.Initialize` fails, the pipeline prints exactly what to do: run
`earthengine authenticate` and pass `--ee-project <your EE-enabled project id>`.

## Running locally

The page fetches `fuelstate_data.json` over HTTP, so **serve the folder** —
opening the file directly (`file://`) blocks the fetch.

```bash
python -m http.server 8000
# open http://localhost:8000/index.html   (or fuelstate-live.html before deploy)
```

## Deployment

Deployed as a static site on GitHub Pages. `index.html` is the site root; the
loader uses a relative path so the committed `fuelstate_data.json` loads
unchanged. An empty `.nojekyll` file tells Pages to serve the JSON and assets
untouched.

## Credentials

Earth Engine credentials live in `~/.config/earthengine/` and are **never**
committed (see `.gitignore`). The live weather needs no key.
