#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""a-share-quant-agent market_tool.py 轻量零依赖单元测试（覆盖核心计算、复盘归因、双复权与日历）。"""

import argparse
import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import market_tool as mt  # noqa: E402


class TestExactRounding(unittest.TestCase):
    def test_limit_up_bankers_rounding_edge_cases(self):
        # 10.95 * 1.10 = 12.045 -> 交易所四舍五入应为 12.05（Python 原生 round 会错成 12.04）
        self.assertEqual(mt.calc_limit_price(10.95, 0.10, decimals=2), 12.05)
        # 10.05 * 1.10 = 11.055 -> 11.06
        self.assertEqual(mt.calc_limit_price(10.05, 0.10, decimals=2), 11.06)
        # 10.95 * 0.90 = 9.855 -> 9.86
        self.assertEqual(mt.calc_limit_price(10.95, -0.10, decimals=2), 9.86)

    def test_etf_3_decimal_rounding(self):
        # ETF 最小报价单位 0.001
        self.assertEqual(mt.calc_limit_price(0.573, 0.10, decimals=3), 0.63)
        self.assertEqual(mt._round_half_up(0.5425, 3), 0.543)


class TestReviewAttributionAndStats(unittest.TestCase):
    def _sample_data(self):
        return {
            "benchmarks": {
                "510300": {"name": "沪深300ETF", "big_move_pct": 1.5},
                "159516": {"name": "半导体设备ETF", "big_move_pct": 3.5},
                "002714": {"name": "牧原股份", "big_move_pct": 3.0},
            },
            "records": [
                {
                    "date": "2026-12-22",
                    "weekday": "周二",
                    "created_at": "2026-12-22 08:30:00",
                    "late_unscored": False,
                    "reviewed": True,
                    "predictions": {
                        "510300": {"direction": "涨", "confidence": "中", "magnitude": "小涨", "main_reason": "a", "counter_evidence": "b"},
                        "159516": {"direction": "涨", "confidence": "中", "magnitude": "小涨", "main_reason": "a", "counter_evidence": "b"},
                        "002714": {"direction": "涨", "confidence": "中", "magnitude": "小涨", "main_reason": "a", "counter_evidence": "b"},
                    },
                    "review": {
                        # 正确，但绝对波动 < 0.30%（有效波动只读指标不计入）
                        "510300": {"open": 4.0, "close": 4.008, "prev_close": 4.0, "close_to_close_pct": 0.20, "open_to_close_pct": 0.20, "verdict": "对（主因对）", "driver_verdict": "主因对"},
                        # 错误且为跳空反杀，绝对波动 >= 0.30%
                        "159516": {"open": 0.58, "close": 0.56, "prev_close": 0.57, "close_to_close_pct": -1.75, "open_to_close_pct": -3.45, "verdict": "错（跳空反杀）", "driver_verdict": "跳空反杀"},
                        # 错误且未归因（不得自动算作反向对）
                        "002714": {"open": 42.5, "close": 42.46, "prev_close": 42.5, "close_to_close_pct": -0.09, "open_to_close_pct": -0.09, "verdict": "错（未归因）"},
                    },
                    "event_stock": {"found": False, "not_found_reason": "事件太弱"},
                }
            ],
        }

    def test_compute_stats_no_default_counter_and_eff_volatility(self):
        st = mt.compute_stats(self._sample_data())
        self.assertEqual(st["dir_total"], 3)
        self.assertEqual(st["dir_correct"], 1)
        # 仅 159516 满足 |c2c| >= 0.30%，且错判 -> 0/1
        self.assertEqual(st["eff_dir_total"], 1)
        self.assertEqual(st["eff_dir_correct"], 0)
        # 归因严格区分：主因对 1，反向对 0，跳空反杀 1，均错 0，未归因 1
        self.assertEqual(st["driver_main"], 1)
        self.assertEqual(st["driver_counter"], 0)
        self.assertEqual(st["driver_gap_fade"], 1)
        self.assertEqual(st["driver_neither"], 0)
        self.assertEqual(st["driver_unattributed"], 1)

    def test_cmd_review_explicit_flags_and_default_unattributed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            data_path = os.path.join(tmpdir, "predictions_data.json")
            md_path = os.path.join(tmpdir, "预测记录.md")
            quotes_path = os.path.join(tmpdir, "quotes.json")

            base_data = self._sample_data()
            base_data["records"][0]["reviewed"] = False
            base_data["records"][0].pop("review", None)
            with open(data_path, "w", encoding="utf-8") as f:
                json.dump(base_data, f, ensure_ascii=False)

            quotes_payload = {
                "quotes": {
                    "510300": {"code": "510300", "open": 4.05, "price": 3.98, "prev_close": 4.00, "close_to_close_pct": -0.50, "open_to_close_pct": -1.73, "quote_date": "2026-12-22", "is_final_close": True, "source": "test"},
                    "159516": {"code": "159516", "open": 0.59, "price": 0.56, "prev_close": 0.57, "close_to_close_pct": -1.75, "open_to_close_pct": -5.08, "quote_date": "2026-12-22", "is_final_close": True, "source": "test"},
                    "002714": {"code": "002714", "open": 42.5, "price": 42.0, "prev_close": 42.5, "close_to_close_pct": -1.18, "open_to_close_pct": -1.18, "quote_date": "2026-12-22", "is_final_close": True, "source": "test"},
                }
            }
            with open(quotes_path, "w", encoding="utf-8") as f:
                json.dump(quotes_payload, f, ensure_ascii=False)

            with mock.patch.object(mt, "DATA_PATH", data_path), mock.patch.object(mt, "MD_PATH", md_path):
                # 1) 传 --counter 510300, --gap-fade 159516, 002714 不传 -> 默认未归因
                args = argparse.Namespace(
                    date="2026-12-22",
                    quotes_file=quotes_path,
                    counter=["510300"],
                    gap_fade=["159516"],
                    neither=None,
                )
                mt.cmd_review(args)
                with open(data_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                rev = saved["records"][0]["review"]
                self.assertEqual(rev["510300"]["driver_verdict"], "反向对")
                self.assertEqual(rev["159516"]["driver_verdict"], "跳空反杀")
                self.assertEqual(rev["002714"]["driver_verdict"], "未归因")
                self.assertEqual(rev["002714"]["verdict"], "错（未归因）")

                # 2) 冲突参数校验应拒绝退出
                bad_args = argparse.Namespace(
                    date="2026-12-22",
                    quotes_file=quotes_path,
                    counter=["510300"],
                    gap_fade=None,
                    neither=["510300"],
                )
                with self.assertRaises(SystemExit) as cm:
                    mt.cmd_review(bad_args)
                self.assertEqual(cm.exception.code, 1)


class TestFetchKlineAdj(unittest.TestCase):
    def test_fetch_kline_adj_modes(self):
        fake_resp = {
            "data": {
                "sz159516": {
                    "qfqday": [["2026-12-22", "0.57", "0.542", "0.572", "0.541", "5100000", {}, "0", "286100"]],
                    "hfqday": [["2026-12-22", "2.28", "2.168", "2.288", "2.164", "5100000", {}, "0", "286100"]],
                    "day": [["2026-12-22", "0.57", "0.542", "0.572", "0.541", "5100000", {}, "0", "286100"]],
                }
            }
        }
        seen_urls = []

        def fake_http_get(url, **kwargs):
            seen_urls.append(url)
            return json.dumps(fake_resp)

        with mock.patch.object(mt, "_http_get", side_effect=fake_http_get):
            qfq = mt.fetch_kline("sz159516", 5, adj="qfq")
            hfq = mt.fetch_kline("sz159516", 5, adj="hfq")
            bfq = mt.fetch_kline("sz159516", 5, adj="")

        self.assertEqual(qfq[0]["close"], 0.542)
        self.assertEqual(hfq[0]["close"], 2.168)
        self.assertEqual(bfq[0]["close"], 0.542)
        self.assertTrue(seen_urls[0].endswith(",qfq"))
        self.assertTrue(seen_urls[1].endswith(",hfq"))
        self.assertTrue(seen_urls[2].endswith(","))

        with self.assertRaises(ValueError):
            mt.fetch_kline("sz159516", 5, adj="invalid")


class TestTradingCalendar(unittest.TestCase):
    def test_known_trading_and_holiday_dates(self):
        self.assertEqual(mt.is_trading_day(datetime.date(2027, 1, 1)), (False, "元旦休市"))
        self.assertEqual(mt.is_trading_day(datetime.date(2026, 12, 22)), (True, "交易日"))
        self.assertEqual(mt.is_trading_day(datetime.date(2026, 12, 20)), (False, "周末休市（周日）"))


class TestPullbackV4Upgrade(unittest.TestCase):
    def _build_rows(self, trend_up: bool):
        # Construct 65 completed trading days (older than today_str)
        rows = []
        base = datetime.date(2026, 8, 1)
        for i in range(65):
            day = (base + datetime.timedelta(days=i)).isoformat()
            if trend_up:
                # Rising trend: 3.0 -> 5.5 so MA20 > MA60
                c = 3.0 + i * 0.04
            else:
                # Falling trend: 10.0 -> 6.0 so MA20 < MA60
                c = 10.0 - i * 0.06
            rows.append({"day": day, "open": c, "close": c, "high": c * 1.01, "low": c * 0.99, "vol": 100000.0, "amt_wan": 50000.0})
        # Inject Dongfang-Haiyang-like pattern:
        # idx -6: limit-up (+10%); idx -5,-4: grind higher to new peak; idx -3,-2,-1: 3-day washout (~17% dd), staying >= MA20 if trend_up
        c0 = rows[-7]["close"]
        lu_c = round(c0 * 1.10, 2)
        rows[-6].update({"open": c0, "close": lu_c, "high": lu_c, "low": c0})
        rows[-5].update({"open": lu_c, "close": round(lu_c * 1.03, 2), "high": round(lu_c * 1.05, 2), "low": lu_c})
        peak_h = round(lu_c * 1.18, 2)
        rows[-4].update({"open": round(lu_c * 1.03, 2), "close": round(lu_c * 1.12, 2), "high": peak_h, "low": round(lu_c * 1.02, 2)})
        rows[-3].update({"open": round(lu_c * 1.10, 2), "close": round(lu_c * 1.06, 2), "high": round(lu_c * 1.11, 2), "low": round(lu_c * 1.04, 2)})
        rows[-2].update({"open": round(lu_c * 1.05, 2), "close": round(lu_c * 1.00, 2), "high": round(lu_c * 1.06, 2), "low": round(lu_c * 0.99, 2)})
        # Yesterday close: ~17.8% below peak_h, still well above MA20 when trend_up
        y_c = round(peak_h * 0.822, 2)
        rows[-1].update({"open": round(y_c * 1.02, 2), "close": y_c, "high": round(y_c * 1.03, 2), "low": round(y_c * 0.98, 2)})
        return rows

    def test_v4_captures_trend_washout_and_rejects_downtrend(self):
        item = {"code": "002086", "name": "测试龙头", "price": 6.20, "open": 5.95, "high": 6.30, "low": 5.70, "pct": 7.5, "amt_yi": 30.0, "turnover_rate": 25.0}
        with mock.patch.object(mt, "fetch_kline_qfq", return_value=self._build_rows(trend_up=True)):
            res_up = mt._scan_one_stock(item, need_pullback=True, need_dip=False, need_surge=False, need_noon=False)
        self.assertIsNotNone(res_up["pullback"])
        self.assertEqual(res_up["pullback"]["pullback_type"], "多头洗盘1~4日反包")
        self.assertEqual(res_up["pullback"]["washout_days"], 3)

        with mock.patch.object(mt, "fetch_kline_qfq", return_value=self._build_rows(trend_up=False)):
            res_dn = mt._scan_one_stock(item, need_pullback=True, need_dip=False, need_surge=False, need_noon=False)
        self.assertIsNone(res_dn["pullback"])


class TestOverseasLeadSignals(unittest.TestCase):
    def test_sina_asia_holiday_and_preopen_guards(self):
        raw_ks = "韩国KOSPI指数,5245.5200,22.08,0.42,2:27 AM,14:27:00,2026-12-24,08:30:10,5293.3200,5223.4400,5297.6000,5236.9300,0"
        # 1) Normal same-day after 08:00 -> valid session, exact open_gap_pct = +1.34%
        ok = mt._parse_sina_asia_index(raw_ks, "^KS11", "2026-12-24", "08:30")
        self.assertTrue(ok["is_today_session"])
        self.assertEqual(ok["open_gap_pct"], 1.34)
        self.assertEqual(ok["live_pct"], 0.42)

        # 2) Korean Christmas holiday (2026-12-25) returns stale 2026-12-24 -> blocked!
        hol = mt._parse_sina_asia_index(raw_ks, "^KS11", "2026-12-25", "08:30")
        self.assertFalse(hol["is_today_session"])
        self.assertIn("2026-12-24", hol["stale_reason"])

        # 3) Before 08:00 BJT -> blocked!
        pre = mt._parse_sina_asia_index(raw_ks, "^KS11", "2026-12-24", "07:45")
        self.assertFalse(pre["is_today_session"])

    def test_us_freshness_and_signal_classification(self):
        raw_ix = "纳斯达克,25028.96,2.30,2026-12-24 08:15:00,562.0,24721.83,25039.29,24659.30,0,0,0,0,0,0,--,0,0,0,0,0,0,0,0,0,,Dec 23 05:15PM EST,24466.96,0,1,2026"
        raw_sox = "费交所半导体股指数,9831.26,1.75,2026-12-24 08:15:00,168.63,9559.72,9857.63,9499.32,0,0,0,0,0,0,--,0,0,0,0,0,0,0,0,0,,Dec 23 05:15PM EST,9662.64,0,1,2026"
        ix = mt._parse_sina_us_index(raw_ix, "^IXIC", datetime.date(2026, 12, 24))
        sox = mt._parse_sina_us_index(raw_sox, "^SOX", datetime.date(2026, 12, 24))
        self.assertTrue(ix["is_fresh_overnight"])
        self.assertTrue(sox["is_fresh_overnight"])
        # Stale US check (e.g., on Dec 26 expecting Dec 25)
        ix_stale = mt._parse_sina_us_index(raw_ix, "^IXIC", datetime.date(2026, 12, 26))
        self.assertFalse(ix_stale["is_fresh_overnight"])

        # Divergence + Nasdaq drain Muyuan + Strong down
        ks_down = {"is_today_session": True, "open_gap_pct": -1.80, "live_pct": -1.50}
        nk_down = {"is_today_session": True, "open_gap_pct": -1.60, "live_pct": -1.40}
        sig = mt._classify_overseas_signals({"ks11": ks_down, "n225": nk_down, "ixic": ix, "sox": sox})
        self.assertTrue(sig["flags"]["ks_strong_down"])
        self.assertTrue(sig["flags"]["ks_nk_dual_down_small_sample"])
        self.assertTrue(sig["flags"]["us_up_kr_down_divergence"])
        self.assertTrue(sig["flags"]["nasdaq_drain_muyuan"])
        self.assertTrue(sig["should_mention_in_brief"])

        # Korean holiday fallback to Nikkei
        ks_hol = {"is_today_session": False, "open_gap_pct": -2.50, "live_pct": -2.50}
        nk_ok = {"is_today_session": True, "open_gap_pct": 0.40, "live_pct": 0.50}
        sig_hol = mt._classify_overseas_signals({"ks11": ks_hol, "n225": nk_ok, "ixic": ix_stale, "sox": None})
        self.assertFalse(sig_hol["flags"]["ks_strong_down"])
        self.assertTrue(sig_hol["flags"]["kr_holiday_fallback_nk"])

        # Nikkei upside resonance (>= +1% both) vs unconfirmed KS-only upside vs Nikkei solo-down trap
        sig_both_up = mt._classify_overseas_signals({
            "ks11": {"is_today_session": True, "open_gap_pct": 1.20, "live_pct": 1.10},
            "n225": {"is_today_session": True, "open_gap_pct": 1.15, "live_pct": 1.05},
            "ixic": None, "sox": sox,
        })
        self.assertTrue(sig_both_up["flags"]["ks_nk_up_resonance"])
        self.assertFalse(sig_both_up["flags"]["ks_up_nk_unconfirmed"])

        sig_ks_only = mt._classify_overseas_signals({
            "ks11": {"is_today_session": True, "open_gap_pct": 1.34, "live_pct": 0.40},
            "n225": {"is_today_session": True, "open_gap_pct": 0.82, "live_pct": 0.47},
            "ixic": None, "sox": sox,
        })
        self.assertFalse(sig_ks_only["flags"]["ks_nk_up_resonance"])
        self.assertTrue(sig_ks_only["flags"]["ks_up_nk_unconfirmed"])

        sig_nk_trap = mt._classify_overseas_signals({
            "ks11": {"is_today_session": True, "open_gap_pct": -0.20, "live_pct": -0.10},
            "n225": {"is_today_session": True, "open_gap_pct": -1.40, "live_pct": -1.20},
            "ixic": None, "sox": None,
        })
        self.assertTrue(sig_nk_trap["flags"]["nk_solo_down_trap"])


class TestOpenSourceGeneralization(unittest.TestCase):
    def test_scan_budget_price_caps_default_and_custom(self):
        pb_3k, dip_3k = mt.calc_scan_price_caps(3000.0)
        self.assertEqual(pb_3k, 27.5)
        self.assertEqual(dip_3k, 29.0)

        pb_5k, dip_5k = mt.calc_scan_price_caps(5000.0)
        self.assertGreater(pb_5k, 40.0)
        self.assertLessEqual(pb_5k * 108.3 + 5.0, 5000.0)
        self.assertGreater(dip_5k, pb_5k)

        pb_10k, _ = mt.calc_scan_price_caps(10000.0)
        self.assertLessEqual(pb_10k * 108.3 + 5.0, 10000.0)

        # High-price stock (~40 RMB) rejected by default 3000 budget, accepted under 5000 budget
        rows = []
        base = datetime.date(2026, 8, 1)
        for i in range(25):
            day = (base + datetime.timedelta(days=i)).isoformat()
            c = 38.0 + i * 0.05
            rows.append({"day": day, "open": c, "close": c, "high": c * 1.01, "low": c * 0.99, "vol": 100000.0, "amt_wan": 50000.0})
        c0 = rows[-4]["close"]
        lu = round(c0 * 1.10, 2)
        rows[-3].update({"open": c0, "close": lu, "high": lu, "low": c0})
        rows[-2].update({"open": lu, "close": round(lu * 0.98, 2), "high": round(lu * 1.01, 2), "low": round(lu * 0.97, 2)})
        rows[-1].update({"open": round(lu * 0.98, 2), "close": round(lu * 0.95, 2), "high": round(lu * 0.99, 2), "low": round(lu * 0.94, 2)})
        item = {"code": "600000", "name": "高价测试股", "price": 41.0, "open": 40.0, "high": 41.5, "low": 39.5, "pct": 3.0, "amt_yi": 20.0, "turnover_rate": 10.0}
        with mock.patch.object(mt, "fetch_kline_qfq", return_value=rows):
            r_default = mt._scan_one_stock(item, need_pullback=True, need_dip=False, need_surge=False, need_noon=False)
            r_5k = mt._scan_one_stock(item, need_pullback=True, need_dip=False, need_surge=False, need_noon=False, pullback_max_price=pb_5k, dip_max_price=dip_5k)
        self.assertIsNone(r_default["pullback"])
        self.assertIsNotNone(r_5k["pullback"])

    def test_render_markdown_dynamic_benchmarks_and_generic_placeholder(self):
        custom_data = {
            "schema_version": 1,
            "started_from": "2026-06-01",
            "benchmarks": {
                "510500": {"name": "中证500ETF", "big_move_pct": 2.0},
                "600519": {"name": "贵州茅台", "big_move_pct": 2.5},
            },
            "records": [],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            md_path = os.path.join(tmpdir, "预测记录.md")
            with mock.patch.object(mt, "MD_PATH", md_path):
                mt.render_markdown(custom_data)
            with open(md_path, "r", encoding="utf-8") as f:
                md = f.read()
        self.assertIn("固定预测基准池（2 只", md)
        self.assertIn("`中证500ETF（510500）`", md)
        self.assertIn("`贵州茅台（600519）`", md)
        self.assertNotIn("002714", md)
        self.assertIn("待首个交易日 08:30 写入", md)
        self.assertNotIn("2026-12-14", md)

    def test_detect_recent_bench_date_picks_latest_heavy_bear_bar(self):
        rows = []
        base = datetime.date(2026, 10, 1)
        for i in range(25):
            day = (base + datetime.timedelta(days=i)).isoformat()
            rows.append({"day": day, "open": 3500.0, "close": 3510.0, "high": 3520.0, "low": 3490.0, "vol": 1000.0, "amt_wan": 1000.0})
        # Inject a high-volume bearish bar at index -5
        rows[-5].update({"open": 3510.0, "close": 3460.0, "high": 3512.0, "low": 3455.0, "vol": 1500.0})
        with mock.patch.object(mt, "fetch_kline_qfq", return_value=rows):
            picked = mt._detect_recent_bench_date(lookback=20)
        self.assertEqual(picked, rows[-5]["day"])


if __name__ == "__main__":
    unittest.main()
