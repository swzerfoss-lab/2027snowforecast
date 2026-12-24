"""Run with: python -m unittest discover tests   (no network needed)"""
import datetime as dt, json, pathlib, sys, tempfile, unittest
import numpy as np, pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "pipeline"))
import prepare, verify
from sites import SITES


class SnowIsDatedToTheDayItFell(unittest.TestCase):
    """Measured snow has to line up with the same day's weather, or the model learns the wrong day."""

    def test_every_training_station_matches_same_day_weather_best(self):
        df = prepare.build()
        df = df[df.index.month.isin([11, 12, 1, 2, 3, 4])]
        for site in SITES:
            g = df[df.site == site].dropna(subset=["obs_snow_cm"])
            same = g.obs_snow_cm.corr(g.snowfall_sum)
            before, after = g.obs_snow_cm.corr(g.snowfall_sum_prev), g.obs_snow_cm.corr(g.snowfall_sum_next)
            self.assertGreater(same, before, site)
            self.assertGreater(same, after, site)


class OneStormCannotSwingTheCorrection(unittest.TestCase):
    TODAY = dt.date(2026, 12, 24)

    def run_calibrate(self, obs, pred, model="now", current="now"):
        """obs/pred: {date: cm}, the same at three Vermont gauges and at every lead from 0 to 2."""
        sites = ["shrewsbury", "pittsfield", "barnard"]
        rows = [dict(issued="x", site=s, target=d, lead=k, pred_cm=pred.get(d, 0.0), raw_cm=0.0, model=model)
                for s in sites for d in obs for k in range(3)]
        series = pd.Series(obs, dtype=float)
        series.index = pd.to_datetime(series.index)
        with tempfile.TemporaryDirectory() as t:
            log, app = verify.LOG, verify.APP
            try:
                verify.LOG, verify.APP = pathlib.Path(t) / "log.csv", pathlib.Path(t)
                pd.DataFrame(rows).to_csv(verify.LOG, index=False)
                verify.calibrate({s: series.copy() for s in sites}, self.TODAY, current)
                return json.loads((pathlib.Path(t) / "calibration.json").read_text())["regions"]["VT"][0]
            finally:
                verify.LOG, verify.APP = log, app

    days = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-11-25", "2026-12-20")]

    def test_one_missed_storm_moves_it_at_most_ten_percent(self):
        obs = {d: 0.0 for d in self.days} | {"2026-12-16": 60.0, "2026-12-17": 30.0}
        r = self.run_calibrate(obs, {})
        self.assertAlmostEqual(r["factor"], 1.10, places=3)

    def test_one_false_alarm_moves_it_at_most_ten_percent(self):
        r = self.run_calibrate({d: 0.0 for d in self.days}, {"2026-12-16": 50.0})
        self.assertGreaterEqual(r["factor"], 0.90)
        self.assertLess(r["factor"], 1.0)

    def test_repeated_misses_still_add_up(self):
        obs = {d: 0.0 for d in self.days} | {d: 20.0 for d in ("2026-11-26", "2026-12-02", "2026-12-09", "2026-12-16")}
        self.assertAlmostEqual(self.run_calibrate(obs, {})["factor"], 1.40, places=3)

    def test_a_day_counts_once_however_many_gauges_and_forecasts(self):
        r = self.run_calibrate({d: 0.0 for d in self.days} | {"2026-12-16": 8.0}, {"2026-12-16": 5.0})
        self.assertEqual((r["days"], r["snow_days"], r["obs_cm"], r["pred_cm"]), (len(self.days), 1, 8.0, 5.0))

    def test_forecasts_from_an_older_model_do_not_count(self):
        obs = {d: 0.0 for d in self.days} | {"2026-12-16": 20.0}
        r = self.run_calibrate(obs, {}, model="old")
        self.assertEqual((r["factor"], r["days"]), (1.0, 0))


if __name__ == "__main__":
    unittest.main()
