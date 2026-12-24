"""Freshness check for the measured-snow data. Run by the daily job after verify.py.

In December 2026 the Vermont gauge data quietly stopped updating for almost two weeks and the site showed
0.1 in after a real storm. This makes that loud:

- verify.py calls build(), which writes app/health.json: for each gauge, the latest day with a measurement
  and whether it is overdue.
- The app reads health.json and puts a warning on the snow report when a resort has no up-to-date gauge.
- `python health.py --check` exits 1 when a resort has no up-to-date gauge, so the GitHub Actions run fails
  and GitHub emails the repo owner. A single overdue gauge only adds a warning to the run, since volunteers
  skip days.

Run `python health.py` on its own to rebuild health.json from the saved files without network calls.
"""
import datetime as dt, json, pathlib, sys
import lookback

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "health.json"
# How many days after a snow day its measurement should normally be in hand. Volunteer (CoCoRaHS) reports
# reach NOAA 3-6 days late; a SNOTEL sensor is read daily, but a day's new snow needs the next day's reading.
LIMIT_DAYS = {"ghcn": 9, "snotel": 4}


def build(obs, today):
    """obs: station name -> daily new snow (cm), as verify.fetch_obs returns it."""
    out = {"updated": today.isoformat(), "resorts": {}}
    for key, src in lookback.SOURCES.items():
        gauges = []
        for name, label, kind, sid in src["stations"]:
            s = obs.get(name)
            s = s.dropna() if s is not None else None
            last = s.index.max().date() if s is not None and len(s) else None
            behind = (today - last).days if last else None
            gauges.append(dict(name=label, id=sid, kind=kind, last=last.isoformat() if last else None,
                               days_behind=behind, limit=LIMIT_DAYS[kind],
                               stale=behind is None or behind > LIMIT_DAYS[kind]))
        fresh = [g for g in gauges if not g["stale"]]
        lasts = [g["last"] for g in gauges if g["last"]]
        out["resorts"][key] = dict(ok=bool(fresh), latest=max(lasts) if lasts else None, gauges=gauges)
    OUT.write_text(json.dumps(out, indent=1))
    for key, r in out["resorts"].items():
        print(f"{key}: {'ok' if r['ok'] else 'STALE'}, latest measurement {r['latest']}",
              {g["name"]: g["days_behind"] for g in r["gauges"]})
    return out


def check():
    h = json.loads(OUT.read_text())
    bad = False
    for key, r in h["resorts"].items():
        for g in r["gauges"]:
            if g["stale"]:
                when = f"last measurement {g['last']} ({g['days_behind']} days ago)" if g["last"] else "no measurements"
                print(f"::warning title=Gauge overdue::{key}: {g['name']} ({g['id']}) {when}, expected within {g['limit']} days")
        if not r["ok"]:
            bad = True
            print(f"::error title=Snow data stale::{key}: no gauge has reported recently (latest {r['latest']}). "
                  "The snow report on the site is missing recent days; check the data fetch in pipeline/verify.py.")
    return 1 if bad else 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check())
    today = dt.datetime.now(dt.timezone.utc).date()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        today = dt.date.fromisoformat(args[0])
    build(lookback.load_saved(), today)
