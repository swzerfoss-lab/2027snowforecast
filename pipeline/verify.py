"""Daily forecast-vs-actual loop. GitHub Actions runs it twice a day (early morning and early afternoon Eastern).

1. Log today's 16-day model forecast for the two resorts and for the stations where snow is measured.
2. Pull recent measured snow at those stations.
3. Score every logged forecast that now has a measurement, grouped by region and lead time.
4. Write app/calibration.json: a correction factor per region and lead-time bucket. Each day counts once,
   and any one storm can move the factor by at most 10%.
5. Write app/lookback.json: measured snow over the last 7 and 30 days at each resort (see lookback.py).
6. Write app/health.json: whether each gauge is still reporting (see health.py).

The resorts themselves have no free daily snow measurement, so the model is checked at the nearest
measuring stations (same model, their location and elevation) and that region's correction is applied
to the resort.
"""
import datetime as dt, gzip, io, json, pathlib, time, urllib.parse, urllib.request
import numpy as np, pandas as pd
import prepare, model_io, lookback, health
from sites import SITES, RESORTS, DAILY, VERIFY_SITES

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "forecast_log.csv"
RECENT = ROOT / "data" / "obs_recent"
APP = ROOT / "app"

# Where we can check the model, and which region's correction each station feeds.
VERIFY = {
    "chittenden": dict(region="VT", kind="ghcn", id="USC00431433"),
    "shrewsbury": dict(region="VT", kind="ghcn", id="US1VTRT0028"),
    "pittsfield": dict(region="VT", kind="ghcn", id="US1VTRT0034"),
    "barnard": dict(region="VT", kind="ghcn", id="US1VTWR0036"),
    "taos_powderhorn": dict(region="NM", kind="snotel", id="1168"),
    "red_river_pass": dict(region="NM", kind="snotel", id="715"),
}
BUCKETS = [(0, 2, "Days 1–3"), (3, 6, "Days 4–7"), (7, 15, "Days 8–16")]
PRIOR_CM = 100.0         # shrinkage: act as if 100 cm had already verified perfectly
STORM_CAP_CM = 10.0      # one storm's miss counts for at most this much, so it moves the factor <= 10%
WINDOW_DAYS = 120        # only recent verification counts (this season, roughly)
CLAMP = (0.5, 2.0)


def get(url, as_json=True, tries=5):
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                body = r.read()
            return json.loads(body) if as_json else body
        except Exception as e:  # network blips and rate limits
            print("retry", url.split("?")[0], e)
            time.sleep(15 * (i + 1))
    raise RuntimeError("failed: " + url)


