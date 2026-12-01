"""Cross-language parity (Python vs root index.html JS) and HTML link checks."""
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import fetch_dashboard as fd  # noqa: E402


def _extract_js_snippet():
    html = (REPO / "index.html").read_text(encoding="utf-8")
    m = re.search(r"<script>([\s\S]*)</script>", html)
    assert m, "missing <script> in index.html"
    js = m.group(1)
    # Strip DOM-touching immediate invocations so we can evaluate pure logic in Node.
    # Extract the status bands block + NYSE calendar + alert logic cleanly.
    start1 = js.index("const DEFAULT_STATUS_BANDS = {")
    end1 = js.index("/* 胶囊条简写标签")
    start2 = js.index("/* ---- NYSE 交易日历")
    end2 = js.index("/* ---- 美股开闭市与美东时钟")
    start3 = js.index("const DEFAULT_ALERT_THRESHOLDS = {")
    end3 = js.index("function fmtBJ(")
    return "\n".join([js[start1:end1], js[start2:end2], js[start3:end3]])


@unittest.skipUnless(shutil.which("node"), "node is required for JS parity tests")
class PythonJsParityTests(unittest.TestCase):
    def test_status_bands_calendar_and_alerts_match(self):
        snippet = _extract_js_snippet()
        status_cases = [
            ("vix", 12.2, 1.0, 0.12),    # <13 -> 自满 (b-purple)
            ("vix", 12.2, 15.0, 1.6),    # calm (<20) + >=10% -> 异动
            ("vix", 15.0, 2.0, 0.3),
            ("vix", 15.0, 12.0, 1.8),    # calm + >=10% -> 异动
            ("vix", 26.62, -25.83, -9.27),  # not calm -> 警惕
            ("vix", 35.0, 5.0, 1.6),
            ("vix", 42.0, 20.0, 7.0),
            ("vvix", 65.0, 15.0, 8.5),   # <70 not in calm [70,120)
            ("vvix", 110.0, -14.0, -18.0),  # calm -> 异动
            ("vvix", 135.0, 2.0, 2.5),
            ("vvix", 145.0, 2.0, 3.0),
            ("skew", 115.0, 11.0, 11.5),  # calm -> 异动
            ("skew", 130.0, 1.0, 1.2),
            ("skew", 142.06, 2.08, 2.9),
            ("move", 55.0, 12.0, 6.0),
            ("move", 97.54, -1.32, -1.3),
            ("move", 100.0, 12.0, 10.7),  # calm -> 异动
            ("move", 125.0, 3.0, 3.6),    # 债市偏高
            ("move", 145.0, 5.0, 7.0),
            ("hy_oas", 280, 12.0, 30),    # <300 not calm -> 信用偏紧
            ("hy_oas", 372, 2.48, 9),     # calm, <25bp -> 信用常态
            ("hy_oas", 372, 7.2, 25),     # calm, >=25bp -> 异动
            ("hy_oas", 600, 1.0, 6),
            ("hy_oas", 850, 1.0, 8),
            ("hy_oas", 1050, 1.0, 10),
        ]
        years = [2022, 2025, 2026, 2027]
        lag_cases = [
            ("2026-11-25", "2026-11-25"),
            ("2026-11-25", "2026-11-26"),
            ("2026-11-25", "2026-11-27"),
            ("2026-11-20", "2026-11-25"),
        ]
        attr_cases = [
            {
                "indicators": {
                    "vix": {"value": 15.0, "change_pct": 1.0, "date": "2026-11-25"},
                    "vvix": {"value": 95.0, "change_pct": 0.5, "date": "2026-11-25"},
                    "skew": {"value": 144.0, "change_pct": 1.0, "date": "2026-11-25"},
                    "move": {"value": 95.0, "change_pct": 0.2, "date": "2026-11-24"},
                    "hy_oas": {"value_bp": 350, "prev_value_bp": 350, "change_bp": 0, "date": "2026-11-23"},
                },
                "term_structure": {"vix": 15.0, "vix3m": 18.0, "date": "2026-11-25"},
            },
            {
                "indicators": {
                    "vix": {"value": 28.29, "change_pct": 7.32, "date": "2026-11-25"},
                    "vvix": {"value": 115.38, "change_pct": 2.0, "date": "2026-11-25"},
                    "skew": {"value": 140.0, "change_pct": 0.5, "date": "2026-11-25"},
                    "move": {"value": 97.54, "change_pct": -1.32, "date": "2026-11-24"},
                    "hy_oas": {"value_bp": 372, "prev_value_bp": 363, "change_bp": 9, "date": "2026-11-23"},
                },
                "term_structure": {"vix": 28.29, "vix3m": 26.29, "date": "2026-11-25"},
            },
            {
                "indicators": {
                    "vix": {"value": 36.0, "change_pct": 15.0, "date": "2026-11-25"},
                    "vvix": {"value": 145.0, "change_pct": 12.0, "date": "2026-11-25"},
                    "skew": {"value": 135.0, "change_pct": -2.0, "date": "2026-11-25"},
                    "move": {"value": 142.0, "change_pct": 5.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 540, "prev_value_bp": 510, "change_bp": 30, "date": "2026-11-24"},
                },
                "term_structure": {"vix": 36.0, "vix3m": 32.0, "date": "2026-11-25"},
            },
            {
                "indicators": {
                    "vix": {"value": 12.2, "change_pct": -1.5, "date": "2026-11-25"},
                    "vvix": {"value": 82.0, "change_pct": -0.5, "date": "2026-11-25"},
                    "skew": {"value": 148.0, "change_pct": 1.2, "date": "2026-11-25"},
                    "move": {"value": 86.0, "change_pct": -0.3, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 305, "prev_value_bp": 307, "change_bp": -2, "date": "2026-11-24"},
                },
                "spx": {"value": 7600.0, "change_pct": 0.4, "date": "2026-11-25", "stats": {"rsi_14": 71.2, "vs_ma200_pct": 9.5}},
                "term_structure": {"vix": 12.2, "vix3m": 14.8, "date": "2026-11-25"},
                "composite": {"score": 11, "change": -2, "chg_5d": -7, "history": [{"date": "2026-11-25", "value": 11}]},
            },
        ]
        opt_cases = [
            # 1. Calm neutral
            {
                "indicators": {
                    "vix": {"value": 14.5, "change_pct": 0.5, "date": "2026-11-25", "stats": {"pct_rank": 20, "vrp": 2.0}},
                    "vvix": {"value": 90.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "skew": {"value": 125.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "move": {"value": 90.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 340, "prev_value_bp": 340, "change_bp": 0, "date": "2026-11-24"},
                },
                "spx": {"value": 7100.0, "change_pct": 0.2, "date": "2026-11-25", "stats": {"rsi_14": 54.0, "vs_ma200_pct": 4.0}},
                "term_structure": {"vix": 14.5, "vix3m": 17.5, "date": "2026-11-25"},
            },
            # 2. Panic high-premium Sell Put (2026-11-25 style)
            {
                "indicators": {
                    "vix": {"value": 28.29, "change_pct": -5.0, "date": "2026-11-25", "stats": {"pct_rank": 98, "vrp": 6.5}},
                    "vvix": {"value": 115.38, "change_pct": -4.2, "date": "2026-11-25"},
                    "skew": {"value": 138.0, "change_pct": 0.5, "date": "2026-11-25"},
                    "move": {"value": 97.54, "change_pct": -1.32, "date": "2026-11-24"},
                    "hy_oas": {"value_bp": 372, "prev_value_bp": 363, "change_bp": 9, "date": "2026-11-23"},
                },
                "spx": {"value": 7182.78, "change_pct": -0.25, "date": "2026-11-25", "stats": {"rsi_14": 36.5, "vs_ma200_pct": 2.1}},
                "term_structure": {"vix": 28.29, "vix3m": 26.29, "date": "2026-11-25"},
            },
            # 3. Systemic credit meltdown veto (HY >= 600 & VRP < -5)
            {
                "indicators": {
                    "vix": {"value": 42.0, "change_pct": 18.0, "date": "2026-11-25", "stats": {"pct_rank": 100, "vrp": -6.2}},
                    "vvix": {"value": 155.0, "change_pct": 10.0, "date": "2026-11-25"},
                    "skew": {"value": 122.0, "change_pct": -3.0, "date": "2026-11-25"},
                    "move": {"value": 160.0, "change_pct": 8.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 640, "prev_value_bp": 605, "change_bp": 35, "date": "2026-11-24", "stats": {"chg_5d": 82}},
                },
                "spx": {"value": 6100.0, "change_pct": -3.5, "date": "2026-11-25", "stats": {"rsi_14": 24.0, "vs_ma200_pct": -9.5}},
                "term_structure": {"vix": 42.0, "vix3m": 34.0, "date": "2026-11-25"},
            },
            # 4. Overbought bull Sell Call strong
            {
                "indicators": {
                    "vix": {"value": 13.8, "change_pct": 3.5, "date": "2026-11-25", "stats": {"pct_rank": 15, "vrp": 3.0}},
                    "vvix": {"value": 85.0, "change_pct": 1.0, "date": "2026-11-25"},
                    "skew": {"value": 146.0, "change_pct": 1.5, "date": "2026-11-25"},
                    "move": {"value": 88.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 310, "prev_value_bp": 310, "change_bp": 0, "date": "2026-11-24"},
                },
                "spx": {"value": 7800.0, "change_pct": 0.7, "date": "2026-11-25", "stats": {"rsi_14": 73.5, "vs_ma200_pct": 11.4}},
                "term_structure": {"vix": 13.8, "vix3m": 16.5, "date": "2026-11-25"},
            },
            # 5. High-vol bounce dual-sell (both Put + Call)
            {
                "indicators": {
                    "vix": {"value": 26.2, "change_pct": -4.0, "date": "2026-11-25", "stats": {"pct_rank": 92, "vrp": 4.2}},
                    "vvix": {"value": 118.0, "change_pct": -5.0, "date": "2026-11-25"},
                    "skew": {"value": 132.0, "change_pct": 0.2, "date": "2026-11-25"},
                    "move": {"value": 102.0, "change_pct": -1.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 385, "prev_value_bp": 385, "change_bp": 0, "date": "2026-11-24"},
                },
                "spx": {"value": 7300.0, "change_pct": 1.4, "date": "2026-11-25", "stats": {"rsi_14": 53.0, "vs_ma200_pct": 1.5}},
                "term_structure": {"vix": 26.2, "vix3m": 26.8, "date": "2026-11-25"},
            },
            # 6. Low-vol complacency + deep contango (hedge/complacent hint)
            {
                "indicators": {
                    "vix": {"value": 12.2, "change_pct": -1.0, "date": "2026-11-25", "stats": {"pct_rank": 5, "vrp": 1.8}},
                    "vvix": {"value": 82.0, "change_pct": -0.5, "date": "2026-11-25"},
                    "skew": {"value": 134.0, "change_pct": 0.2, "date": "2026-11-25"},
                    "move": {"value": 86.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 310, "prev_value_bp": 310, "change_bp": 0, "date": "2026-11-24"},
                },
                "spx": {"value": 7550.0, "change_pct": 0.2, "date": "2026-11-25", "stats": {"rsi_14": 59.0, "vs_ma200_pct": 4.2}},
                "term_structure": {"vix": 12.2, "vix3m": 14.8, "date": "2026-11-25"},
            },
            # 7. Low-vol complacency + overbought RSI -> Sell Call warning with collar hint
            {
                "indicators": {
                    "vix": {"value": 12.2, "change_pct": -1.0, "date": "2026-11-25", "stats": {"pct_rank": 5, "vrp": 1.8}},
                    "vvix": {"value": 82.0, "change_pct": -0.5, "date": "2026-11-25"},
                    "skew": {"value": 134.0, "change_pct": 0.2, "date": "2026-11-25"},
                    "move": {"value": 86.0, "change_pct": 0.0, "date": "2026-11-25"},
                    "hy_oas": {"value_bp": 310, "prev_value_bp": 310, "change_bp": 0, "date": "2026-11-24"},
                },
                "spx": {"value": 7680.0, "change_pct": 0.3, "date": "2026-11-25", "stats": {"rsi_14": 66.5, "vs_ma200_pct": 3.5}},
                "term_structure": {"vix": 12.2, "vix3m": 14.8, "date": "2026-11-25"},
            },
        ]
        node_script = (
            snippet
            + "\nconst input = JSON.parse(require('fs').readFileSync(0,'utf8'));\n"
            + "const out = {\n"
            + "  status_bands: DEFAULT_STATUS_BANDS,\n"
            + "  alert_thresholds: DEFAULT_ALERT_THRESHOLDS,\n"
            + "  options_signal: DEFAULT_OPTIONS_SIGNAL,\n"
            + "  statuses: input.status_cases.map(([k,v,p,a]) => statusFor(k,v,p,a)),\n"
            + "  holidays: Object.fromEntries(input.years.map(y => [y, [...nyseHolidays(y)].sort()])),\n"
            + "  early: Object.fromEntries(input.years.map(y => [y, [...nyseEarlyCloses(y)].sort()])),\n"
            + "  lags: input.lag_cases.map(([a,b]) => nyseTradingLag(a,b)),\n"
            + "  attributions: input.attr_cases.map(d => computeAttribution(d)),\n"
            + "  options_windows: input.opt_cases.map(d => computeOptionsWindow(d)),\n"
            + "  alert_levels: input.attr_cases.map(d => Object.fromEntries(['vix','vix_low','term','term_contango','overheat','composite_low'].map(k => [k, alertLevel(k, d)]))),\n"
            + "  expected_dates: Object.fromEntries(['vix','vix_low','move','hy_oas','hy_widen','term','term_contango','overheat'].map(k => [k, alertExpectedDate(k, input.attr_cases[0])])),\n"
            + "};\n"
            + "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run(
            ["node", "-e", node_script],
            input=json.dumps({
                "status_cases": status_cases,
                "years": years,
                "lag_cases": lag_cases,
                "attr_cases": attr_cases,
                "opt_cases": opt_cases,
            }),
            capture_output=True, text=True, check=True,
        )
        js_out = json.loads(proc.stdout)

        # 1. Exact STATUS_BANDS config match + ALERT_THRESHOLDS key/threshold parity
        self.assertEqual(js_out["status_bands"], fd.STATUS_BANDS)
        self.assertEqual(js_out["options_signal"], fd.OPTIONS_SIGNAL_CONFIG)
        self.assertEqual(set(js_out["alert_thresholds"].keys()), set(fd.ALERT_THRESHOLDS.keys()))
        for k, py_spec in fd.ALERT_THRESHOLDS.items():
            js_spec = js_out["alert_thresholds"][k]
            for field in (
                "warning", "critical", "warning_5d", "vix", "vvix", "move",
                "term", "rsi", "skew", "vix_max", "hyst_abs", "hyst_vix",
                "hyst_term", "direction", "event", "kind",
            ):
                self.assertEqual(js_spec.get(field), py_spec.get(field), "alert spec %s.%s mismatch" % (k, field))

        # 2. Exact statusFor parity on every test case
        for case, js_res in zip(status_cases, js_out["statuses"]):
            py_res = fd.status_label(*case)
            self.assertEqual(js_res, py_res, "mismatch on %r" % (case,))

        # 3. Exact NYSE holiday & early-close calendar parity
        for y in years:
            py_hol = sorted(d.isoformat() for d in fd._nyse_holidays(y))
            py_early = sorted(d.isoformat() for d in fd._nyse_early_closes(y))
            self.assertEqual(js_out["holidays"][str(y)], py_hol, "holidays %d" % y)
            self.assertEqual(js_out["early"][str(y)], py_early, "early %d" % y)

        # 4. Exact trading lag parity
        for (a, b), js_lag in zip(lag_cases, js_out["lags"]):
            self.assertEqual(js_lag, fd._trading_lag(a, b))

        # 5. Cross-market attribution, options-seller window & raw alert-level parity
        for case, js_attr in zip(attr_cases, js_out["attributions"]):
            self.assertEqual(js_attr, fd.cross_market_attribution(case))
        for case, js_opt in zip(opt_cases, js_out["options_windows"]):
            self.assertEqual(js_opt, fd.evaluate_options_window(case))
        for case, js_lvls in zip(attr_cases, js_out["alert_levels"]):
            py_ev = fd.evaluate_alerts(case)
            for k, js_lvl in js_lvls.items():
                py_lvl = py_ev[k]["level"] if k in py_ev else "normal"
                self.assertEqual(js_lvl, py_lvl, "alertLevel mismatch for %s" % k)

        # 6. Per-indicator alert date alignment (regression for MOVE date mismatch bug)
        self.assertEqual(js_out["expected_dates"], {
            "vix": "2026-11-25",
            "vix_low": "2026-11-25",
            "move": "2026-11-24",
            "hy_oas": "2026-11-23",
            "hy_widen": "2026-11-23",
            "term": "2026-11-25",
            "term_contango": "2026-11-25",
            "overheat": "2026-11-25",
        })


class HtmlLinkChecks(unittest.TestCase):
    def test_relative_links_resolve(self):
        pages = [REPO / "index.html"] + sorted((REPO / "metrics").glob("*/index.html"))
        self.assertGreaterEqual(len(pages), 7)  # root dashboard + 6 metric pages incl. skew
        href_re = re.compile(r'href="([^"]+)"')
        meta_link_re = re.compile(r'link:\s*"((?:\.\./)?metrics/[^"]+)"')
        for page in pages:
            text = page.read_text(encoding="utf-8")
            for href in href_re.findall(text):
                if "${" in href or href.startswith(("http://", "https://", "#", "data:", "mailto:")):
                    continue
                target = (page.parent / href.split("#")[0]).resolve()
                self.assertTrue(target.exists(), "%s links to missing %s" % (page, href))
            for link in meta_link_re.findall(text):
                target = (page.parent / link).resolve()
                self.assertTrue(target.exists(), "%s META link missing %s" % (page, link))


if __name__ == "__main__":
    unittest.main()
