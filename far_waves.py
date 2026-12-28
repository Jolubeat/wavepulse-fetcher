"""
Sea for the far days (day 9 to day 15) of the WavePulse forecast (owner, 2026-12-28: "we promise 16 days and only give the
sea for a week"). Source: ECMWF open data, wave ENSEMBLE (stream waef, 50 runs of the same model), CC BY 4.0, read from
ECMWF's public copy on Google Cloud. 0 Open-Meteo requests.

Why the ensemble and not one run: measured 2026-12-28 (validation/longo_prazo) against the model's own later analysis at
2 262 sea cells next to beaches: at day 14 one run is within 0.3 m / 20 % of the sea 54 % of the time, the mean of the runs 61 %.

For every sea cell within two cells of land: for each LOCAL day (06-20 h, sun time of the longitude), the daylight mean of
each run, then hs = mean of the runs, lo/hi = the 10th and 90th percentile of the runs, per = peak period, tm = mean period and
dir = direction, weighted by energy. Nothing is extrapolated here: a day without a daylight step, or with too few runs, is "no data".

Output, blocks of 30 x 30 degrees (b = row*12 + column, row 0 = 90N..60N, column 0 = 0..30E), gzip JSON, key far/<b>:
  {run, dates:[...], cell: base64 uint32 (row*1440+col of the 0.25 grid from 90N 180W), hs, lo, hi (0.05 m), per, tm (0.2 s),
   dir (2 degrees, from)}  each uint8, days x cells, 255 = no data.
Runs on GitHub Actions. Needs INGEST_TOKEN. For a test: RUNS=4 (fewer runs), DRY=<folder> (writes files, sends nothing).
"""
import base64, datetime as dt, gzip, json, os, sys, time, urllib.request
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import grib

SERVER = os.environ.get("WAVEPULSE_SERVER", "https://wavepulse.yoga-app.workers.dev").rstrip("/")
TOKEN, DRY = os.environ.get("INGEST_TOKEN", ""), os.environ.get("DRY", "")
RUNS = int(os.environ.get("RUNS", "50"))
BASE = "https://storage.googleapis.com/ecmwf-open-data"
UA = {"User-Agent": "WavePulse far days (free non-commercial beach forecast)"}
FIRST, DAYS = 9, 7
STEPS = list(range(204, 361, 6))
NEED = 0.8  # share of the runs that must have answered


def get(url, rng=None, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **({"Range": rng} if rng else {})}), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404: return None
        except OSError:
            pass
        time.sleep(2 * (k + 1))
    return None


def base(run, step):
    return f"{BASE}/{run:%Y%m%d}/{run:%H}z/ifs/0p25/waef/{run:%Y%m%d%H}0000-{step}h-waef-ef"