def log_forecasts(issued):
    model, version = model_io.load(), model_io.version()
    rows = []
    ALL = {**SITES, **VERIFY_SITES}
    for name, s in {**RESORTS, **{k: ALL[k] for k in VERIFY}}.items():
        q = dict(latitude=s["lat"], longitude=s["lon"], elevation=s["elev"], daily=",".join(DAILY),
                 timezone=s["tz"], past_days=1, forecast_days=16)
        d = get("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q))["daily"]
        m = pd.DataFrame(d)[["time"] + DAILY]
        m["date"] = pd.to_datetime(m.pop("time"))
        m = m.set_index("date").astype(float)
        f = prepare.features(m, s)
        pred = model_io.predict(model, f)
        today = m.index[1]  # index 0 is yesterday (past_days=1), kept only for the "previous day" features
        # The weather inputs are saved too, so a missed storm can be replayed later.
        for (date, w), p in zip(m.iloc[1:].iterrows(), pred[1:]):
            rows.append(dict(issued=issued, site=name, target=date.date().isoformat(),
                             lead=(date - today).days, pred_cm=round(float(p), 2), raw_cm=float(w["snowfall_sum"]),
                             model=version, **{c: w[c] for c in DAILY if c != "snowfall_sum"}))
    new = pd.DataFrame(rows)
    old = pd.read_csv(LOG) if LOG.exists() else pd.DataFrame(columns=new.columns)
    out = pd.concat([old[old.issued != issued], new]).sort_values(["issued", "site", "lead"])
    out.to_csv(LOG, index=False)
    print("logged", len(new), "forecast days; log has", len(out))


def ghcn_recent(sid, start, today):
    """Recent GHCN-Daily rows for one station as a DataFrame (DATE, PRCP mm, SNOW mm, SNWD mm).

    Reads NOAA's per-station file, which is rebuilt every day and carries volunteer reports a few days
    after they're filed. The access-service query we used before kept handing the daily job the same
    stale rows (nothing after Dec 12 by Dec 23), so it's only a fallback now.
    """
    try:
        raw = gzip.decompress(get(f"https://www.ncei.noaa.gov/pub/data/ghcn/daily/by_station/{sid}.csv.gz",
                                  as_json=False, tries=3))
        df = pd.read_csv(io.BytesIO(raw), header=None, dtype=str,
                         names=["STATION", "DATE", "EL", "V", "M", "Q", "S", "T"])
        df = df[df.EL.isin(["PRCP", "SNOW", "SNWD"]) & df.Q.isna()]          # drop values that failed NOAA QC
        df["DATE"] = pd.to_datetime(df.DATE, format="%Y%m%d")
        df = df[(df.DATE >= pd.Timestamp(start)) & (df.DATE <= pd.Timestamp(today))]
        v = df.V.astype(float).where(df.EL != "PRCP", df.V.astype(float) / 10)  # PRCP is in tenths of mm
        df = df.assign(V=v).pivot_table(index="DATE", columns="EL", values="V", aggfunc="last")
    except Exception as e:
        print("per-station file failed for", sid, e, "- trying the access service")
        body = get("https://www.ncei.noaa.gov/access/services/data/v1?" + urllib.parse.urlencode(dict(
            dataset="daily-summaries", stations=sid, startDate=start, endDate=today.isoformat(),
            dataTypes="SNOW,SNWD,PRCP", units="metric", format="csv")), as_json=False, tries=3)
        df = pd.read_csv(io.BytesIO(body), parse_dates=["DATE"]).set_index("DATE") if len(body) > 60 else pd.DataFrame()
    return df.reindex(columns=["PRCP", "SNOW", "SNWD"])


def fetch_obs(today):
    """Refresh data/obs_recent and return station -> daily new snow (cm).

    A source that is down keeps yesterday's saved file instead of failing the whole run, and new rows are
    merged into the saved ones so a stale or partial answer can never erase days we already have.
    """
    RECENT.mkdir(parents=True, exist_ok=True)
    start = (today - dt.timedelta(days=WINDOW_DAYS + 20)).isoformat()
    obs = {}
    for name, v in VERIFY.items():
        try:
            if v["kind"] == "snotel":
                p = RECENT / f"sntl_{v['id']}.json"
                try:
                    body = get("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?" + urllib.parse.urlencode(dict(
                        stationTriplets=f"{v['id']}:NM:SNTL", elements="SNWD,WTEQ", duration="DAILY",
                        beginDate=min(start, lookback.season_start(today).isoformat()),  # whole season, for Taos season-so-far
                        endDate=today.isoformat())), as_json=False, tries=3)
                    json.loads(body)[0]["data"]                       # only save a well-formed answer
                    p.write_bytes(body)
                except Exception as e:
                    print(name, "SNOTEL fetch failed, keeping the saved file:", e)
                obs[name] = prepare.obs_snotel(v["id"], path=p) if p.exists() else pd.Series(dtype=float)
            else:
                p = RECENT / f"ghcn_{v['id']}.csv"
                try:
                    new = ghcn_recent(v["id"], start, today)
                except Exception as e:
                    print(name, "GHCN fetch failed, keeping the saved file:", e)
                    new = pd.DataFrame(columns=["PRCP", "SNOW", "SNWD"])
                old = (pd.read_csv(p, parse_dates=["DATE"]).set_index("DATE")[["PRCP", "SNOW", "SNWD"]]
                       if p.exists() and p.stat().st_size > 60 else pd.DataFrame(columns=["PRCP", "SNOW", "SNWD"]))
                df = new.combine_first(old) if len(old) else new
                df = df[df.index >= pd.Timestamp(start)].sort_index()
                df.insert(0, "STATION", v["id"])
                df.index.name = "DATE"
                df.reset_index().assign(DATE=lambda d: d.DATE.dt.strftime("%Y-%m-%d")).to_csv(p, index=False)
                obs[name] = prepare.obs_ghcn(v["id"], path=p) if len(df) else pd.Series(dtype=float)
        except Exception as e:
            print(name, "skipped:", e)
            obs[name] = pd.Series(dtype=float)
        s = obs[name].dropna()
        print(name, "measured days:", len(s), "latest:", s.index.max().date() if len(s) else None)
    return obs


def storm_ids(days):
    """Number each day's storm: snowy days (measured or forecast), bridging one quiet day. 0 = no storm."""
    ids, cur, last = [], 0, None
    for date, amount in days[["obs_cm", "pred_cm"]].max(axis=1).items():
        if amount >= 1.0:
            if last is None or (date - last).days > 2:
                cur += 1
            last = date
            ids.append(cur)
        else:
            ids.append(0)
    return np.array(ids, dtype=int)


def correction(days):
    """Correction factor from one row per day (obs_cm, pred_cm), limiting what any one storm can add."""
    if not len(days):
        return 1.0
    miss = (days.obs_cm - days.pred_cm).groupby(storm_ids(days)).sum().clip(-STORM_CAP_CM, STORM_CAP_CM)
    return float(np.clip(1 + miss.sum() / (days.pred_cm.sum() + PRIOR_CM), *CLAMP))


def calibrate(obs, today, version):
    """version: only forecasts made by this model count; a retrained model starts with a clean record."""
    log = pd.read_csv(LOG)
    log = log[log.site.isin(VERIFY)]
    log = log[log["model"] == version] if "model" in log else log.iloc[:0]
    pairs = []
    for name, s in obs.items():
        g = log[log.site == name]
        g = g.assign(target=pd.to_datetime(g.target))
        pairs.append(g.assign(obs_cm=g.target.map(s.dropna())).dropna(subset=["obs_cm"]))
    pairs = pd.concat(pairs)
    cutoff = pd.Timestamp(today) - pd.Timedelta(days=WINDOW_DAYS)
    pairs = pairs[(pairs.target >= cutoff) & (pairs.target < pd.Timestamp(today))]
    region_of = pairs.site.map({k: v["region"] for k, v in VERIFY.items()})

    out = {"updated": today.isoformat(), "window_days": WINDOW_DAYS, "prior_cm": PRIOR_CM,
           "storm_cap_cm": STORM_CAP_CM, "model": version, "regions": {}}
    for region in ["VT", "NM"]:
        rows = []
        for lo, hi, label in BUCKETS:
            g = pairs[(region_of == region) & pairs.lead.between(lo, hi)]
            # Several gauges and several forecasts cover the same day; average them so the day counts once.
            days = g.groupby(["target", "site"])[["obs_cm", "pred_cm"]].mean().groupby("target").mean()
            rows.append(dict(min_lead=lo, max_lead=hi, label=label, factor=round(correction(days), 3),
                             days=int(len(days)), obs_cm=round(float(days.obs_cm.sum()), 1),
                             pred_cm=round(float(days.pred_cm.sum()), 1),
                             snow_days=int((days.obs_cm >= 2.5).sum())))
        out["regions"][region] = rows
    (APP / "calibration.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out["regions"], indent=1))


if __name__ == "__main__":
    today = dt.datetime.now(dt.timezone.utc).date()
    # The job runs twice a day; only the morning run logs a forecast, so every day is scored at the same issue time
    issued = pd.read_csv(LOG, usecols=["issued"]).issued if LOG.exists() else pd.Series(dtype=str)
    if today.isoformat() in set(issued):
        print("forecast for", today, "already logged this morning; skipping")
    else:
        log_forecasts(today.isoformat())
    obs = fetch_obs(today)
    calibrate(obs, today, model_io.version())
    try:
        lookback.build(obs, today)   # measured snow over the last 7 and 30 days, for the app
    except Exception as e:           # never let the lookback card block the forecast check
        print("lookback failed:", e)
    health.build(obs, today)         # is each gauge still reporting? (the workflow fails the run if not)
