"""Files for the big map of WavePulse. Contains modified ECMWF open data, CC BY 4.0. Needs INGEST_TOKEN."""
import base64, datetime as dt, gzip, json, os, struct, sys, time, urllib.error, urllib.request
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import grib

SERVER = os.environ.get("WAVEPULSE_SERVER", "https://wavepulse.yoga-app.workers.dev").rstrip("/")
TOKEN, DRY = os.environ.get("INGEST_TOKEN", ""), os.environ.get("DRY", "")
PAST, AHEAD = int(os.environ.get("PAST", "72")), int(os.environ.get("AHEAD", "168"))
BASE = "https://storage.googleapis.com/ecmwf-open-data"
UA = {"User-Agent": "WavePulse map in time (free non-commercial beach forecast)"}
K_WIND, H = 1, dt.timedelta(hours=1)
NX, NY = 1440, 721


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


def base(run, step, kind):
    return f"{BASE}/{run:%Y%m%d}/{run:%H}z/ifs/0p25/{kind}/{run:%Y%m%d%H}0000-{step}h-{kind}-fc"


def newest_run():
    now = dt.datetime.now(dt.timezone.utc)
    r = now.replace(hour=now.hour // 12 * 12, minute=0, second=0, microsecond=0)
    for _ in range(4):
        if all(get(base(r, AHEAD // 6 * 6, k) + ".index", tries=2) for k in ("wave", "oper")): return r
        r -= 12 * H
    sys.exit("no ECMWF run available")


def field(run, step, kind, name):
    """One field, north to south, longitude from 0. NaN where the model has nothing."""
    ix = get(base(run, step, kind) + ".index")
    x = next(j for j in map(json.loads, ix.decode().splitlines()) if j["param"] == name and j["levtype"] == "sfc")
    g = get(base(run, step, kind) + ".grib2", f"bytes={x['_offset']}-{x['_offset'] + x['_length'] - 1}")
    s = grib.seccoes(g)
    if s[6][5] == 255:
        full = b"\xff" * -(-NX * NY // 8)
        s[6] = struct.pack(">IBB", 6 + len(full), 6, 0) + full
        g = g[:16] + b"".join(s[k] for k in sorted(s)) + b"7777"
    gr = grib.Grelha(s[3], s[6])
    if (gr.ni, gr.nj) != (NX, NY): raise ValueError("unexpected grid")
    v = grib.valores(g, list(range(NX * NY))).reshape(NY, NX)
    return np.roll(v, -round((-gr.lo1 % 360) / gr.di), 1)


def mean(v, n):
    """Mean of the cells with a value around every n-th point (window n + 1, the outer ones count half)."""
    ok = np.isfinite(v); w = np.ones(n + 1); w[0] = w[-1] = .5
    def smooth(a):
        a = sum(k * np.roll(a, i - n // 2, 1) for i, k in enumerate(w))
        p = np.pad(a, ((n // 2, n // 2), (0, 0)))
        return sum(k * p[i:i + NY] for i, k in enumerate(w))[::n, ::n]
    a, m = smooth(np.where(ok, v, 0.0)), smooth(ok.astype(float))
    return np.where(m > .01, a / np.maximum(m, .01), np.nan)


def nearest(ok):
    """For every point, the index of a nearest one that has a value (ring by ring, sideways round the world), and how many rings away."""
    ny, nx = ok.shape
    who = np.where(ok, np.arange(ny * nx).reshape(ny, nx), -1); far = np.where(ok, 0, 255); ring = 0
    while (who < 0).any() and ring < 400:
        ring += 1; new = who.copy()
        up, down = np.full_like(who, -1), np.full_like(who, -1)
        up[1:], down[:-1] = who[:-1], who[1:]
        for near in (np.roll(who, 1, 1), np.roll(who, -1, 1), up, down): new = np.where(new < 0, near, new)
        far[(who < 0) & (new >= 0)] = min(ring, 254); who = new
    return who.ravel(), far


def pack(layers):
    out = b""
    for q in layers:
        q = np.rint(q).astype(int); p = q.copy(); p[:, 1:] -= q[:, :-1]
        out += (p % 256).astype("u1").tobytes()
    return base64.b64encode(out).decode()


bits = lambda m: base64.b64encode(np.packbits(m).tobytes()).decode()


def one(a):
    """One hour of one kind, ready to pack. None when a field is missing."""
    kind, run, step = a
    try:
        if kind == "w": return a, [np.clip(np.rint(mean(field(run, step, "oper", p), 4) * K_WIND), -127, 127) for p in ("10u", "10v")]
        if kind == "k": return a, field(run, step, "oper", "skt")
        h, p, d = (field(run, step, "wave", x) for x in ("swh", "pp1d", "mwd"))
        r = np.radians(d); h, p, s, c = (mean(x, 4) for x in (h, p, np.sin(r), np.cos(r)))
        who, far = nearest(np.isfinite(h) & np.isfinite(p) & np.isfinite(s))
        h, p, s, c = (x.ravel()[who].reshape(x.shape) for x in (h, p, s, c))
        turn = np.rint(np.degrees(np.arctan2(s, c)) % 360 / 360 * 64) % 64
        return a, [np.clip(np.rint(h * 10), 0, 255), turn, np.clip(np.rint(p * 2), 0, 255), far <= 2]
    except Exception as e:
        print("missing", kind, run, step, str(e)[:90], flush=True); return a, None


def put(key, obj):
    body = gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), 9)
    if DRY:
        os.makedirs(DRY, exist_ok=True)
        open(os.path.join(DRY, key.replace("/", "_") + ".json"), "wb").write(gzip.decompress(body)); return len(body)
    req = urllib.request.Request(f"{SERVER}/api/ingest/{key}", data=body, method="PUT",
                                 headers={**UA, "X-Ingest-Token": TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r: r.read()
    return len(body)


def known():
    b = get(f"{SERVER}/api/nd/map/index")
    try: return json.loads(gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b)
    except Exception: return {}


def main():
    if not TOKEN and not DRY: sys.exit("INGEST_TOKEN missing")
    t0 = time.time(); run = newest_run(); old = known(); print("run", run, "| before:", old.get("run"), flush=True)
    name = lambda t: t.strftime("%Y%m%d%H")
    halves = [run + 12 * k * H for k in range(-PAST // 12, AHEAD // 12)]
    todo, have = [], {"s": {}, "w": {}}
    for half in halves:
        r = min(run, half)
        for kind in "sw":
            if half < run and name(half) in old.get(kind, {}): have[kind][name(half)] = old[kind][name(half)]; continue
            for k in range(0, 12, 6 if kind == "s" or half - r >= 144 * H else 3):
                todo.append((kind, r, round((half - r) / H) + k))
    print(len(todo), "hours to make", flush=True)
    done, sizes, bad = {}, {"s": 0, "w": 0}, 0
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", 2 * (os.cpu_count() or 2)))) as ex:
        for (kind, r, step), v in ex.map(one, todo): done.setdefault((kind, name((r + step * H).replace(hour=(r + step * H).hour // 12 * 12))), []).append((r, step, v))
        ice = [v for _, v in ex.map(one, [("k", run, s) for s in (0, 6, 12, 18)])]
        land = field(run, 0, "oper", "lsm")
    print("read in", round(time.time() - t0), "s", flush=True)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%MZ")
    for (kind, half), hours in done.items():
        good = [(r, s, v) for r, s, v in hours if v is not None]; bad += len(hours) - len(good)
        if not good: continue
        o = {"run": iso(good[0][0]), "t": [iso(r + s * H) for r, s, _ in good]}
        if kind == "w": o |= {"k": K_WIND, "u": pack([v[0] for *_, v in good]), "v": pack([v[1] for *_, v in good])}
        else: o |= {"near": bits(good[0][2][3]), **{k: pack([v[i] for *_, v in good]) for i, k in enumerate("hdp")}}
        sizes[kind] += put(f"map/{kind}{half}", o); have[kind][half] = name(good[0][0])
    if bad > len(todo) * .1: sys.exit(f"{bad} hours missing: the last list stays")
    sst = old.get("sst")
    if all(v is not None for v in ice):
        t = np.mean(ice, 0) - 273.15
        t = mean(np.where((land < .1) & (t > -1.8), t, np.nan), 2); who, far = nearest(np.isfinite(t))
        t = t.ravel()[who].reshape(t.shape)
        n = put("map/sst", {"run": iso(run), "t": iso(run + 9 * H), "nx": t.shape[1], "ny": t.shape[0], "d": .5, "v": pack([np.clip(np.rint((t + 3) * 6), 0, 255)]), "near": bits(far <= 4)})
        sst = name(run); print("water", n // 1024, "KB", flush=True)
    put("map/index", {"run": iso(run), "s": dict(sorted(have["s"].items())), "w": dict(sorted(have["w"].items())), "sst": sst})
    print({k: (len(have[k]), "files;", sizes[k] // 1024, "KB sent") for k in "sw"}, "missing", bad, "|", round(time.time() - t0), "s")


if __name__ == "__main__": main()