def newest_run():
    now = dt.datetime.now(dt.timezone.utc)
    r = now.replace(hour=now.hour // 12 * 12, minute=0, second=0, microsecond=0)
    for _ in range(4):
        if get(base(r, 360) + ".index", tries=2): return r
        r -= dt.timedelta(hours=12)
    sys.exit("no ECMWF wave ensemble available")


def coast(g):
    gr = grib.ler_grelha(g)
    if (gr.ni, gr.nj) != (1440, 721): sys.exit("unexpected grid")
    sea = gr.mar.reshape(gr.nj, gr.ni)
    near = np.zeros_like(sea)
    for a in range(-2, 3):
        for b in range(-2, 3): near |= np.roll(np.roll(~sea, a, 0), b, 1)
    lat = gr.la1 - np.arange(gr.nj) * gr.dj
    cells = np.flatnonzero((sea & near & (np.abs(lat)[:, None] <= 72)).ravel())
    lon = (gr.lo1 + (cells % gr.ni) * gr.di + 180) % 360 - 180
    return cells, lat[cells // gr.ni], lon


def one_step(a):
    """All runs of one step: hs per run and cell, plus the energy-weighted sums of period and direction over the runs."""
    run, step, cells = a
    ix = get(base(run, step) + ".index")
    if not ix: return step, None
    want = {}
    for x in map(json.loads, ix.decode().splitlines()):
        if x["param"] in ("swh", "pp1d", "mwp", "mwd") and x.get("number") and int(x["number"]) <= RUNS:
            want.setdefault(int(x["number"]), {})[x["param"]] = (x["_offset"], x["_length"])
    hs = np.full((RUNS, len(cells)), np.nan, np.float32)
    ps, pw, s, c, ts, tw = (np.zeros(len(cells)) for _ in range(6))
    cl = cells.tolist()
    for m, f in want.items():
        try:
            v = {}
            for p in ("swh", "pp1d", "mwp", "mwd"):
                b = get(base(run, step) + ".grib2", f"bytes={f[p][0]}-{f[p][0] + f[p][1] - 1}")
                v[p] = grib.valores(b, cl)
        except Exception as e:
            print("run", m, "step", step, "left out:", str(e)[:80], flush=True); continue
        hs[m - 1] = v["swh"]
        w = np.nan_to_num(v["swh"]) ** 2
        ok = np.isfinite(v["pp1d"]) & (v["pp1d"] > 0)
        ps += np.where(ok, w * np.nan_to_num(v["pp1d"]), 0); pw += np.where(ok, w, 0)
        ok = np.isfinite(v["mwp"]) & (v["mwp"] > 0)
        ts += np.where(ok, w * np.nan_to_num(v["mwp"]), 0); tw += np.where(ok, w, 0)
        r = np.radians(np.nan_to_num(v["mwd"])); s += w * np.sin(r); c += w * np.cos(r)
    return step, (hs, ps, pw, s, c, ts, tw)


def days(run, cells, lon, steps):
    K = len(cells)
    off = np.round(lon / 15)
    tot, ps, pw, s, c, ts, tw = np.zeros((DAYS, RUNS, K), np.float32), *(np.zeros((DAYS, K)) for _ in range(6))
    n = np.zeros((DAYS, RUNS, K), np.uint8)
    for step, r in steps:
        if r is None: continue
        local = run.hour + step + off
        d, h = (local // 24).astype(int) - FIRST, local % 24
        for k in range(DAYS):
            q = np.flatnonzero((d == k) & (h >= 6) & (h <= 20))
            if not len(q): continue
            x = r[0][:, q]; good = np.isfinite(x)
            tot[k][:, q] += np.where(good, x, 0); n[k][:, q] += good
            for acc, v in zip((ps, pw, s, c, ts, tw), r[1:]): acc[k][q] += v[q]
    with np.errstate(all="ignore"):
        mean = np.where(n >= 1, tot / n, np.nan)
        runs = np.isfinite(mean).sum(1)
        ok = runs >= NEED * RUNS
        hs = np.where(ok, np.nanmean(np.where(ok[:, None], mean, 0), 1), np.nan)
        lo, hi = np.nanpercentile(np.where(ok[:, None], mean, 0), [10, 90], axis=1)
        out = {"hs": hs, "lo": np.where(ok, lo, np.nan), "hi": np.where(ok, hi, np.nan),
               "per": np.where(ok & (pw > 0), ps / pw, np.nan),
               "tm": np.where(ok & (tw > 0), ts / tw, np.nan),
               "dir": np.where(ok & (np.hypot(s, c) > 0), np.degrees(np.arctan2(s, c)) % 360, np.nan)}
    return out


def u8(a, k, top=254):
    return np.where(np.isfinite(a), np.clip(np.round(np.nan_to_num(a) * k), 0, top), 255).astype("uint8")


def put(key, obj):
    body = gzip.compress(json.dumps(obj, separators=(",", ":")).encode())
    if DRY:
        os.makedirs(DRY, exist_ok=True)
        open(os.path.join(DRY, key.replace("/", "_") + ".json"), "wb").write(gzip.decompress(body)); return len(body)
    req = urllib.request.Request(f"{SERVER}/api/ingest/{key}", data=body, method="PUT",
                                 headers={**UA, "X-Ingest-Token": TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r: r.read()
    return len(body)


def main():
    if not TOKEN and not DRY: sys.exit("INGEST_TOKEN missing")
    t = time.time(); run = newest_run(); print("run", run, flush=True)
    x = next(x for x in map(json.loads, get(base(run, 360) + ".index").decode().splitlines()) if x["param"] == "swh")
    cells, lat, lon = coast(get(base(run, 360) + ".grib2", f"bytes={x['_offset']}-{x['_offset'] + x['_length'] - 1}"))
    # Two workers per core: half of the time is waiting for the network.
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", 2 * (os.cpu_count() or 2)))) as ex:
        steps = list(ex.map(one_step, [(run, s, cells) for s in STEPS]))
    bad = [s for s, r in steps if r is None]
    print(len(cells), "cells;", len(steps) - len(bad), "steps;", "missing:", bad, round(time.time() - t), "s", flush=True)
    if len(bad) > 4: sys.exit("too many steps missing: the last good files stay")
    out = days(run, cells, lon, steps)
    enc = {"hs": u8(out["hs"], 20), "lo": u8(out["lo"], 20), "hi": u8(out["hi"], 20), "per": u8(out["per"], 5), "tm": u8(out["tm"], 5), "dir": np.where(np.isfinite(out["dir"]), u8(np.nan_to_num(out["dir"]), .5) % 180, 255).astype("uint8")}
    dates = [(run + dt.timedelta(days=FIRST + k)).strftime("%Y-%m-%d") for k in range(DAYS)]
    b64 = lambda a: base64.b64encode(a.tobytes()).decode()
    lon360, size, blocks = lon % 360, 0, 0
    for b in range(72):
        top, left = 90 - 30 * (b // 12), 30 * (b % 12)
        # A little over the edge, so a beach near it still finds its nearest sea.
        q = np.flatnonzero((lat <= top + .75) & (lat >= top - 30.75) & (((lon360 - left + .75) % 360) <= 31.5))
        if not len(q): continue
        size += put(f"far/{b}", {"run": run.strftime("%Y-%m-%dT%HZ"), "dates": dates, "cell": b64(cells[q].astype("<u4")), **{k: b64(v[:, q]) for k, v in enc.items()}})
        blocks += 1
    seen = np.isfinite(out["hs"]).mean(1)
    print(blocks, "blocks", size // 1024, "KB;", {d: round(float(x), 2) for d, x in zip(dates, seen)}, round(time.time() - t), "s")


if __name__ == "__main__": main()
