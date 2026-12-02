"""Unit tests for scripts/fetch_dashboard.py (stdlib only, no network)."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import fetch_dashboard as fd  # noqa: E402


def _make_payload(vix=20.0, vvix=100.0, skew=130.0, move=95.0, hy=350,
                  vix_pct=0.0, hy_chg=0, vix3m=22.0, date="2026-11-25",
                  hy_date="2026-11-24", hy_hist=None, intraday=False):
    if hy_hist is None:
        hy_hist = [{"date": "2026-11-%02d" % d, "value": hy - (6 - i)}
                   for i, d in enumerate((17, 18, 19, 20, 23, 24))]
        hy_hist[-1]["value"] = hy
    p = {
        "indicators": {
            "vix": {"value": vix, "date": date, "prev_close": round(vix / (1 + vix_pct / 100), 2) if vix_pct != -100 else vix,
                    "prev_date": "2026-11-24", "change_pct": vix_pct},
            "vvix": {"value": vvix, "date": date, "prev_close": vvix, "prev_date": "2026-11-24", "change_pct": 0.0},
            "skew": {"value": skew, "date": date, "prev_close": skew, "prev_date": "2026-11-24", "change_pct": 0.0},
            "move": {"value": move, "date": date, "prev_close": move, "prev_date": "2026-11-24", "change_pct": 0.0},
            "hy_oas": {"value_bp": hy, "value_pct": round(hy / 100, 2), "date": hy_date,
                       "prev_value_bp": hy - hy_chg, "prev_date": "2026-11-23",
                       "change_bp": hy_chg, "history": hy_hist},
        },
        "spx": {"value": 7180.0, "date": date, "prev_close": 7200.0,
                "prev_date": "2026-11-24", "change_pct": -0.28},
        "term_structure": {
            "vix1d": vix + 1.0, "vix9d": vix + 0.5, "vix": vix,
            "vix3m": vix3m, "vix6m": vix3m + 0.5, "date": date,
            "dates": {k: date for k in ("vix1d", "vix9d", "vix", "vix3m", "vix6m")},
            "date_mismatch": False,
        },
    }
    if intraday:
        p["intraday"] = True
    return p


class NormalizeDateTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(fd._normalize_date(20261125), "2026-11-25")
        self.assertEqual(fd._normalize_date("20261125"), "2026-11-25")
        self.assertEqual(fd._normalize_date("2026-11-25T16:00:00Z"), "2026-11-25")
        self.assertEqual(fd._normalize_date("1/5/2026"), "2026-01-05")
        self.assertEqual(fd._normalize_date("2026/11/5"), "2026-11-05")
        self.assertEqual(fd._normalize_date(1764028800), "2025-11-25")
        self.assertEqual(fd._normalize_date(1764028800000), "2025-11-25")
        self.assertIsNone(fd._normalize_date(""))
        self.assertIsNone(fd._normalize_date("bad-date"))


class SanitizeHLTests(unittest.TestCase):
    def test_drops_flat_and_bad_ticks(self):
        pairs = [
            {"date": "2026-11-20", "value": 35.89, "high": 40.03, "low": 26.94},
            # Known bad Futu tick: low 15.39 is < 26.62 * 0.70 (18.63)
            {"date": "2026-11-23", "value": 26.62, "high": 35.08, "low": 15.39},
            # Flat H == L (Futu SKEW style)
            {"date": "2026-11-24", "value": 139.16, "high": 139.16, "low": 139.16},
            # Valid wide intraday spike (e.g. Aug 2024 VIX 65 intraday, close 38)
            {"date": "2026-11-25", "value": 38.0, "high": 65.7, "low": 34.0},
        ]
        out = fd._sanitize_hl(pairs)
        self.assertEqual(out[0]["high"], 40.03)
        self.assertEqual(out[0]["low"], 26.94)
        self.assertNotIn("high", out[1])
        self.assertNotIn("low", out[1])
        self.assertEqual(out[1]["value"], 26.62)  # close preserved
        self.assertNotIn("high", out[2])
        self.assertEqual(out[3]["high"], 65.7)
        self.assertEqual(out[3]["low"], 34.0)


class CalendarAndFreshnessTests(unittest.TestCase):
    def test_known_special_closures_single_source_of_truth(self):
        from monitoring import calendar, config
        self.assertIs(calendar.KNOWN_SPECIAL_CLOSURES, config.KNOWN_SPECIAL_CLOSURES)

    def test_nyse_holidays_and_early_closes(self):
        hol2026 = fd._nyse_holidays(2026)
        self.assertIn(dt.date(2026, 11, 26), hol2026)  # Thanksgiving
        self.assertIn(dt.date(2026, 4, 3), hol2026)    # Good Friday 2026
        self.assertIn(dt.date(2026, 6, 19), hol2026)   # Juneteenth
        self.assertIn(dt.date(2026, 7, 3), hol2026)    # July 4 Sat -> Fri Jul 3
        self.assertNotIn(dt.date(2021, 12, 31), fd._nyse_holidays(2021))  # NYD Sat rule
        self.assertIn(dt.date(2025, 1, 9), fd._nyse_holidays(2025))  # Carter mourning

        early2026 = fd._nyse_early_closes(2026)
        self.assertIn(dt.date(2026, 11, 27), early2026)  # Black Friday
        self.assertIn(dt.date(2026, 12, 24), early2026)  # Christmas Eve
        self.assertNotIn(dt.date(2026, 7, 3), early2026)  # July 3 is full holiday in 2026

    def test_expected_close_and_lag(self):
        # Thanksgiving 2026-11-26 17:00 ET (22:00 UTC) -> expected close is Wed 2026-11-25
        thx = dt.datetime(2026, 11, 26, 22, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(fd._expected_close_date(thx), "2026-11-25")
        # Black Friday 2026-11-27 13:20 ET (18:20 UTC) -> early close 13:00 + 15m passed
        bf = dt.datetime(2026, 11, 27, 18, 20, tzinfo=dt.timezone.utc)
        self.assertEqual(fd._expected_close_date(bf), "2026-11-27")
        # Lag from Wed 11-25 to Fri 11-27 is 1 trading day (Thu 11-26 is holiday)
        self.assertEqual(fd._trading_lag("2026-11-25", "2026-11-27"), 1)

    def test_annotate_freshness_grace_and_intraday(self):
        # Wed 2026-11-25 16:30 ET (21:30 UTC) -> inside post-close grace (<18:00 ET)
        p = _make_payload(date="2026-11-24", hy_date="2026-11-23")
        expected, issues = fd.annotate_freshness(
            p, dt.datetime(2026, 11, 25, 21, 30, tzinfo=dt.timezone.utc))
        self.assertEqual(expected, "2026-11-25")
        self.assertEqual(issues, [])  # 1-day lag forgiven during grace window

        # Wed 2026-11-25 18:30 ET (23:30 UTC) -> grace over, 1-day lag alerts
        expected2, issues2 = fd.annotate_freshness(
            p, dt.datetime(2026, 11, 25, 23, 30, tzinfo=dt.timezone.utc))
        self.assertEqual(expected2, "2026-11-25")
        self.assertTrue(any("VIX" in x for x in issues2))
        self.assertTrue(p["indicators"]["vix"]["lagging"])

        # Mid-session Wed 2026-11-25 11:00 ET (16:00 UTC) with today's date -> intraday
        p_live = _make_payload(date="2026-11-25", hy_date="2026-11-24")
        fd.annotate_freshness(
            p_live, dt.datetime(2026, 11, 25, 16, 0, tzinfo=dt.timezone.utc))
        self.assertTrue(p_live.get("intraday"))
        self.assertTrue(p_live["indicators"]["vix"].get("intraday"))
        self.assertNotIn("intraday", p_live["indicators"]["hy_oas"])


class ParsingAndUpsertTests(unittest.TestCase):
    def test_parse_csv_and_futu(self):
        csv_text = "DATE,OPEN,HIGH,LOW,CLOSE\n11/24/2026,27,32,26,26.36\n11/25/2026,28,35,27.5,28.29\n"
        out = fd._parse_csv_series(csv_text)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[-1]["date"], "2026-11-25")
        self.assertEqual(out[-1]["high"], 35.0)

        futu_text = "WARN banner line\n" + json.dumps({
            "kline_list": [
                {"date": 20261124, "close_price": 26.36, "high_price": 32.38, "low_price": 25.98},
                {"date": 20261125, "close_price": 28.29, "high_price": 34.95, "low_price": 27.49},
            ]
        })
        fout = fd.parse_futu_kline(futu_text)
        self.assertEqual([x["value"] for x in fout], [26.36, 28.29])

    def test_upsert_holiday_guard(self):
        hist = [
            {"date": "2026-11-24", "value": 98.84},
            {"date": "2026-11-25", "value": 97.54},
        ]
        # Same close and prev_close on Thanksgiving -> keeps 2026-11-25
        out = fd._upsert_history(hist, "2026-11-26", 97.54, 98.84)
        self.assertEqual(out[-1]["date"], "2026-11-25")
        self.assertEqual(len(out), 2)
        # New close on next day -> appends
        out2 = fd._upsert_history(hist, "2026-11-27", 99.10, 97.54)
        self.assertEqual(out2[-1]["date"], "2026-11-27")
        self.assertEqual(len(out2), 3)


class StatsAndAlertsTests(unittest.TestCase):
    def test_stats_and_composite(self):
        # 200 rising points -> latest is ~100th percentile
        pairs = [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": 10.0 + i * 0.1}
                 for i in range(200)]
        st = fd.compute_stats(pairs)
        self.assertGreaterEqual(st["pct_rank"], 99)
        self.assertAlmostEqual(st["chg_5d"], 0.5, places=2)
        self.assertAlmostEqual(st["chg_20d"], 2.0, places=2)

        # Short series preserves prior percentile with stale flag
        short_st = fd.compute_stats(pairs[-10:], prev_stats={"pct_rank": 77, "window": 252})
        self.assertEqual(short_st["pct_rank"], 77)
        self.assertTrue(short_st["pct_rank_stale"])

        comp = fd.composite_score({
            "vix": {"pct_rank": 80}, "move": {"pct_rank": 40},
            "hy_oas": {"pct_rank": 60}, "vvix": {"pct_rank": 60},
            "skew": {"pct_rank": 100},  # ignored
        })
        self.assertEqual(comp["score"], 60)
        self.assertNotIn("skew", comp["components"])

    def test_composite_history_and_modular_imports(self):
        # Verify the modular package exports match the facade
        from monitoring import alerts, calendar, config, providers, series
        self.assertIs(fd.STATUS_BANDS, config.STATUS_BANDS)
        self.assertIs(fd._nyse_holidays, calendar._nyse_holidays)
        self.assertIs(fd.build_composite, series.build_composite)
        self.assertIs(fd.resolve_move, providers.resolve_move)
        self.assertIs(fd.evaluate_alerts, alerts.evaluate_alerts)

        # Build 260 trading-day synthetic series where all 4 components rise
        # monotonically, with HY OAS lagging 1 day behind VIX.
        base = dt.date(2025, 11, 1)
        dates = []
        d = base
        while len(dates) < 260:
            if d.weekday() < 5:
                dates.append(d.isoformat())
            d += dt.timedelta(days=1)

        pairs_map = {
            "vix": [{"date": ds, "value": 12.0 + i * 0.1} for i, ds in enumerate(dates)],
            "move": [{"date": ds, "value": 70.0 + i * 0.2} for i, ds in enumerate(dates)],
            "vvix": [{"date": ds, "value": 80.0 + i * 0.2} for i, ds in enumerate(dates)],
            # HY OAS lags by 1 trading day (missing the very last date)
            "hy_oas": [{"date": ds, "value": 300 + i} for i, ds in enumerate(dates[:-1])],
        }
        stats = {k: fd.compute_stats(pairs_map[k], is_bp=(k == "hy_oas")) for k in pairs_map}
        comp = fd.build_composite(stats, pairs_map, keep=30)
        self.assertIsNotNone(comp)
        self.assertEqual(len(comp["history"]), 30)
        self.assertEqual(comp["history"][-1]["date"], dates[-1])
        self.assertEqual(comp["history"][-1]["value"], comp["score"])
        self.assertGreaterEqual(comp["score"], 99)
        self.assertIn("change", comp)
        self.assertIn("chg_5d", comp)
        # Ensure no look-ahead bias: even 29 days earlier (monotonically rising),
        # trailing window rank is still near 100, NOT suppressed by future values.
        self.assertGreaterEqual(comp["history"][0]["value"], 99)

    def test_hysteresis_term_velocity_and_recovery(self):
        # VIX/VIX3M = 28.29 / 26.29 = 1.076 -> term warning
        p = _make_payload(vix=28.29, vix3m=26.29)
        ev = fd.evaluate_alerts(p)
        self.assertEqual(ev["term"]["level"], "warning")
        self.assertEqual(ev["vix"]["level"], "normal")

        # Hysteresis: VIX 35 -> warning; drops to 34 (> 35*0.95=33.25) -> stays warning; 33 -> normal
        p35 = _make_payload(vix=35.0)
        self.assertEqual(fd.evaluate_alerts(p35)["vix"]["level"], "warning")
        p34 = _make_payload(vix=34.0)
        self.assertEqual(fd.evaluate_alerts(p34, {"vix": "warning"})["vix"]["level"], "warning")
        p33 = _make_payload(vix=33.0)
        self.assertEqual(fd.evaluate_alerts(p33, {"vix": "warning"})["vix"]["level"], "normal")

        # Velocity alerts
        p_vel = _make_payload(vix=26.0, vix_pct=28.0, hy=410, hy_chg=26)
        ev_vel = fd.evaluate_alerts(p_vel)
        self.assertEqual(ev_vel["vix_jump"]["level"], "warning")
        self.assertEqual(ev_vel["hy_widen"]["level"], "warning")

        # End-to-end process_alerts: send on trigger, dedup within 24h, recovery on clear
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "alert_state.json"
            sent_feishu = []
            sent_bark = []
            with mock.patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "http://fake", "BARK_URL": "http://fake"}), \
                 mock.patch.object(fd, "send_feishu_card", side_effect=lambda *a: (sent_feishu.append(a), True)[1]), \
                 mock.patch.object(fd, "send_bark", side_effect=lambda *a: (sent_bark.append(a), True)[1]):
                t0 = dt.datetime(2026, 11, 25, 22, 0, tzinfo=dt.timezone.utc)
                _, s1 = fd.process_alerts(_make_payload(vix=36.0, vix3m=40.0), state_path, t0)
                self.assertIn("vix", s1)
                # Same level 2 hours later -> deduped
                _, s2 = fd.process_alerts(_make_payload(vix=36.0, vix3m=40.0), state_path, t0 + dt.timedelta(hours=2))
                self.assertEqual(s2, [])
                # Still inside hysteresis band (34.0) -> still warning, no recovery
                _, s3 = fd.process_alerts(_make_payload(vix=34.0, vix3m=40.0), state_path, t0 + dt.timedelta(hours=3))
                self.assertEqual(s3, [])
                # Clears below band (32.0) -> recovery notice sent!
                _, s4 = fd.process_alerts(_make_payload(vix=32.0, vix3m=40.0), state_path, t0 + dt.timedelta(hours=4))
                self.assertIn("vix:resolved", s4)
                self.assertTrue(any("解除" in x[0] for x in sent_feishu))
                self.assertTrue(any(x[2] == "recovery" for x in sent_bark))
            # Atomic write leaves no .tmp files behind; alert_history.json recorded trigger + resolve
            files = sorted(p.name for p in Path(td).iterdir())
            self.assertEqual(files, ["alert_history.json", "alert_state.json"])
            hist_doc = fd.load_alert_history(Path(td) / "alert_history.json")
            events = hist_doc["events"]
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["event"], "resolved")
            self.assertEqual(events[0]["key"], "vix")
            self.assertEqual(events[1]["event"], "triggered")
            self.assertEqual(events[1]["key"], "vix")

    def test_composite_alerts_attribution_and_history_payload(self):
        # 1. Cross-market attribution across regimes
        p_calm = _make_payload(vix=15.0, move=95.0, hy=350, skew=145.0, vix3m=18.0)
        attr_calm = fd.cross_market_attribution(p_calm)
        self.assertEqual(attr_calm["regime"], "全市场整体平静")
        self.assertIn("SKEW", attr_calm["summary"])

        p_eq = _make_payload(vix=28.0, move=95.0, hy=370, vix3m=26.0)
        attr_eq = fd.cross_market_attribution(p_eq)
        self.assertEqual(attr_eq["regime"], "权益单边波动 · 债信未确认")
        self.assertIn("期限结构倒挂", attr_eq["summary"])

        p_all = _make_payload(vix=38.0, move=145.0, hy=540, vvix=145.0, vix3m=34.0)
        attr_all = fd.cross_market_attribution(p_all)
        self.assertEqual(attr_all["regime"], "股债信用三端共振")
        self.assertIn("VVIX", attr_all["summary"])

        # 2. Composite score alert (level + hysteresis + 5d surge)
        p_comp = _make_payload(vix=26.0, vix3m=28.0)
        p_comp["composite"] = {
            "score": 88,
            "change": 6,
            "chg_5d": 28,
            "components": {"vix": 92, "move": 80, "hy_oas": 90, "vvix": 88},
            "history": [{"date": "2026-11-25", "value": 88}],
        }
        ev = fd.evaluate_alerts(p_comp)
        self.assertEqual(ev["composite"]["level"], "warning")
        self.assertEqual(ev["composite_jump"]["level"], "warning")
        # Hysteresis: 82 is within [85-5=80, 85) -> holds warning; 79 clears
        p_comp["composite"]["score"] = 82
        self.assertEqual(fd.evaluate_alerts(p_comp, {"composite": "warning"})["composite"]["level"], "warning")
        p_comp["composite"]["score"] = 79
        self.assertEqual(fd.evaluate_alerts(p_comp, {"composite": "warning"})["composite"]["level"], "normal")

        # 3. Extended history payload (~1y)
        pairs_map = {
            k: [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": float(i + 10)} for i in range(300)]
            for k in ("vix", "vvix", "skew", "move", "hy_oas", "spx")
        }
        comp_hist = [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": 50} for i in range(280)]
        hp = fd.build_history_payload(
            pairs_map, composite_history=comp_hist,
            updated_at_utc="2026-11-26T00:00:00Z", keep=252)
        self.assertEqual(hp["keep"], 252)
        self.assertEqual(len(hp["series"]["vix"]), 252)
        self.assertEqual(len(hp["series"]["composite"]), 252)

        # 4. Manual status message includes cross-market attribution line
        _, body, _ = fd.build_status_message(p_eq)
        self.assertIn("跨市场归因：权益单边波动 · 债信未确认", body)

    def test_parallel_providers_and_lazy_move_ref_date(self):
        from monitoring import providers

        sample = [
            {"date": "2026-11-24", "value": 20.0},
            {"date": "2026-11-25", "value": 21.0},
        ]
        with mock.patch.object(providers, "_futu_bin", return_value=None), \
             mock.patch.object(providers, "fetch_cboe", side_effect=lambda k: list(sample)), \
             mock.patch.object(providers, "fetch_yahoo", side_effect=lambda sym, fast_fail=True: (list(sample), "yahoo_cffi")):
            pm, sm, stale, errs = providers.resolve_equities_and_term(None)
            self.assertEqual(errs, [])
            self.assertEqual(stale, set())
            self.assertEqual(set(pm.keys()), {"vix", "vvix", "skew", "vix1d", "vix9d", "vix3m", "vix6m", "spx"})
            self.assertEqual(sm["vix"], "cboe")
            self.assertEqual(sm["spx"], "yahoo_cffi")

        # Lazy reference_date callable is only evaluated when TradingView runs
        called = []
        with mock.patch.dict(os.environ, {"MOVE_SOURCE_ORDER": "tradingview"}), \
             mock.patch.object(providers, "fetch_tradingview_move",
                               side_effect=lambda prev_history=None, reference_date=None: (
                                   called.append(reference_date), list(sample))[1]):
            mp, src, is_stale, err = providers.resolve_move(None, reference_date=lambda: "2026-11-25")
            self.assertEqual(src, "tradingview")
            self.assertFalse(is_stale)
            self.assertIsNone(err)
            self.assertEqual(called, ["2026-11-25"])

    def test_derived_metrics_rv20_vrp_rsi_ma200_and_term_compare(self):
        # 1. Wilder RSI boundary & convergence tests
        rising = [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": 100.0 + i} for i in range(40)]
        falling = [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": 200.0 - i} for i in range(40)]
        flat = [{"date": "2026-01-%02d" % ((i % 28) + 1), "value": 100.0} for i in range(40)]
        self.assertEqual(fd.compute_rsi(rising), 100.0)
        self.assertEqual(fd.compute_rsi(falling), 0.0)
        self.assertEqual(fd.compute_rsi(flat), 50.0)
        self.assertIsNone(fd.compute_rsi(rising[:20]))  # short series guard (<30)

        # Alternating +2 / -1 series converges cleanly to 66.7
        alt = []
        val = 100.0
        for i in range(120):
            if i > 0:
                val += 2.0 if i % 2 == 1 else -1.0
            alt.append({"date": "2026-01-%02d" % ((i % 28) + 1), "value": val})
        rsi_alt = fd.compute_rsi(alt)
        self.assertIsNotNone(rsi_alt)
        self.assertTrue(60.0 < rsi_alt < 75.0)

        # 2. RV20 (annualized log-return vol) & MA200
        self.assertEqual(fd.compute_rv20(flat), 0.0)
        self.assertIsNone(fd.compute_rv20(flat[:20]))
        spx_220 = [{"date": "2026-01-%02d" % ((i % 28) + 1),
                    "value": round(5000.0 + i * 5.0 + (20.0 if i % 2 else -20.0), 2)}
                   for i in range(220)]
        rv20 = fd.compute_rv20(spx_220)
        self.assertIsNotNone(rv20)
        self.assertGreater(rv20, 0.0)
        ma200, dev = fd.compute_ma(spx_220, window=200)
        self.assertIsNotNone(ma200)
        self.assertGreater(dev, 0.0)
        self.assertEqual(fd.compute_ma(spx_220[:100], window=200), (None, None))

        # 3. enrich_derived_stats populates SPX & VIX stats + preserves prior on fallback
        vix_220 = [{"date": p["date"], "value": 25.0} for p in spx_220]
        stats_map = {
            "spx": fd.compute_stats(spx_220),
            "vix": fd.compute_stats(vix_220),
        }
        fd.enrich_derived_stats(stats_map, {"spx": spx_220, "vix": vix_220})
        self.assertEqual(stats_map["spx"]["rv20"], rv20)
        self.assertEqual(stats_map["spx"]["ma200"], ma200)
        self.assertEqual(stats_map["spx"]["vs_ma200_pct"], dev)
        self.assertIsNotNone(stats_map["spx"]["rsi_14"])
        self.assertEqual(stats_map["vix"]["rv20"], rv20)
        self.assertAlmostEqual(stats_map["vix"]["vrp"], round(25.0 - rv20, 2), places=2)

        # Short fallback preserves previous values
        prev_p = {"spx": {"stats": dict(stats_map["spx"])},
                  "indicators": {"vix": {"stats": dict(stats_map["vix"])}}}
        short_stats = {"spx": {}, "vix": {}}
        fd.enrich_derived_stats(
            short_stats,
            {"spx": spx_220[-5:], "vix": vix_220[-5:]},
            prev_payload=prev_p,
        )
        self.assertEqual(short_stats["spx"]["rsi_14"], stats_map["spx"]["rsi_14"])
        self.assertEqual(short_stats["vix"]["rv20"], rv20)

        # 4. Term structure historical comparison snapshots (5d & 20d ago)
        base_d = dt.date(2026, 9, 1)
        tdates = []
        d = base_d
        while len(tdates) < 40:
            if d.weekday() < 5:
                tdates.append(d.isoformat())
            d += dt.timedelta(days=1)
        term_pairs = {
            k: [{"date": ds, "value": round(15.0 + i * 0.2 + idx, 2)} for i, ds in enumerate(tdates)]
            for idx, k in enumerate(("vix1d", "vix9d", "vix", "vix3m", "vix6m"))
        }
        cmp = fd.build_term_history_snapshots(term_pairs, offsets=(5, 20))
        self.assertEqual(set(cmp.keys()), {"d5", "d20"})
        self.assertEqual(cmp["d5"]["date"], tdates[-6])
        self.assertEqual(cmp["d20"]["date"], tdates[-21])
        self.assertEqual(cmp["d5"]["vix"], term_pairs["vix"][-6]["value"])
        self.assertEqual(cmp["d20"]["vix3m"], term_pairs["vix3m"][-21]["value"])

        # 5. Status push includes RV20/VRP and RSI/MA200 context
        p_msg = _make_payload(vix=28.0)
        p_msg["indicators"]["vix"]["stats"] = {"rv20": 18.5, "vrp": 9.5}
        p_msg["spx"]["stats"] = {"rsi_14": 34.2, "ma200": 6800.0, "vs_ma200_pct": 5.59, "rv20": 18.5}
        _, body, _ = fd.build_status_message(p_msg)
        self.assertIn("RV20 18.5 / VRP +9.5", body)
        self.assertIn("RSI 34.2", body)
        self.assertIn("距MA200 +5.6%", body)
        self.assertIn("期权卖方窗口：", body)

    def test_aggressive_options_seller_windows_and_push_channel_styles(self):
        # 1. Panic high-premium Sell Put (VIX 28.29 + inverted + calm credit/bond)
        p_gold = _make_payload(vix=28.29, vix3m=26.29, move=97.5, hy=372, vix_pct=-4.0)
        p_gold["indicators"]["vix"]["stats"] = {"pct_rank": 98, "vrp": 6.5}
        p_gold["spx"]["stats"] = {"rsi_14": 37.0, "vs_ma200_pct": 2.0}
        opt_gold = fd.evaluate_options_window(p_gold)
        self.assertEqual(opt_gold["action"], "sell_put")
        self.assertEqual(opt_gold["sell_put"]["level"], "critical")
        self.assertEqual(opt_gold["sell_put"]["tag"], "高溢价黄金窗")
        self.assertIn("利于吃降波", opt_gold["summary"])
        self.assertEqual(opt_gold["sell_call"]["level"], "normal")

        # 2. Systemic crisis hard veto blocks Sell Put
        p_veto = _make_payload(vix=42.0, vix3m=34.0, move=160.0, hy=630)
        p_veto["indicators"]["vix"]["stats"] = {"pct_rank": 100, "vrp": -6.5}
        opt_veto = fd.evaluate_options_window(p_veto)
        self.assertEqual(opt_veto["action"], "caution")
        self.assertEqual(opt_veto["sell_put"]["level"], "normal")
        self.assertIn("HY OAS 630bp", opt_veto["caution"])
        self.assertIn("VRP -6.5", opt_veto["caution"])

        # 3. Overbought bull Sell Call strong window
        p_call = _make_payload(vix=14.0, vix3m=16.5, skew=145.0, move=88.0, hy=310)
        p_call["spx"]["change_pct"] = 0.6
        p_call["spx"]["stats"] = {"rsi_14": 73.0, "vs_ma200_pct": 11.2}
        opt_call = fd.evaluate_options_window(p_call)
        self.assertEqual(opt_call["action"], "sell_call")
        self.assertEqual(opt_call["sell_call"]["level"], "critical")
        self.assertEqual(opt_call["sell_call"]["tag"], "过热锁利窗")

        # 4. High-vol bounce dual-sell window (both Put & Call active)
        p_both = _make_payload(vix=26.0, vix3m=26.5, move=102.0, hy=380)
        p_both["indicators"]["vix"]["stats"] = {"pct_rank": 90, "vrp": 4.0}
        p_both["spx"]["change_pct"] = 1.4
        p_both["spx"]["stats"] = {"rsi_14": 53.0, "vs_ma200_pct": 1.0}
        opt_both = fd.evaluate_options_window(p_both)
        self.assertEqual(opt_both["action"], "both")
        self.assertEqual(opt_both["sell_put"]["level"], "warning")
        self.assertEqual(opt_both["sell_call"]["level"], "critical")

        # 5. End-to-end push: opportunity cards use blue/indigo & Bark active (never red/critical siren, no recovery notice)
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "alert_state.json"
            sent_feishu = []
            sent_bark = []
            with mock.patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "http://fake", "BARK_URL": "http://fake"}), \
                 mock.patch.object(fd, "send_feishu_card", side_effect=lambda *a: (sent_feishu.append(a), True)[1]), \
                 mock.patch.object(fd, "send_bark", side_effect=lambda *a: (sent_bark.append(a), True)[1]):
                t0 = dt.datetime(2026, 11, 25, 22, 0, tzinfo=dt.timezone.utc)
                _, s1 = fd.process_alerts(p_gold, state_path, t0)
                self.assertIn("opt_sell_put", s1)
                opt_feishu = [x for x in sent_feishu if "Sell Put" in x[0]]
                opt_bark = [x for x in sent_bark if "Sell Put" in x[0]]
                self.assertEqual(len(opt_feishu), 1)
                self.assertEqual(opt_feishu[0][2], "indigo")
                self.assertEqual(len(opt_bark), 1)
                self.assertEqual(opt_bark[0][2], "warning")  # maps to Bark active, not critical
                # Returning to calm sends no noisy recovery notice for opt_sell_put
                p_calm = _make_payload(vix=14.0, vix3m=17.0, move=90.0, hy=330)
                _, s2 = fd.process_alerts(p_calm, state_path, t0 + dt.timedelta(hours=2))
                self.assertNotIn("opt_sell_put:resolved", s2)

    def test_symmetric_overheating_complacency_alerts_and_recovery(self):
        # 1. VIX low complacency + hysteresis (<13 warn / <11 critical, +5% hysteresis)
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=13.0, vix3m=14.5))["vix_low"]["level"], "normal")
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=12.5, vix3m=14.5))["vix_low"]["level"], "warning")
        # Holds warning at 13.4 (< 13 * 1.05 = 13.65), clears at 13.7
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=13.4, vix3m=15.0), {"vix_low": "warning"})["vix_low"]["level"],
            "warning",
        )
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=13.7, vix3m=15.0), {"vix_low": "warning"})["vix_low"]["level"],
            "normal",
        )
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=10.8, vix3m=14.0))["vix_low"]["level"], "critical")
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=11.4, vix3m=14.5), {"vix_low": "critical"})["vix_low"]["level"],
            "critical",
        )
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=11.8, vix3m=14.5), {"vix_low": "critical"})["vix_low"]["level"],
            "warning",
        )

        # 2. Deep contango alert (<0.85 warn / <0.80 critical, gated on VIX < 20)
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=14.0, vix3m=17.0))["term_contango"]["level"], "warning")
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=12.0, vix3m=15.5))["term_contango"]["level"], "critical")
        # Hysteresis: 14.6 / 17.0 = 0.859 (< 0.87) holds warning; 15.0 / 17.0 = 0.882 clears
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=14.6, vix3m=17.0), {"term_contango": "warning"})["term_contango"]["level"],
            "warning",
        )
        self.assertEqual(
            fd.evaluate_alerts(_make_payload(vix=15.0, vix3m=17.0), {"term_contango": "warning"})["term_contango"]["level"],
            "normal",
        )
        # High VIX (>= 20) with steep contango is event kink, NOT complacency
        self.assertEqual(fd.evaluate_alerts(_make_payload(vix=24.0, vix3m=30.0))["term_contango"]["level"], "normal")

        # 3. Overheat combo alert (VIX < 13 AND VIX/VIX3M < 0.85; critical with RSI >= 70 or SKEW >= 145)
        p_oh_warn = _make_payload(vix=12.2, vix3m=14.8, skew=132.0, move=88.0, hy=315)
        p_oh_warn["spx"]["stats"] = {"rsi_14": 58.0, "vs_ma200_pct": 6.0}
        p_oh_warn["composite"] = {
            "score": 12,
            "change": -2,
            "chg_5d": -8,
            "components": {"vix": 8, "move": 15, "hy_oas": 12, "vvix": 14},
            "history": [{"date": "2026-11-25", "value": 12}],
        }
        ev_oh = fd.evaluate_alerts(p_oh_warn)
        self.assertEqual(ev_oh["overheat"]["level"], "warning")
        self.assertEqual(ev_oh["composite_low"]["level"], "warning")
        # Composite low hysteresis: 18 (< 15+5=20) holds warning, 20 clears
        p_oh_warn["composite"]["score"] = 18
        self.assertEqual(
            fd.evaluate_alerts(p_oh_warn, {"composite_low": "warning"})["composite_low"]["level"],
            "warning",
        )
        p_oh_warn["composite"]["score"] = 20
        self.assertEqual(
            fd.evaluate_alerts(p_oh_warn, {"composite_low": "warning"})["composite_low"]["level"],
            "normal",
        )

        # Confirmed critical overheat via SPX RSI >= 70
        p_oh_crit = _make_payload(vix=12.2, vix3m=14.8, skew=132.0, move=88.0, hy=315)
        p_oh_crit["spx"]["stats"] = {"rsi_14": 71.5, "vs_ma200_pct": 8.0}
        self.assertEqual(fd.evaluate_alerts(p_oh_crit)["overheat"]["level"], "critical")

        # 4. Attribution, options window, and status pushes reflect low-vol complacency
        attr_oh = fd.cross_market_attribution(p_oh_warn)
        self.assertEqual(attr_oh["regime"], "低波自满 · 警惕过热见顶")
        self.assertEqual(attr_oh["tone"], "b-purple")
        self.assertIn("深度升水", attr_oh["summary"])

        opt_comp = fd.evaluate_options_window(p_oh_warn)
        self.assertEqual(opt_comp["action"], "complacent")
        self.assertEqual(opt_comp["tone"], "b-purple")
        self.assertIn("宜买保护", opt_comp["label"])

        p_oh_call = _make_payload(vix=12.2, vix3m=14.8, skew=132.0, move=88.0, hy=315)
        p_oh_call["spx"]["stats"] = {"rsi_14": 66.0, "vs_ma200_pct": 3.0}
        opt_call = fd.evaluate_options_window(p_oh_call)
        self.assertEqual(opt_call["action"], "sell_call")
        self.assertEqual(opt_call["sell_call"]["level"], "warning")
        self.assertIn("低波深度升水", opt_call["summary"])

        _, status_body, status_tpl = fd.build_status_message(p_oh_warn)
        self.assertEqual(status_tpl, "purple")
        self.assertIn("低波自满，警惕过热", status_body)
        self.assertIn("深度升水(自满)", status_body)
        card = fd.build_status_feishu_card(p_oh_warn)
        self.assertEqual(card["header"]["template"], "purple")
        chart_el = next(e for e in card["body"]["elements"] if e["tag"] == "chart")
        self.assertEqual(chart_el["chart_spec"]["color"], ["#7c3aed"])

        # 5. End-to-end process_alerts: purple/carmine card + Bark active + recovery notice
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "alert_state.json"
            sent_feishu = []
            sent_bark = []
            with mock.patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "http://fake", "BARK_URL": "http://fake"}), \
                 mock.patch.object(fd, "send_feishu_card", side_effect=lambda *a: (sent_feishu.append(a), True)[1]), \
                 mock.patch.object(fd, "send_bark", side_effect=lambda *a: (sent_bark.append(a), True)[1]):
                t0 = dt.datetime(2026, 11, 25, 22, 0, tzinfo=dt.timezone.utc)
                _, s1 = fd.process_alerts(p_oh_crit, state_path, t0)
                self.assertIn("vix_low", s1)
                self.assertIn("term_contango", s1)
                self.assertIn("overheat", s1)
                oh_feishu = [x for x in sent_feishu if "低波过热见顶预警" in x[0]]
                vix_low_feishu = [x for x in sent_feishu if "VIX 低波自满" in x[0]]
                self.assertEqual(len(oh_feishu), 1)
                self.assertEqual(oh_feishu[0][2], "carmine")  # critical overheat -> carmine
                self.assertEqual(vix_low_feishu[0][2], "purple")  # warning overheat -> purple
                # Overheat never uses Bark critical DND siren
                self.assertTrue(all(x[2] == "warning" for x in sent_bark if "过热预警" in x[0]))

                # Clear back to normal calm -> recovery notices sent
                p_norm = _make_payload(vix=15.0, vix3m=16.5, move=95.0, hy=340)
                _, s2 = fd.process_alerts(p_norm, state_path, t0 + dt.timedelta(hours=3))
                self.assertIn("vix_low:resolved", s2)
                self.assertIn("term_contango:resolved", s2)
                self.assertIn("overheat:resolved", s2)
                self.assertTrue(any("【过热预警·解除】低波过热见顶预警" in x[0] for x in sent_feishu))

    def test_daily_premarket_and_postmarket_push_schedule_and_dedup(self):
        # 1. DST-aware premarket window (08:30-09:29 ET)
        # Summer EDT (UTC-4): 2026-07-08 13:00 UTC = 09:00 EDT (due); 14:00 UTC = 10:00 EDT (skip)
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 7, 8, 13, 0, tzinfo=dt.timezone.utc))[:2],
            (True, "premarket"),
        )
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 7, 8, 14, 0, tzinfo=dt.timezone.utc))[:2],
            (False, None),
        )
        # Winter EST (UTC-5): 2026-12-01 13:00 UTC = 08:00 EST (skip); 14:00 UTC = 09:00 EST (due)
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 12, 1, 13, 0, tzinfo=dt.timezone.utc))[:2],
            (False, None),
        )
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc))[:2],
            (True, "premarket"),
        )

        # 2. Postmarket window + early close (Black Friday 2026-11-27 closes 13:00 EST = 18:00 UTC)
        self.assertEqual(
            fd.daily_push_due("postmarket", dt.datetime(2026, 12, 1, 20, 0, tzinfo=dt.timezone.utc))[:2],
            (False, None),  # 15:00 EST still open
        )
        self.assertEqual(
            fd.daily_push_due("postmarket", dt.datetime(2026, 12, 1, 23, 30, tzinfo=dt.timezone.utc))[:2],
            (True, "postmarket"),  # 18:30 EST settled
        )
        self.assertEqual(
            fd.daily_push_due("auto", dt.datetime(2026, 11, 27, 18, 45, tzinfo=dt.timezone.utc))[:2],
            (True, "postmarket"),  # 13:45 EST on half-day
        )

        # 3. NYSE holidays & weekends are always skipped
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 11, 26, 14, 0, tzinfo=dt.timezone.utc))[:2],
            (False, None),  # Thanksgiving
        )
        self.assertEqual(
            fd.daily_push_due("postmarket", dt.datetime(2026, 11, 26, 23, 30, tzinfo=dt.timezone.utc))[:2],
            (False, None),  # Thanksgiving
        )
        self.assertEqual(
            fd.daily_push_due("premarket", dt.datetime(2026, 11, 28, 14, 0, tzinfo=dt.timezone.utc))[:2],
            (False, None),  # Saturday
        )

        # 4. End-to-end delivery, per-channel retry, state preservation across process_alerts, next-day reset
        payload = _make_payload(vix=18.0, vix3m=20.0, date="2026-12-01")
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "alert_state.json"
            sent_feishu = []
            sent_bark = []
            bark_ok = [False]  # fail Bark on very first call to test partial retry

            def fake_feishu(title, body, template, card=None):
                sent_feishu.append((title, template, card))
                return True

            def fake_bark(title, body, level):
                sent_bark.append((title, level))
                return bark_ok[0]

            with mock.patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "http://fake", "BARK_URL": "http://fake"}), \
                 mock.patch.object(fd, "send_feishu_card", side_effect=fake_feishu), \
                 mock.patch.object(fd, "send_bark", side_effect=fake_bark):
                t_pre = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc)
                s1 = fd.process_daily_push(payload, state_path, t_pre, "premarket")
                self.assertEqual(s1, ["feishu"])
                self.assertEqual(sent_feishu[-1][0], "【盘前播报】市场监控状态")
                self.assertIn("美股盘前", sent_feishu[-1][2]["header"]["subtitle"]["content"])

                # Retry after Bark recovers: sends ONLY Bark, never duplicates Feishu
                bark_ok[0] = True
                s2 = fd.process_daily_push(payload, state_path, t_pre + dt.timedelta(minutes=5), "premarket")
                self.assertEqual(s2, ["bark"])
                self.assertEqual(len(sent_feishu), 1)
                self.assertEqual(sent_bark[-1], ("【盘前播报】市场监控状态", "warning"))

                # Third call same day -> fully deduped
                s3 = fd.process_daily_push(payload, state_path, t_pre + dt.timedelta(minutes=10), "premarket")
                self.assertEqual(s3, [])

                # process_alerts must preserve daily_push state
                fd.process_alerts(payload, state_path, t_pre + dt.timedelta(minutes=15))
                s4 = fd.process_daily_push(payload, state_path, t_pre + dt.timedelta(minutes=20), "premarket")
                self.assertEqual(s4, [])

                # Same day postmarket -> fires independently on both channels
                t_post = dt.datetime(2026, 12, 1, 23, 30, tzinfo=dt.timezone.utc)
                s5 = fd.process_daily_push(payload, state_path, t_post, "postmarket")
                self.assertEqual(s5, ["feishu", "bark"])
                self.assertEqual(sent_feishu[-1][0], "【盘后播报】市场监控状态")
                self.assertIn("美股盘后", sent_feishu[-1][2]["header"]["subtitle"]["content"])
                self.assertEqual(sent_bark[-1], ("【盘后播报】市场监控状态", "warning"))

                # Duplicate postmarket same day -> skipped
                self.assertEqual(
                    fd.process_daily_push(payload, state_path, t_post + dt.timedelta(minutes=10), "postmarket"),
                    [],
                )

                # Next trading day premarket -> sends again
                t_next = dt.datetime(2026, 12, 2, 14, 0, tzinfo=dt.timezone.utc)
                s6 = fd.process_daily_push(payload, state_path, t_next, "premarket")
                self.assertEqual(s6, ["feishu", "bark"])


if __name__ == "__main__":
    unittest.main()
