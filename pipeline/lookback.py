"""Measured snow over the last 7 and 30 days at each resort, for the app's lookback card.

Uses the same recent measurements the daily calibration check pulls (data/obs_recent), so it refreshes
in the same GitHub Actions run. Writes app/lookback.json.

- Killington: no free measurement at the mountain, so it is the average of the nearby NWS volunteer
  (CoCoRaHS) and COOP gauges that reported each day. They sit in the valleys (350-490 m), so the
  mountain usually gets more. Volunteer reports reach NOAA about a week late, so recent days fill in
  over time (usually 3-6 days); the card says how far reports go. The Chittenden COOP gauge stopped
  reporting in Oct 2026, so it's left out.
- Taos: the Taos Powderhorn SNOTEL sensor sits on the ski area (3359 m). New snow is the daily rise in
  snow depth, which misses snow that settles the same day, so it is a floor.

Run on its own (python lookback.py) to rebuild from the saved files without any network calls.
"""
import datetime as dt, json, math, pathlib
import pandas as pd
import prepare
from sites import SITES, RESORTS, VERIFY_SITES

ROOT = pathlib.Path(__file__).resolve().parent.parent
RECENT = ROOT / "data" / "obs_recent"
APP = ROOT / "app"
WINDOWS = (7, 30)
DAILY_DAYS = 45        # the app picks its 7/30-day windows from these, counted back from the day it's viewed

# Which measuring stations stand in for each resort. Names match verify.VERIFY.
SOURCES = {
    "killington": dict(stations=[("shrewsbury", "Shrewsbury", "ghcn", "US1VTRT0028"),
                                 ("pittsfield", "Pittsfield", "ghcn", "US1VTRT0034"),
                                 ("barnard", "Barnard", "ghcn", "US1VTWR0036")],
                       how="average of nearby valley gauges"),
    "taos": dict(stations=[("taos_powderhorn", "Taos Powderhorn SNOTEL", "snotel", "1168")],
                 how="snow-depth sensor on the ski area", on_mountain=True),
}


def season_start(today):
    """Oct 1 of the snow season `today` falls in (seasons run Oct 1 - May 31, same as the app)."""
    return dt.date(today.year if today.month >= 7 else today.year - 1, 10, 1)


def km(a, b):
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    return 6371 * math.acos(min(1, math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)))


def load_saved():
    """Read the saved recent measurements (what verify.fetch_obs just wrote) into daily cm series."""
    obs = {}
    for src in SOURCES.values():
        for name, _, kind, sid in src["stations"]:
            if kind == "snotel":
                p = RECENT / f"sntl_{sid}.json"
                obs[name] = prepare.obs_snotel(sid, path=p) if p.exists() else pd.Series(dtype=float)
            else:
                p = RECENT / f"ghcn_{sid}.csv"
                ok = p.exists() and p.stat().st_size > 60
                obs[name] = prepare.obs_ghcn(sid, path=p) if ok else pd.Series(dtype=float)
    return obs


def build(obs, today):
    """obs: station name -> daily new snow (cm) indexed by the day the snow fell. today: run date."""
    end = today - dt.timedelta(days=1)                  # yesterday is the last whole day
    days = pd.date_range(end - dt.timedelta(days=DAILY_DAYS - 1), end, freq="D")
    ALL = {**SITES, **VERIFY_SITES}
    out = {"updated": today.isoformat(), "end": end.isoformat(), "resorts": {}}
    for key, src in SOURCES.items():
        cols, stations = {}, []
        for name, label, _, _ in src["stations"]:
            s = obs.get(name, pd.Series(dtype=float))
            s = s[~s.index.duplicated()].reindex(days) if len(s) else pd.Series(index=days, dtype=float)
            cols[name] = s
            st = ALL[name]
            seen = s.dropna()
            stations.append(dict(name=label, elev_m=st["elev"], km=round(km(RESORTS[key], st), 1),
                                 last_report=seen.index.max().date().isoformat() if len(seen) else None))
        df = pd.DataFrame(cols)
        mean = df.mean(axis=1, skipna=True)             # NaN only when nobody reported that day
        n = df.notna().sum(axis=1)
        daily = [dict(date=d.date().isoformat(), cm=None if pd.isna(v) else round(float(v), 1), n=int(k))
                 for d, v, k in zip(days, mean, n)]
        windows = {}
        for w in WINDOWS:
            m = mean.iloc[-w:]
            got = m.dropna()
            windows[str(w)] = dict(days=w, days_reported=int(len(got)), cm=round(float(got.sum()), 1),
                                   start=m.index[0].date().isoformat(),
                                   last_report=got.index.max().date().isoformat() if len(got) else None)
        out["resorts"][key] = dict(how=src["how"], stations=stations, windows=windows, daily=daily)
        if src.get("on_mountain"):
            # Measured on the mountain itself, so the app uses it for "season so far" (model fills unreported days)
            s0 = season_start(today)
            sdays = pd.date_range(s0, end, freq="D") if end >= s0 else pd.DatetimeIndex([])
            ser = obs.get(src["stations"][0][0], pd.Series(dtype=float))
            ser = ser[~ser.index.duplicated()].reindex(sdays) if len(ser) else pd.Series(index=sdays, dtype=float)
            out["resorts"][key]["season"] = dict(start=s0.isoformat(), end=end.isoformat(),
                                                 cm=[None if pd.isna(v) else round(float(v), 1) for v in ser])
    (APP / "lookback.json").write_text(json.dumps(out, indent=1))
    for key, r in out["resorts"].items():
        print(key, {w: (v["cm"], f"{v['days_reported']}/{v['days']} days") for w, v in r["windows"].items()})
    return out


if __name__ == "__main__":
    import sys
    today = dt.date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else dt.datetime.now(dt.timezone.utc).date()
    build(load_saved(), today)
