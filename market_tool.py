#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A-Share Quant Agent 本地/云端行情校验、交易日历防呆、预测复盘计分与飞书推送工具
用法:
  python3 market_tool.py status
  python3 market_tool.py quotes 510300 159516 002714 512500 002371
  python3 market_tool.py regime [extra_codes...]
  python3 market_tool.py overseas
  python3 market_tool.py ipo [--days 3] [--markets sz00]
  python3 market_tool.py scan [--mode all|sectors|pullback|dip|noon|surge] [--pool 80] [--budget 3000] [--bench-date YYYY-MM-DD]
  python3 market_tool.py record --input latest_prediction_input.json
  python3 market_tool.py review --date YYYY-MM-DD [--counter 510300] [--gap-fade 159516] [--neither 002714] [--quotes-file verified_quotes.json]
  python3 market_tool.py notify --file latest_brief.md [--if-configured]
"""

import argparse
import base64
import concurrent.futures
import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import time
import urllib.request


def _round_half_up(value: float | Decimal, decimals: int = 2) -> float:
    """交易所标准四舍五入（规避 Python 默认银行家舍入在边界价差 1 分钱）。"""
    q = Decimal("10") ** (-decimals)
    return float(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))


def calc_limit_price(prev_close: float, limit_pct: float = 0.10, decimals: int = 2) -> float:
    """按交易所 ROUND_HALF_UP 精确计算涨跌停价（例：10.95 * 1.10 -> 12.05）。"""
    base = Decimal(str(prev_close))
    mult = Decimal("1") + Decimal(str(limit_pct))
    return _round_half_up(base * mult, decimals=decimals)

# 强制优先使用 IPv4，规避部分云端容器访问国内行情接口时 IPv6 不可达/超时
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    res = _orig_getaddrinfo(*args, **kwargs)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 or res


socket.getaddrinfo = _ipv4_getaddrinfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "predictions_data.json")
MD_PATH = os.path.join(BASE_DIR, "预测记录.md")

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 2026年12月—2027年全年 A股法定节假日（落在周一至周五的休市日）
# 注：2027 年休市日按历年节假日规律预填，待交易所发布年度正式休市安排公告后请按官方日历校对
CN_WEEKDAY_HOLIDAYS = {
    # 2027 元旦
    "2027-01-01": "元旦休市",
    # 2027 春节 (2/5 除夕周五 - 2/13 初八周六)
    "2027-02-05": "春节休市",
    "2027-02-08": "春节休市",
    "2027-02-09": "春节休市",
    "2027-02-10": "春节休市",
    "2027-02-11": "春节休市",
    "2027-02-12": "春节休市",
    # 2027 清明节 (4/3-4/5)
    "2027-04-05": "清明节休市",
    # 2027 劳动节 (5/1-5/5)
    "2027-05-03": "劳动节休市",
    "2027-05-04": "劳动节休市",
    "2027-05-05": "劳动节休市",
    # 2027 端午节 (6/9 周三)
    "2027-06-09": "端午节休市",
    # 2027 中秋节 (9/15 周三)
    "2027-09-15": "中秋节休市",
    # 2027 国庆节 (10/1-10/7)
    "2027-10-01": "国庆节休市",
    "2027-10-04": "国庆节休市",
    "2027-10-05": "国庆节休市",
    "2027-10-06": "国庆节休市",
    "2027-10-07": "国庆节休市",
}


def now_bj() -> datetime.datetime:
    return datetime.datetime.now(BJ_TZ)


def is_trading_day(d: datetime.date) -> tuple[bool, str]:
    ds = d.isoformat()
    if d.weekday() >= 5:
        return False, f"周末休市（{WEEKDAY_CN[d.weekday()]}）"
    if ds in CN_WEEKDAY_HOLIDAYS:
        return False, CN_WEEKDAY_HOLIDAYS[ds]
    return True, "交易日"


def prev_trading_day(d: datetime.date) -> datetime.date:
    cur = d - datetime.timedelta(days=1)
    while True:
        ok, _ = is_trading_day(cur)
        if ok:
            return cur
        cur -= datetime.timedelta(days=1)


def trading_days_between(start: datetime.date, target: datetime.date) -> int:
    """计算从 start 到 target 的交易日步数（同日为 0，未来为正，过去为负）。"""
    if target == start:
        return 0
    step = 1 if target > start else -1
    cur = start
    cnt = 0
    while cur != target:
        cur += datetime.timedelta(days=step)
        ok, _ = is_trading_day(cur)
        if ok:
            cnt += step
    return cnt


def market_prefix(code: str) -> tuple[str, str]:
    code = code.strip()
    if code.startswith(("51", "56", "58", "60", "68", "204")):
        return "sh", f"1.{code}"
    return "sz", f"0.{code}"


def is_main_board_tradable(code: str, name: str = "") -> tuple[bool, str]:
    code = code.strip()
    if not re.fullmatch(r"\d{6}", code):
        return False, "代码必须为6位数字"
    if not code.startswith(("60", "00")):
        return False, f"代码 {code} 非沪深主板（仅允许 60/00 开头）"
    if "ST" in name.upper():
        return False, f"标的 {name} 含 ST 风险警示"
    return True, "OK"


def _http_get(url: str, headers: dict | None = None, encoding: str = "utf-8", timeout: int = 8) -> str:
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode(encoding, errors="replace")


def fetch_tencent(codes: list[str]) -> dict[str, dict]:
    q_list = ",".join(f"{market_prefix(c)[0]}{c}" for c in codes)
    url = f"https://qt.gtimg.cn/q={q_list}"
    txt = _http_get(url, headers={"Referer": "https://gu.qq.com/"}, encoding="gbk")
    out = {}
    for line in txt.strip().splitlines():
        m = re.match(r'v_[a-z]{2}(\d{6})="(.*)";?', line.strip())
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        f = payload.split("~")
        if len(f) < 38 or not f[3] or float(f[3]) == 0:
            continue
        ts = f[30].strip()
        if len(ts) >= 14:
            q_date = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
            q_time = f"{ts[8:10]}:{ts[10:12]}:{ts[12:14]}"
        elif len(ts) == 8:
            q_date = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
            q_time = "15:00:00"
        else:
            continue
        price = float(f[3])
        prev_c = float(f[4])
        open_p = float(f[5]) if f[5] and float(f[5]) > 0 else prev_c
        high_p = float(f[33]) if f[33] else price
        low_p = float(f[34]) if f[34] else price
        c2c = round((price / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
        o2c = round((price / open_p - 1.0) * 100.0, 2) if open_p > 0 else 0.0
        out[code] = {
            "code": code,
            "name": f[1].strip(),
            "price": price,
            "prev_close": prev_c,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close_to_close_pct": c2c,
            "open_to_close_pct": o2c,
            "quote_date": q_date,
            "quote_time": q_time,
            "source": "tencent",
        }
    return out


def fetch_sina(codes: list[str]) -> dict[str, dict]:
    q_list = ",".join(f"{market_prefix(c)[0]}{c}" for c in codes)
    url = f"https://hq.sinajs.cn/list={q_list}"
    txt = _http_get(url, headers={"Referer": "https://finance.sina.com.cn/"}, encoding="gbk")
    out = {}
    for line in txt.strip().splitlines():
        m = re.match(r'var hq_str_[a-z]{2}(\d{6})="(.*)";?', line.strip())
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        f = payload.split(",")
        if len(f) < 32 or not f[3] or float(f[3]) == 0:
            continue
        price = float(f[3])
        prev_c = float(f[2])
        open_p = float(f[1]) if f[1] and float(f[1]) > 0 else prev_c
        high_p = float(f[4])
        low_p = float(f[5])
        q_date = f[30].strip()
        q_time = f[31].strip()
        c2c = round((price / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
        o2c = round((price / open_p - 1.0) * 100.0, 2) if open_p > 0 else 0.0
        out[code] = {
            "code": code,
            "name": f[0].strip(),
            "price": price,
            "prev_close": prev_c,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close_to_close_pct": c2c,
            "open_to_close_pct": o2c,
            "quote_date": q_date,
            "quote_time": q_time,
            "source": "sina",
        }
    return out


def fetch_eastmoney(codes: list[str]) -> dict[str, dict]:
    out = {}
    for c in codes:
        _, secid = market_prefix(c)
        url = (
            f"https://push2.eastmoney.com/api/qt/stock/get?"
            f"fltt=2&invt=2&secid={secid}&fields=f43,f44,f45,f46,f57,f58,f60,f86,f170"
        )
        txt = _http_get(url, headers={"Referer": "https://quote.eastmoney.com/"}, encoding="utf-8")
        obj = json.loads(txt)
        d = obj.get("data") or {}
        if not d or d.get("f43") in (None, "-", 0):
            continue
        price = float(d["f43"])
        prev_c = float(d["f60"])
        open_p = float(d["f46"]) if d.get("f46") not in (None, "-", 0) else prev_c
        high_p = float(d["f44"]) if d.get("f44") not in (None, "-") else price
        low_p = float(d["f45"]) if d.get("f45") not in (None, "-") else price
        ts_unix = int(d.get("f86") or 0)
        if ts_unix > 0:
            dt = datetime.datetime.fromtimestamp(ts_unix, BJ_TZ)
            q_date = dt.strftime("%Y-%m-%d")
            q_time = dt.strftime("%H:%M:%S")
        else:
            continue
        c2c = round((price / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
        o2c = round((price / open_p - 1.0) * 100.0, 2) if open_p > 0 else 0.0
        out[c] = {
            "code": c,
            "name": str(d.get("f58", "")).strip(),
            "price": price,
            "prev_close": prev_c,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close_to_close_pct": c2c,
            "open_to_close_pct": o2c,
            "quote_date": q_date,
            "quote_time": q_time,
            "source": "eastmoney",
        }
    return out


def fetch_yahoo(codes: list[str]) -> dict[str, dict]:
    """第4重兜底源：适用于 Google 海外云端机房在极少数情况下访问国内接口受阻时。"""
    out = {}
    for c in codes:
        pfx, _ = market_prefix(c)
        suffix = ".SS" if pfx == "sh" else ".SZ"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{c}{suffix}?interval=1d&range=5d"
        txt = _http_get(url, encoding="utf-8", timeout=8)
        obj = json.loads(txt)
        results = (obj.get("chart") or {}).get("result") or []
        if not results:
            continue
        res = results[0]
        meta = res.get("meta") or {}
        timestamps = res.get("timestamp") or []
        q_arr = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        opens = q_arr.get("open") or []
        closes = q_arr.get("close") or []
        highs = q_arr.get("high") or []
        lows = q_arr.get("low") or []
        reg_ts = meta.get("regularMarketTime")
        reg_price = meta.get("regularMarketPrice")
        if not reg_ts or reg_price is None:
            continue
        reg_dt = datetime.datetime.fromtimestamp(int(reg_ts), BJ_TZ)
        q_date = reg_dt.strftime("%Y-%m-%d")
        q_time = reg_dt.strftime("%H:%M:%S")
        bar_dates = [datetime.datetime.fromtimestamp(int(t), BJ_TZ).strftime("%Y-%m-%d") for t in timestamps]
        if q_date in bar_dates:
            idx = bar_dates.index(q_date)
        else:
            idx = len(bar_dates) - 1
        prev_c = None
        for j in range(idx - 1, -1, -1):
            if j < len(closes) and closes[j] is not None:
                prev_c = round(float(closes[j]), 3)
                break
        if not prev_c or prev_c <= 0:
            continue
        decimals = 3 if c.startswith(("51", "56", "58", "15")) else 2
        price = round(float(reg_price), decimals)
        prev_c = round(prev_c, decimals)
        raw_open = opens[idx] if (idx >= 0 and idx < len(opens) and opens[idx] is not None) else meta.get("regularMarketOpen")
        open_p = round(float(raw_open), decimals) if raw_open else prev_c
        raw_high = highs[idx] if (idx >= 0 and idx < len(highs) and highs[idx] is not None) else meta.get("regularMarketDayHigh")
        raw_low = lows[idx] if (idx >= 0 and idx < len(lows) and lows[idx] is not None) else meta.get("regularMarketDayLow")
        high_p = round(float(raw_high), decimals) if raw_high else price
        low_p = round(float(raw_low), decimals) if raw_low else price
        c2c = round((price / prev_c - 1.0) * 100.0, 2)
        o2c = round((price / open_p - 1.0) * 100.0, 2) if open_p > 0 else 0.0
        out[c] = {
            "code": c,
            "name": str(meta.get("shortName") or meta.get("longName") or c).strip(),
            "price": price,
            "prev_close": prev_c,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close_to_close_pct": c2c,
            "open_to_close_pct": o2c,
            "quote_date": q_date,
            "quote_time": q_time,
            "source": "yahoo",
        }
    return out


def fetch_quotes_multi(codes: list[str]) -> tuple[dict[str, dict], list[str]]:
    codes = [c.strip() for c in codes if c.strip()]
    results: dict[str, dict] = {}
    errors: list[str] = []
    sources = [
        ("tencent", fetch_tencent),
        ("sina", fetch_sina),
        ("eastmoney", fetch_eastmoney),
        ("yahoo", fetch_yahoo),
    ]
    for name, fn in sources:
        missing = [c for c in codes if c not in results]
        if not missing:
            break
        try:
            got = fn(missing)
            results.update(got)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    now_d = now_bj().date().isoformat()
    for q in results.values():
        qd = q["quote_date"]
        qt = q["quote_time"]
        q["is_final_close"] = (qd < now_d) or (qd == now_d and qt >= "14:59:50")
    return results, errors


def load_data() -> dict:
    if not os.path.exists(DATA_PATH):
        return {
            "schema_version": 1,
            "started_from": now_bj().date().isoformat(),
            "benchmarks": {
                "510300": {"name": "沪深300ETF", "big_move_pct": 1.5},
                "159516": {"name": "半导体设备ETF", "big_move_pct": 3.5},
                "002714": {"name": "牧原股份", "big_move_pct": 3.0},
            },
            "records": [],
        }
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_data(data: dict) -> None:
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def compute_stats(data: dict) -> dict:
    benchmarks = data["benchmarks"]
    scored_days = 0
    total_preds = 0
    uncertain_cnt = 0
    flat_zero_cnt = 0
    dir_total = 0
    dir_correct = 0
    naive_bull_correct = 0
    high_total = 0
    high_correct = 0
    driver_main = 0
    driver_counter = 0
    driver_gap_fade = 0
    driver_neither = 0
    driver_unattributed = 0
    eff_dir_total = 0
    eff_dir_correct = 0

    per_code = {
        c: {"name": info["name"], "dir_total": 0, "dir_correct": 0, "uncertain": 0, "total": 0}
        for c, info in benchmarks.items()
    }

    big_drop_alerts = 0
    big_drop_hits = 0
    actual_big_drops = 0
    big_drop_missed = 0
    big_drop_o2c_list = []

    ev_traded_days = 0
    ev_found = 0
    ev_c2c_correct = 0
    ev_o2c_positive = 0
    ev_not_found_reasons: dict[str, int] = {}

    for rec in data.get("records", []):
        if rec.get("late_unscored"):
            continue
        if not rec.get("reviewed"):
            continue
        scored_days += 1
        ev_traded_days += 1

        for code, binfo in benchmarks.items():
            p = (rec.get("predictions") or {}).get(code)
            r = (rec.get("review") or {}).get(code)
            if not p or not r:
                continue
            total_preds += 1
            per_code[code]["total"] += 1
            direction = p["direction"]
            conf = p["confidence"]
            mag = p.get("magnitude", "")
            c2c = float(r["close_to_close_pct"])
            o2c = float(r["open_to_close_pct"])
            big_th = float(binfo["big_move_pct"])

            is_actual_big_drop = c2c <= -big_th
            is_pred_big_drop = (direction == "跌" and mag == "大跌")
            if is_actual_big_drop:
                actual_big_drops += 1
                if not is_pred_big_drop:
                    big_drop_missed += 1
            if is_pred_big_drop:
                big_drop_alerts += 1
                if is_actual_big_drop:
                    big_drop_hits += 1
                big_drop_o2c_list.append(o2c)

            if direction == "不确定":
                uncertain_cnt += 1
                per_code[code]["uncertain"] += 1
                continue

            if c2c == 0.0:
                flat_zero_cnt += 1
                continue

            dir_total += 1
            per_code[code]["dir_total"] += 1
            if c2c > 0:
                naive_bull_correct += 1

            ok = (direction == "涨" and c2c > 0) or (direction == "跌" and c2c < 0)
            if abs(c2c) >= 0.3:
                eff_dir_total += 1
                if ok:
                    eff_dir_correct += 1
            if ok:
                dir_correct += 1
                per_code[code]["dir_correct"] += 1
                driver_main += 1
            else:
                drv = r.get("driver_verdict", "未归因")
                if drv == "反向对":
                    driver_counter += 1
                elif drv == "跳空反杀":
                    driver_gap_fade += 1
                elif drv == "均错":
                    driver_neither += 1
                else:
                    driver_unattributed += 1

            if conf == "高":
                high_total += 1
                if ok:
                    high_correct += 1

        ev = rec.get("event_stock") or {}
        if ev.get("found"):
            ev_r = (rec.get("review") or {}).get("event_stock")
            if ev_r:
                ev_found += 1
                ev_dir = ev.get("direction")
                ec2c = float(ev_r["close_to_close_pct"])
                eo2c = float(ev_r["open_to_close_pct"])
                if (ev_dir == "涨" and ec2c > 0) or (ev_dir == "跌" and ec2c < 0):
                    ev_c2c_correct += 1
                if (ev_dir == "涨" and eo2c > 0) or (ev_dir == "跌" and eo2c < 0):
                    ev_o2c_positive += 1
        else:
            reason = ev.get("not_found_reason", "未注明")
            ev_not_found_reasons[reason] = ev_not_found_reasons.get(reason, 0) + 1

    return {
        "scored_days": scored_days,
        "total_preds": total_preds,
        "uncertain_cnt": uncertain_cnt,
        "flat_zero_cnt": flat_zero_cnt,
        "dir_total": dir_total,
        "dir_correct": dir_correct,
        "eff_dir_total": eff_dir_total,
        "eff_dir_correct": eff_dir_correct,
        "naive_bull_correct": naive_bull_correct,
        "high_total": high_total,
        "high_correct": high_correct,
        "driver_main": driver_main,
        "driver_counter": driver_counter,
        "driver_gap_fade": driver_gap_fade,
        "driver_neither": driver_neither,
        "driver_unattributed": driver_unattributed,
        "per_code": per_code,
        "big_drop_alerts": big_drop_alerts,
        "big_drop_hits": big_drop_hits,
        "actual_big_drops": actual_big_drops,
        "big_drop_missed": big_drop_missed,
        "big_drop_avg_o2c": round(sum(big_drop_o2c_list) / len(big_drop_o2c_list), 2) if big_drop_o2c_list else None,
        "ev_traded_days": ev_traded_days,
        "ev_found": ev_found,
        "ev_c2c_correct": ev_c2c_correct,
        "ev_o2c_positive": ev_o2c_positive,
        "ev_not_found_reasons": ev_not_found_reasons,
    }


def _fmt_rate(num: int, den: int, min_sample: int = 0) -> str:
    if den == 0:
        return "暂无样本（0/0）"
    pct = round(num / den * 100.0, 1)
    suffix = f"（样本不足{min_sample}次，仅供参考）" if (min_sample and den < min_sample) else ""
    return f"{pct}%（{num}/{den}）{suffix}"


def render_markdown(data: dict) -> None:
    st = compute_stats(data)
    benchmarks_cfg = data.get("benchmarks") or {}
    bench_rule_lines = [
        f"   - `{binfo['name']}（{code}）`｜**大涨/大跌阈值：单日涨跌幅 ≥ ±{binfo.get('big_move_pct', 3.0)}%**"
        for code, binfo in benchmarks_cfg.items()
    ]
    lines = [
        "# 预测记录（自动计分与收盘复盘日志）",
        "",
        "> 本文件由 `market_tool.py` 自动维护，采用固定基准池 + 事件个股独立计分，避免“判平免罚”与临时换标的造成的胜率失真。",
        "",
        "---",
        "",
        "## 一、计分与考核规则（固定不变）",
        "",
        f"1. **固定预测基准池（{len(benchmarks_cfg)} 只，不随短线换票变动）**：",
        *bench_rule_lines,
        "2. **预测字段**：方向（`涨 / 跌 / 不确定`）+ 置信度（`高 / 中 / 低`）+ 幅度（`大涨 / 小涨 / 小跌 / 大跌`）+ 单一主因 + 反向证据。",
        "3. **事件个股（每日最多 1 只，独立统计）**：仅限可买的 **沪深主板（`60`/`00` 开头，非 ST）**，只给 **高置信度 + 大涨/大跌**（看涨必附 9:25 高开放弃线），同时复盘 `昨收→今收` 与 `今开→今收`。",
        "4. **防污染硬锁**：法定节假日休市自动跳过；实际生成时间晚于当日 `09:15` 自动标记 `【超时补发·不计入统计】`。",
        "",
        "---",
        "",
        "## 二、累计成绩单（由 `market_tool.py` 自动核算）",
        "",
    ]

    if st["scored_days"] == 0:
        lines.append("- 已完成复盘交易日数：**0 天**（待首期预测完成次日收盘复盘后自动生成统计）")
    else:
        escape_warn = " ⚠️ 超 1/3 警戒线！" if (st["total_preds"] > 0 and st["uncertain_cnt"] / st["total_preds"] > 1 / 3) else ""
        unattr_part = f" / 未归因 **{st['driver_unattributed']}**" if st["driver_unattributed"] > 0 else ""
        lines.extend([
            f"- **已复盘计分交易日**：**{st['scored_days']} 天**（总计分样本 {st['total_preds']} 次）",
            f"- **总方向胜率**：**{_fmt_rate(st['dir_correct'], st['dir_total'], 10)}** ｜ 同期“无脑看多”胜率：**{_fmt_rate(st['naive_bull_correct'], st['dir_total'])}**",
            f"- **有效波动参考（只读，剔除 `|涨跌幅| < 0.30%` 微幅噪音日）**：**{_fmt_rate(st['eff_dir_correct'], st['eff_dir_total'])}**",
            f"- **高置信度单独胜率**：**{_fmt_rate(st['high_correct'], st['high_total'], 5)}**",
            f"- **不确定率（防逃避）**：**{_fmt_rate(st['uncertain_cnt'], st['total_preds'])}**{escape_warn}",
            f"- **逻辑链验证**：主因对 **{st['driver_main']}** / 反向对 **{st['driver_counter']}** / 跳空反杀 **{st['driver_gap_fade']}** / 均错 **{st['driver_neither']}**{unattr_part}",
            f"- **大跌预警专项**：预警 **{st['big_drop_alerts']}** 次（命中实际大跌 **{st['big_drop_hits']}** 次）；实际发生大跌 **{st['actual_big_drops']}** 次（漏报 **{st['big_drop_missed']}** 次）；预警日平均 `今开→今收`：**{st['big_drop_avg_o2c'] if st['big_drop_avg_o2c'] is not None else '—'}%**",
            "- **分标的胜率**：",
        ])
        for code, pc in st["per_code"].items():
            lines.append(
                f"  - `{pc['name']}（{code}）`：方向 **{_fmt_rate(pc['dir_correct'], pc['dir_total'], 10)}**｜不确定率 {_fmt_rate(pc['uncertain'], pc['total'])}"
            )
        lines.append(
            f"- **事件个股（主板高把握）**：出手率 **{_fmt_rate(st['ev_found'], st['ev_traded_days'])}**｜`昨收→今收` 胜率 **{_fmt_rate(st['ev_c2c_correct'], st['ev_found'])}**｜`今开→今收` 顺向有效率 **{_fmt_rate(st['ev_o2c_positive'], st['ev_found'])}**"
        )

    lines.extend(["", "---", "", "## 三、每日记录流水", ""])

    records = data.get("records", [])
    if not records:
        lines.append("*(待首个交易日 08:30 写入)*")
    else:
        benchmarks = data["benchmarks"]
        for rec in records:
            tag = "【超时补发·不计入统计】" if rec.get("late_unscored") else "【正式计分】"
            rev_tag = "（已复盘）" if rec.get("reviewed") else "（待复盘）"
            lines.append(f"### {rec['date']}（{rec['weekday']}）· {tag}{rev_tag}")
            lines.append(f"- 记录生成时间：`{rec.get('created_at', '')}`")
            for code, binfo in benchmarks.items():
                p = (rec.get("predictions") or {}).get(code)
                if not p:
                    continue
                r = (rec.get("review") or {}).get(code)
                base_str = (
                    f"- **{binfo['name']}（{code}）**：`{p['direction']} / {p['confidence']} / {p.get('magnitude', '—')}`"
                    f"｜主因：{p['main_reason']}｜反向：{p['counter_evidence']}"
                )
                if r:
                    c2c = r["close_to_close_pct"]
                    o2c = r["open_to_close_pct"]
                    verdict = r["verdict"]
                    base_str += f"  \n  → **复盘**：收盘 `{r['close']}`（昨收→今收 `{c2c:+.2f}%`，今开→今收 `{o2c:+.2f}%`）→ **{verdict}**"
                lines.append(base_str)

            ev = rec.get("event_stock") or {}
            if ev.get("found"):
                ev_line = (
                    f"- **事件个股**：`{ev['name']}（{ev['code']}）` `{ev['direction']} / 高 / {ev.get('magnitude', '')}`"
                    f"｜映射：{ev.get('chain', '')}｜9:25 放弃线：{ev.get('open_abort_rule', '—')}"
                )
                ev_r = (rec.get("review") or {}).get("event_stock")
                if ev_r:
                    ev_line += (
                        f"  \n  → **复盘**：开盘 `{ev_r['open']}` → 收盘 `{ev_r['close']}`"
                        f"（昨收→今收 `{ev_r['close_to_close_pct']:+.2f}%`，今开→今收 `{ev_r['open_to_close_pct']:+.2f}%`）"
                    )
                lines.append(ev_line)
            else:
                lines.append(f"- **事件个股**：没找到（{ev.get('not_found_reason', '未注明')}）")
            lines.append("")

    with open(MD_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")


def cmd_status(_args: argparse.Namespace) -> None:
    now = now_bj()
    today = now.date()
    ok, reason = is_trading_day(today)
    prev_td = prev_trading_day(today)
    is_late = (now.hour, now.minute) >= (9, 15)
    data = load_data()
    unreviewed = [
        r["date"] for r in data.get("records", [])
        if not r.get("reviewed") and r["date"] < today.isoformat()
    ]
    today_recorded = any(r["date"] == today.isoformat() for r in data.get("records", []))
    out = {
        "now_beijing": now.strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today.isoformat(),
        "today_weekday": WEEKDAY_CN[today.weekday()],
        "is_trading_day": ok,
        "calendar_note": reason,
        "is_late_after_0915": is_late,
        "prev_trading_day": prev_td.isoformat(),
        "prev_trading_weekday": WEEKDAY_CN[prev_td.weekday()],
        "unreviewed_dates": unreviewed,
        "today_already_recorded": today_recorded,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_quotes(args: argparse.Namespace) -> None:
    quotes, errors = fetch_quotes_multi(args.codes)
    out = {
        "fetched_at_beijing": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "quotes": quotes,
        "missing": [c for c in args.codes if c not in quotes],
        "errors": errors,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if out["missing"] and not quotes:
        sys.exit(2)


def cmd_record(args: argparse.Namespace) -> None:
    with open(args.input, "r", encoding="utf-8") as f:
        payload = json.load(f)

    now = now_bj()
    target_date_str = payload.get("date") or now.date().isoformat()
    target_d = datetime.date.fromisoformat(target_date_str)
    ok, reason = is_trading_day(target_d)
    if not ok and not args.allow_non_trading:
        print(f"ERROR: {target_date_str} 不是 A 股交易日（{reason}），拒绝写入预测记录。", file=sys.stderr)
        sys.exit(1)

    data = load_data()
    benchmarks = data["benchmarks"]
    preds = payload.get("predictions") or {}
    for code in benchmarks:
        if code not in preds:
            print(f"ERROR: 缺少基准池标的 {code} 的预测。", file=sys.stderr)
            sys.exit(1)
        p = preds[code]
        if p.get("direction") not in ("涨", "跌", "不确定"):
            print(f"ERROR: {code} direction 只能为 涨/跌/不确定（已取消‘平’）。", file=sys.stderr)
            sys.exit(1)
        if p.get("confidence") not in ("高", "中", "低"):
            print(f"ERROR: {code} confidence 只能为 高/中/低。", file=sys.stderr)
            sys.exit(1)

    ev = payload.get("event_stock") or {"found": False, "not_found_reason": "未提供"}
    if ev.get("found"):
        valid, msg = is_main_board_tradable(str(ev.get("code", "")), str(ev.get("name", "")))
        if not valid:
            print(f"ERROR: 事件个股校验未通过 — {msg}", file=sys.stderr)
            sys.exit(1)
        if ev.get("direction") not in ("涨", "跌"):
            print("ERROR: 事件个股方向只能为 涨 或 跌。", file=sys.stderr)
            sys.exit(1)

    is_late = bool(payload.get("force_late")) or (
        target_d == now.date() and (now.hour, now.minute) >= (9, 15)
    ) or (now.date() > target_d)

    new_rec = {
        "date": target_date_str,
        "weekday": WEEKDAY_CN[target_d.weekday()],
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "late_unscored": is_late,
        "reviewed": False,
        "predictions": preds,
        "event_stock": ev,
        "review": {},
    }

    records = [r for r in data.get("records", []) if r["date"] != target_date_str]
    records.append(new_rec)
    records.sort(key=lambda x: x["date"])
    data["records"] = records
    save_data(data)
    render_markdown(data)
    print(json.dumps({"status": "recorded", "date": target_date_str, "late_unscored": is_late}, ensure_ascii=False))


def cmd_review(args: argparse.Namespace) -> None:
    data = load_data()
    target_date = args.date
    rec = next((r for r in data.get("records", []) if r["date"] == target_date), None)
    if not rec:
        print(f"ERROR: 未找到 {target_date} 的预测记录，无法复盘。", file=sys.stderr)
        sys.exit(1)

    needed_codes = list(data["benchmarks"].keys())
    ev = rec.get("event_stock") or {}
    if ev.get("found") and ev.get("code"):
        needed_codes.append(ev["code"])

    if args.quotes_file:
        with open(args.quotes_file, "r", encoding="utf-8") as f:
            q_raw = json.load(f)
        quotes = q_raw.get("quotes", q_raw)
    else:
        quotes, errors = fetch_quotes_multi(needed_codes)
        if len(quotes) < len(needed_codes):
            print(
                json.dumps({"error": "部分标的行情拉取失败", "missing": [c for c in needed_codes if c not in quotes], "details": errors}, ensure_ascii=False),
                file=sys.stderr,
            )
            sys.exit(2)

    def _parse_code_set(raw_list) -> set[str]:
        return {
            c.strip()
            for item in (raw_list or [])
            for c in item.split(",")
            if c.strip()
        }

    counter_codes = _parse_code_set(getattr(args, "counter", None))
    gap_fade_codes = _parse_code_set(getattr(args, "gap_fade", None))
    neither_codes = _parse_code_set(getattr(args, "neither", None))
    overlap = (counter_codes & gap_fade_codes) | (counter_codes & neither_codes) | (gap_fade_codes & neither_codes)
    if overlap:
        print(f"ERROR: 标的 {sorted(overlap)} 同时出现在多个错判归因参数中，请只选一项！", file=sys.stderr)
        sys.exit(1)

    review_block = {}
    for code in data["benchmarks"]:
        q = quotes.get(code)
        if not q:
            print(f"ERROR: 缺少 {code} 的收盘数据。", file=sys.stderr)
            sys.exit(1)
        if q.get("quote_date") != target_date:
            print(
                f"ERROR: {code} 行情日期为 {q.get('quote_date')}，与待复盘日期 {target_date} 不一致，拒绝写入防错配！",
                file=sys.stderr,
            )
            sys.exit(1)
        if not q.get("is_final_close", True):
            print(f"ERROR: {code} 当前为盘中数据（{q.get('quote_time')}），非最终收盘价，拒绝复盘！", file=sys.stderr)
            sys.exit(1)

        p = rec["predictions"][code]
        c2c = float(q["close_to_close_pct"])
        o2c = float(q["open_to_close_pct"])
        d = p["direction"]
        if d == "不确定":
            verdict = "不确定（不计胜负）"
            drv = "不确定"
        elif c2c == 0.0:
            verdict = "平盘（0.00%，不计胜负）"
            drv = "平盘"
        elif (d == "涨" and c2c > 0) or (d == "跌" and c2c < 0):
            verdict = "对（主因对）"
            drv = "主因对"
        elif code in counter_codes:
            verdict = "错（反向对）"
            drv = "反向对"
        elif code in gap_fade_codes:
            verdict = "错（跳空反杀）"
            drv = "跳空反杀"
        elif code in neither_codes:
            verdict = "错（均错）"
            drv = "均错"
        else:
            verdict = "错（未归因）"
            drv = "未归因"

        review_block[code] = {
            "open": q["open"],
            "close": q["price"],
            "prev_close": q["prev_close"],
            "close_to_close_pct": c2c,
            "open_to_close_pct": o2c,
            "verdict": verdict,
            "driver_verdict": drv,
            "source": q.get("source", "manual"),
        }

    if ev.get("found") and ev.get("code"):
        ec = ev["code"]
        eq = quotes.get(ec)
        if not eq or eq.get("quote_date") != target_date:
            print(f"ERROR: 事件个股 {ec} 缺少 {target_date} 精确收盘数据。", file=sys.stderr)
            sys.exit(1)
        review_block["event_stock"] = {
            "code": ec,
            "name": ev.get("name", eq.get("name", "")),
            "open": eq["open"],
            "close": eq["price"],
            "prev_close": eq["prev_close"],
            "close_to_close_pct": float(eq["close_to_close_pct"]),
            "open_to_close_pct": float(eq["open_to_close_pct"]),
            "source": eq.get("source", "manual"),
        }

    rec["review"] = review_block
    rec["reviewed"] = True
    rec["reviewed_at"] = now_bj().strftime("%Y-%m-%d %H:%M:%S")
    save_data(data)
    render_markdown(data)
    print(json.dumps({"status": "reviewed", "date": target_date, "review": review_block}, ensure_ascii=False, indent=2))


def _ema_last(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1.0 - k)
    return e


def fetch_kline(sym: str, count: int = 200, adj: str = "qfq") -> list[dict]:
    """拉取腾讯日K线（含精确成交额，单位万元）。adj 支持 'qfq'（前复权）、'hfq'（后复权）、''/'bfq'（不复权）。"""
    adj_norm = (adj or "").strip().lower()
    if adj_norm in ("", "bfq", "none"):
        adj_param = ""
        key_order = ("day",)
        label = "不复权"
    elif adj_norm == "hfq":
        adj_param = "hfq"
        key_order = ("hfqday", "day")
        label = "后复权"
    elif adj_norm == "qfq":
        adj_param = "qfq"
        key_order = ("qfqday", "day")
        label = "前复权"
    else:
        raise ValueError(f"不支持的复权参数 adj={adj!r}，仅支持 'qfq' / 'hfq' / '' / 'bfq'")

    urls = [
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={sym},day,,,{count},{adj_param}",
        f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{count},{adj_param}",
    ]
    last_err = None
    for url in urls:
        try:
            txt = _http_get(url, headers={"Referer": "https://gu.qq.com/"}, encoding="utf-8", timeout=10)
            obj = json.loads(txt)
            node = (obj.get("data") or {}).get(sym) or {}
            kl = []
            for k in key_order:
                if node.get(k):
                    kl = node[k]
                    break
            if not kl:
                continue
            rows = []
            for item in kl:
                amt_wan = 0.0
                if len(item) >= 9 and isinstance(item[8], str) and item[8]:
                    try:
                        amt_wan = float(item[8])
                    except ValueError:
                        amt_wan = 0.0
                rows.append({
                    "day": item[0],
                    "open": float(item[1]),
                    "close": float(item[2]),
                    "high": float(item[3]),
                    "low": float(item[4]),
                    "vol": float(item[5]),
                    "amt_wan": amt_wan,
                })
            return rows
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"拉取 {sym} {label}K线失败: {last_err}")


def fetch_kline_qfq(sym: str, count: int = 200) -> list[dict]:
    """兼容旧接口：拉取腾讯前复权日K线（含精确成交额，单位万元）。"""
    return fetch_kline(sym, count=count, adj="qfq")


def _symbol_to_qq(raw_code: str) -> tuple[str, str]:
    s = raw_code.strip().lower()
    if s.startswith(("sh", "sz")) and len(s) == 8:
        return s, s[2:]
    pfx, _ = market_prefix(s)
    return f"{pfx}{s}", s


def cmd_regime(args: argparse.Namespace) -> None:
    """精确拉取三大指数、沪深两市统一口径成交额、核心ETF/中军/持仓股前复权均线及14:45尾盘定量预警开关。"""
    default_targets = [
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("sh510300", "沪深300ETF"),
        ("sz159516", "半导体设备ETF"),
        ("sh512500", "中证500ETF华夏"),
        ("sz002371", "北方华创"),
    ]
    seen = {s for s, _ in default_targets}
    for extra in (args.codes or []):
        sym, pure = _symbol_to_qq(extra)
        if sym not in seen:
            default_targets.append((sym, pure))
            seen.add(sym)

    series_map: dict[str, list[dict]] = {}
    metrics: dict[str, dict] = {}
    errors: list[str] = []

    for sym, label in default_targets:
        try:
            rows = fetch_kline_qfq(sym, count=200)
            series_map[sym] = rows
            closes = [r["close"] for r in rows]
            last = rows[-1]
            prev = rows[-2] if len(rows) >= 2 else last
            ma20 = sum(closes[-20:]) / min(20, len(closes))
            ma60 = sum(closes[-60:]) / min(60, len(closes))
            e17 = _ema_last(closes, 17)
            e55 = _ema_last(closes, 55)
            code6 = sym[2:]
            is_etf = code6.startswith(("51", "56", "58", "15"))
            is_index = sym in ("sh000001", "sz399001", "sz399006")
            decimals = 3 if is_etf else 2
            pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
            ret_5d = round((closes[-1] / closes[-6] - 1.0) * 100.0, 2) if len(closes) >= 6 and closes[-6] > 0 else None
            ret_20d = round((closes[-1] / closes[-21] - 1.0) * 100.0, 2) if len(closes) >= 21 and closes[-21] > 0 else None

            # 昨日复盘口径（针对 rows[-1] 当日）
            max_vol_prev15 = max((r["vol"] for r in rows[-16:-1]), default=0.0)
            max_vol_prev10 = max((r["vol"] for r in rows[-11:-1]), default=0.0)
            win5_prev = rows[-6:-1]
            avg_vol_prev5 = (sum(r["vol"] for r in win5_prev) / len(win5_prev)) if win5_prev else 0.0
            # 今日 14:45 盘前/尾盘盯盘口径（窗口含昨日 rows[-1]）
            max_vol_today15 = max((r["vol"] for r in rows[-15:]), default=0.0)
            max_amt_today15_wan = max((r["amt_wan"] for r in rows[-15:]), default=0.0)
            max_vol_today10 = max((r["vol"] for r in rows[-10:]), default=0.0)
            max_amt_today10_wan = max((r["amt_wan"] for r in rows[-10:]), default=0.0)
            win5_today = rows[-5:]
            avg_vol_today5 = (sum(r["vol"] for r in win5_today) / len(win5_today)) if win5_today else 0.0
            avg_amt_today5_wan = (sum(r["amt_wan"] for r in win5_today) / len(win5_today)) if win5_today else 0.0
            win20 = rows[-20:]
            avg_vol_today20 = (sum(r["vol"] for r in win20) / len(win20)) if win20 else 0.0
            avg_amt_today20_wan = (sum(r["amt_wan"] for r in win20) / len(win20)) if win20 else 0.0

            high_15d = max((r["high"] for r in rows[-15:]), default=last["high"])
            dd_from_15d_high = round((1.0 - last["close"] / high_15d) * 100.0, 2) if high_15d > 0 else 0.0
            box_10d_low = min((r["low"] for r in rows[-10:]), default=last["low"])
            had_lu_15d = any(
                rows[j - 1]["close"] > 0 and (rows[j]["close"] / rows[j - 1]["close"] - 1.0) >= 0.095
                for j in range(max(1, len(rows) - 15), len(rows))
            )

            dev17 = round((last["close"] / e17 - 1.0) * 100.0, 2) if e17 > 0 else 0.0
            dev55 = round((last["close"] / e55 - 1.0) * 100.0, 2) if e55 > 0 else 0.0

            prev_was_shrink_green = (
                last["close"] > last["open"]
                and max_vol_prev10 > 0
                and last["vol"] < 0.55 * max_vol_prev10
            )
            # 排除首刀放量破位大阴线（防 10 日窗口内单日极端巨量拉高阈值导致第一刀急杀误亮灯）
            is_day1_knife = bool(
                last["close"] < last["open"]
                and pct <= -2.5
                and (
                    (avg_vol_prev5 > 0 and last["vol"] > avg_vol_prev5)
                    or (prev["vol"] > 0 and last["vol"] > prev["vol"] * 1.15)
                )
            )
            is_broad_etf = sym in ("sh512500", "sh510300")
            dip_lo, dip_hi = (5.0, 18.0) if sym == "sh512500" else (7.0, 22.0)
            top_watch_dev55 = 10.0 if is_broad_etf else 18.0
            top_exit_dev55 = 12.0 if is_broad_etf else 20.0
            below_platform = (last["close"] < ma20) or (last["close"] < e55)
            etf_dip_watch = bool(
                is_etf
                and below_platform
                and dip_lo <= dd_from_15d_high <= dip_hi
                and max_vol_prev10 > 0
                and last["vol"] < 0.75 * max_vol_prev10
                and not prev_was_shrink_green
                and not is_day1_knife
            )
            etf_top_watch = bool(is_etf and dev55 >= top_watch_dev55)
            stock_top_watch = bool((not is_etf) and (not is_index) and dev17 >= 6.0)
            dip_7d_prequalified = bool(
                (not is_etf)
                and (not is_index)
                and code6.startswith(("60", "00"))
                and ma20 > ma60
                and had_lu_15d
                and 10.0 <= dd_from_15d_high <= 23.0
                and last["close"] <= 29.0
                and not (last["close"] > last["open"] and pct > 4.0)
            )
            dip_vol_robust = min(max_vol_today10 * 0.55, avg_vol_today5 * 0.85) if avg_vol_today5 > 0 else max_vol_today10 * 0.55
            dip_amt_robust_wan = min(max_amt_today10_wan * 0.55, avg_amt_today5_wan * 0.85) if avg_amt_today5_wan > 0 else max_amt_today10_wan * 0.55

            metrics[sym] = {
                "name": label,
                "date": last["day"],
                "open": round(last["open"], decimals),
                "close": round(last["close"], decimals),
                "pct": pct,
                "turnover_yi": round(last["amt_wan"] / 10000.0, 2),
                "ma20": round(ma20, decimals),
                "ma60": round(ma60, decimals),
                "ma20_gt_ma60": ma20 > ma60,
                "expma17": round(e17, decimals),
                "expma55": round(e55, decimals),
                "above_ma20": last["close"] >= ma20,
                "above_expma55": last["close"] >= e55,
                "expma17_gt_55": e17 > e55,
                "dev_from_expma17_pct": dev17,
                "dev_from_expma55_pct": dev55,
                "ret_5d_pct": ret_5d,
                "ret_20d_pct": ret_20d,
                "high_15d": round(high_15d, decimals),
                "dd_from_15d_high_pct": dd_from_15d_high,
                "box_10d_low": round(box_10d_low, decimals),
                "had_limit_up_15d": had_lu_15d,
                "is_bearish_candle": last["close"] < last["open"],
                "is_day1_knife_drop": is_day1_knife,
                "vol_gt_15d_max": (last["vol"] > max_vol_prev15) if max_vol_prev15 > 0 else False,
                "tail_thresholds": {
                    "expma17_plus_8pct_price": round(e17 * 1.08, decimals),
                    "expma55_plus_20pct_price": round(e55 * 1.20, decimals),
                    "etf_top_exit_dev55_pct": top_exit_dev55,
                    "etf_top_exit_price": round(e55 * (1.0 + top_exit_dev55 / 100.0), decimals),
                    "today_top_vol_15d_max_wanshou": round(max_vol_today15 / 10000.0, 2),
                    "today_top_amt_15d_max_yi": round(max_amt_today15_wan / 10000.0, 2),
                    "today_top_vol_20d_18x_wanshou": round(avg_vol_today20 * 1.8 / 10000.0, 2),
                    "today_top_amt_20d_18x_yi": round(avg_amt_today20_wan * 1.8 / 10000.0, 2),
                    "today_dip_vol_10d_55pct_wanshou": round(max_vol_today10 * 0.55 / 10000.0, 2),
                    "today_dip_amt_10d_55pct_yi": round(max_amt_today10_wan * 0.55 / 10000.0, 2),
                    "today_dip_vol_robust_wanshou": round(dip_vol_robust / 10000.0, 2),
                    "today_dip_amt_robust_yi": round(dip_amt_robust_wan / 10000.0, 2),
                },
                "tail_watch_flags": {
                    "etf_top_watch": etf_top_watch,
                    "stock_top_watch": stock_top_watch,
                    "etf_dip_watch": etf_dip_watch,
                    "dip_7d_prequalified": dip_7d_prequalified,
                },
            }
        except Exception as exc:
            errors.append(f"{sym}: {exc}")

    # 统一口径：沪深两市合计成交额（上证 + 深证，不含北交所）及近 5 日均量
    hs_turnover_yi = None
    hs_turnover_ma5_yi = None
    turnover_ratio = None
    as_of_date = None
    if "sh000001" in series_map and "sz399001" in series_map:
        sz_by_day = {r["day"]: r["amt_wan"] for r in series_map["sz399001"]}
        daily_hs = [
            (r["day"], (r["amt_wan"] + sz_by_day[r["day"]]) / 10000.0)
            for r in series_map["sh000001"]
            if r["day"] in sz_by_day
        ]
        if daily_hs:
            as_of_date = daily_hs[-1][0]
            hs_turnover_yi = round(daily_hs[-1][1], 2)
            recent5 = [v for _, v in daily_hs[-5:]]
            hs_turnover_ma5_yi = round(sum(recent5) / len(recent5), 2)
            if hs_turnover_ma5_yi > 0:
                turnover_ratio = round(hs_turnover_yi / hs_turnover_ma5_yi, 3)

    rs_500_vs_159 = None
    if "sh512500" in metrics and "sz159516" in metrics:
        r500 = metrics["sh512500"].get("ret_5d_pct")
        r159 = metrics["sz159516"].get("ret_5d_pct")
        if r500 is not None and r159 is not None:
            rs_500_vs_159 = round(r500 - r159, 2)

    sh_m = metrics.get("sh000001") or {}
    m159 = metrics.get("sz159516") or {}
    etf_right_side_near = bool(
        sh_m.get("above_ma20")
        and m159.get("dev_from_expma55_pct", -99.0) >= -1.5
        and (
            (hs_turnover_yi is not None and hs_turnover_yi >= 14500.0)
            or (turnover_ratio is not None and turnover_ratio >= 1.05)
        )
    )

    out = {
        "fetched_at_beijing": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of_date": as_of_date,
        "turnover_scope": "沪深两市（上证+深证，不含北交所）",
        "hs_turnover_yi": hs_turnover_yi,
        "hs_turnover_ma5_yi": hs_turnover_ma5_yi,
        "turnover_vs_ma5_ratio": turnover_ratio,
        "sh_expma_bull": sh_m.get("expma17_gt_55"),
        "etf_rs_5d_512500_vs_159516_pct": rs_500_vs_159,
        "etf_right_side_near": etf_right_side_near,
        "targets": metrics,
        "errors": errors,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not metrics:
        sys.exit(2)


def _classify_ipo_board(code: str) -> tuple[str, str, int, str]:
    c = code.strip()
    if c.startswith("00"):
        return "sz00", "深市主板", 500, "09:15-11:30 / 13:00-15:00"
    if c.startswith("60"):
        return "sh60", "沪市主板", 500, "09:30-11:30 / 13:00-15:00"
    if c.startswith("30"):
        return "cy30", "创业板", 500, "09:15-11:30 / 13:00-15:00"
    if c.startswith("688"):
        return "kc688", "科创板", 500, "09:30-11:30 / 13:00-15:00"
    if c.startswith(("920", "8", "4")):
        return "bj920", "北交所", 100, "09:15-11:30 / 13:00-15:00"
    return "other", "其他", 500, "09:30-15:00"


def _to_pos_float(val) -> float | None:
    if val in (None, "", "-", "--", "&nbsp;"):
        return None
    try:
        num = float(str(val).strip().lstrip("*"))
        return round(num, 2) if num > 0 else None
    except ValueError:
        return None


def fetch_ipo_eastmoney(page_size: int = 40) -> list[dict]:
    """主数据源：东方财富数据中心新股申购日历。"""
    url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get?"
        "reportName=RPTA_APP_IPOAPPLY"
        "&columns=SECURITY_CODE,SECURITY_NAME,TRADE_MARKET,APPLY_CODE,APPLY_DATE,ISSUE_PRICE,AFTER_ISSUE_PE,LISTING_DATE"
        f"&pageNumber=1&pageSize={page_size}&sortColumns=APPLY_DATE&sortTypes=-1"
    )
    txt = _http_get(url, headers={"Referer": "https://data.eastmoney.com/"}, encoding="utf-8", timeout=10)
    obj = json.loads(txt)
    raw_rows = (obj.get("result") or {}).get("data") or []
    out = []
    for r in raw_rows:
        code = str(r.get("SECURITY_CODE") or "").strip()
        name = str(r.get("SECURITY_NAME") or "").strip()
        apply_date = str(r.get("APPLY_DATE") or "").strip()[:10]
        if not code or not name or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", apply_date):
            continue
        out.append({
            "code": code,
            "name": name,
            "apply_code": str(r.get("APPLY_CODE") or code).strip(),
            "apply_date": apply_date,
            "issue_price": _to_pos_float(r.get("ISSUE_PRICE")),
            "after_issue_pe": _to_pos_float(r.get("AFTER_ISSUE_PE")),
        })
    return out


def fetch_ipo_sina() -> list[dict]:
    """兜底数据源：新浪财经新股日历页。"""
    url = "https://vip.stock.finance.sina.com.cn/corp/go.php/vRPD_NewStockIssue/page/1.phtml"
    html = _http_get(url, headers={"Referer": "https://finance.sina.com.cn/"}, encoding="gbk", timeout=10)
    m = re.search(r'<table[^>]*id="NewStockTable"[^>]*>(.*?)</table>', html, re.S)
    if not m:
        return []
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S):
        tds = [re.sub(r"<[^>]+>", "", td).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 8 or not re.fullmatch(r"\d{6}", tds[0]):
            continue
        apply_date = tds[3][:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", apply_date):
            continue
        out.append({
            "code": tds[0],
            "name": tds[2],
            "apply_code": tds[1] if re.fullmatch(r"\d{6}", tds[1]) else tds[0],
            "apply_date": apply_date,
            "issue_price": _to_pos_float(tds[7]),
            "after_issue_pe": _to_pos_float(tds[8]) if len(tds) > 8 else None,
        })
    return out


def cmd_ipo(args: argparse.Namespace) -> None:
    """扫描今日及未来 N 个交易日可申购主板新股（默认仅盯深市主板 sz00，无新股时 has_alert=false 静默）。"""
    base_date = datetime.date.fromisoformat(args.date) if args.date else now_bj().date()
    days = max(0, int(args.days))
    raw_markets = [m.strip().lower() for m in (args.markets or "sz00").split(",") if m.strip()]
    if "all" in raw_markets:
        monitored = {"sz00", "sh60", "cy30", "kc688", "bj920"}
    else:
        monitored = set(raw_markets)

    rows: list[dict] = []
    source = ""
    errors: list[str] = []
    for src_name, fn in (("eastmoney", lambda: fetch_ipo_eastmoney(page_size=60 if args.date else 30)), ("sina", fetch_ipo_sina)):
        try:
            rows = fn()
            if rows:
                source = src_name
                break
        except Exception as exc:
            errors.append(f"{src_name}: {exc}")

    if not rows:
        out = {
            "fetched_at_beijing": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
            "today_date": base_date.isoformat(),
            "lookahead_trading_days": days,
            "markets_monitored": sorted(monitored),
            "source": None,
            "has_alert": False,
            "alerts": [],
            "upcoming_other_boards_preview": [],
            "errors": errors or ["所有新股日历源返回空数据"],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(2)

    alerts: list[dict] = []
    other_preview: list[dict] = []
    for item in rows:
        ad = datetime.date.fromisoformat(item["apply_date"])
        td_away = trading_days_between(base_date, ad)
        if td_away < 0 or td_away > days:
            continue
        board_key, board_cn, unit_shares, apply_window = _classify_ipo_board(item["code"])
        price = item["issue_price"]
        one_lot_cost = round(price * unit_shares, 2) if price is not None else None
        entry = {
            "board_key": board_key,
            "board": board_cn,
            "name": item["name"],
            "code": item["code"],
            "display_name": f"{item['name']}（{item['code']}）",
            "apply_code": item["apply_code"],
            "apply_date": item["apply_date"],
            "apply_weekday": WEEKDAY_CN[ad.weekday()],
            "trading_days_away": td_away,
            "calendar_days_away": (ad - base_date).days,
            "status": "TODAY" if td_away == 0 else "UPCOMING",
            "issue_price": price,
            "after_issue_pe": item["after_issue_pe"],
            "unit_shares": unit_shares,
            "one_lot_cost_yuan": one_lot_cost,
            "high_cost_warning": bool(one_lot_cost is not None and one_lot_cost > 15000.0),
            "apply_window": apply_window,
        }
        if board_key in monitored:
            alerts.append(entry)
        else:
            other_preview.append({
                "board": board_cn,
                "display_name": entry["display_name"],
                "apply_date": entry["apply_date"],
                "trading_days_away": td_away,
            })

    alerts.sort(key=lambda x: (x["apply_date"], x["code"]))
    other_preview.sort(key=lambda x: (x["apply_date"], x["display_name"]))
    out = {
        "fetched_at_beijing": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": base_date.isoformat(),
        "lookahead_trading_days": days,
        "markets_monitored": sorted(monitored),
        "source": source,
        "has_alert": len(alerts) > 0,
        "alerts": alerts,
        "upcoming_other_boards_preview": other_preview,
        "errors": errors,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


SCAN_SECTOR_ETFS = [
    ("sh510300", "沪深300ETF"),
    ("sh512500", "中证500ETF华夏"),
    ("sz159516", "半导体设备ETF"),
    ("sh512480", "半导体ETF"),
    ("sz159565", "汽车零部件ETF"),
    ("sh562500", "机器人ETF"),
    ("sh515230", "软件ETF"),
    ("sh512720", "计算机ETF"),
    ("sz159819", "人工智能ETF"),
    ("sh515880", "通信ETF"),
    ("sz159996", "家电ETF"),
    ("sz159992", "创新药ETF"),
    ("sh512400", "有色金属ETF"),
    ("sh516020", "化工ETF"),
    ("sh512660", "军工ETF"),
    ("sh515030", "新能源车ETF"),
    ("sh515790", "光伏ETF"),
    ("sz159928", "消费ETF"),
    ("sz159867", "畜牧ETF"),
    ("sz159869", "游戏ETF"),
]


def _fetch_sina_rank(sort_field: str = "amount", pages: int = 4, num: int = 80) -> list[dict]:
    """拉取新浪沪深A股实时排行榜（amount 成交额 / changepercent 涨幅）。"""
    rows: list[dict] = []
    for p in range(1, pages + 1):
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={p}&num={num}&sort={sort_field}&asc=0&node=hs_a"
        )
        txt = _http_get(url, headers={"Referer": "https://finance.sina.com.cn/"}, encoding="utf-8", timeout=10)
        batch = json.loads(txt)
        if not isinstance(batch, list) or not batch:
            break
        for x in batch:
            code = str(x.get("code") or "").strip()
            name = str(x.get("name") or "").strip()
            if not re.fullmatch(r"\d{6}", code) or not name:
                continue
            rows.append({
                "code": code,
                "name": name,
                "price": float(x.get("trade") or 0),
                "prev_close": float(x.get("settlement") or 0),
                "open": float(x.get("open") or 0),
                "high": float(x.get("high") or 0),
                "low": float(x.get("low") or 0),
                "pct": float(x.get("changepercent") or 0),
                "amt_yi": round(float(x.get("amount") or 0) / 1e8, 2),
                "turnover_rate": float(x.get("turnoverratio") or 0),
            })
    return rows


def _fetch_em_rank(fid: str = "f6", pages: int = 3, pz: int = 100) -> list[dict]:
    """兜底：东方财富沪深主板排行榜（f6 成交额 / f3 涨幅）。"""
    rows: list[dict] = []
    for p in range(1, pages + 1):
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get?"
            f"pn={p}&pz={pz}&po=1&np=1&fltt=2&invt=2&fid={fid}&fs=m:0+t:6,m:1+t:2"
            "&fields=f12,f14,f2,f3,f6,f8,f15,f16,f17,f18"
        )
        txt = _http_get(url, headers={"Referer": "https://quote.eastmoney.com/"}, encoding="utf-8", timeout=10)
        diff = ((json.loads(txt).get("data") or {}).get("diff")) or []
        if not diff:
            break
        for x in diff:
            code = str(x.get("f12") or "").strip()
            name = str(x.get("f14") or "").strip()
            if not re.fullmatch(r"\d{6}", code) or x.get("f2") in (None, "-"):
                continue
            rows.append({
                "code": code,
                "name": name,
                "price": float(x.get("f2") or 0),
                "prev_close": float(x.get("f18") or 0),
                "open": float(x.get("f17") or 0),
                "high": float(x.get("f15") or 0),
                "low": float(x.get("f16") or 0),
                "pct": float(x.get("f3") or 0),
                "amt_yi": round(float(x.get("f6") or 0) / 1e8, 2),
                "turnover_rate": float(x.get("f8") or 0),
            })
    return rows


def _fetch_mainboard_rank(kind: str, max_price: float, limit: int) -> tuple[list[dict], str, list[str]]:
    """拉取沪深主板非ST股票池，kind='amount' 或 'gainers'。"""
    errors: list[str] = []
    raw: list[dict] = []
    src = ""
    attempts = (
        ("sina", lambda: _fetch_sina_rank("amount" if kind == "amount" else "changepercent", pages=4, num=80)),
        ("eastmoney", lambda: _fetch_em_rank("f6" if kind == "amount" else "f3", pages=3, pz=100)),
    )
    for name, fn in attempts:
        try:
            raw = fn()
            if raw:
                src = name
                break
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    seen: set[str] = set()
    out: list[dict] = []
    for x in raw:
        c = x["code"]
        if c in seen:
            continue
        ok, _ = is_main_board_tradable(c, x["name"])
        if not ok or x["prev_close"] < 2.0 or x["prev_close"] > max_price:
            continue
        seen.add(c)
        out.append(x)
        if len(out) >= limit:
            break
    return out, src, errors


def _scan_one_sector(sym: str, label: str, bench_date: str) -> dict | None:
    try:
        rows = fetch_kline_qfq(sym, count=65)
        if len(rows) < 6:
            return None
        today_str = now_bj().date().isoformat()
        last = rows[-1]
        is_intraday = (last["day"] == today_str and now_bj().strftime("%H:%M") < "15:01")
        completed = rows[:-1] if is_intraday and len(rows) >= 7 else rows
        c_last = completed[-1]
        c_prev = completed[-2]
        closes_c = [r["close"] for r in completed]
        ma20 = sum(closes_c[-20:]) / min(20, len(closes_c))
        ret_5d = round((closes_c[-1] / closes_c[-6] - 1.0) * 100.0, 2) if len(closes_c) >= 6 else None
        d_bench = next((r for r in completed if r["day"] == bench_date), None)
        vs_mid = None
        bench_status = "无基准日"
        if d_bench:
            mid = (d_bench["open"] + d_bench["close"]) / 2.0
            hi = max(d_bench["open"], d_bench["close"])
            vs_mid = round((c_last["close"] / mid - 1.0) * 100.0, 2)
            bench_status = "过上沿" if c_last["close"] >= hi else ("过中位" if c_last["close"] >= mid else "未过中位")
        live_pct = round((last["close"] / c_last["close"] - 1.0) * 100.0, 2) if is_intraday else round((c_last["close"] / c_prev["close"] - 1.0) * 100.0, 2)
        return {
            "display_name": f"{label}（{sym[2:]}）",
            "code": sym[2:],
            "last_close_date": c_last["day"],
            "last_close": round(c_last["close"], 3),
            "above_ma20": c_last["close"] >= ma20,
            "ret_5d_pct": ret_5d,
            "bench_date": bench_date,
            "bench_status": bench_status,
            "vs_bench_mid_pct": vs_mid,
            "live_or_last_pct": live_pct,
            "is_intraday": is_intraday,
        }
    except Exception:
        return None


def calc_scan_price_caps(
    budget: float = 3000.0,
    min_commission: float = 5.0,
    commission_rate: float = 0.000235,
) -> tuple[float, float]:
    """根据单笔预算（元，1 手 = 100 股，含最低 5 元佣金）换算昨收价上限。

    返回 (pullback_max_price, dip_max_price)：
      - pullback/noon 条件单预留 +8.3% 上限限价及约 0.5% 缓冲（默认 3000 元 -> 27.50 元）；
      - dip 尾盘低吸（涨幅 <= +4%）预留约 3.3% 缓冲（默认 3000 元 -> 29.00 元）。
    """
    b = max(500.0, float(budget))
    fee = max(b * commission_rate, min_commission)
    usable = max(0.0, b - fee)
    pullback_cap = round(usable / 100.0 / 1.08909, 2)
    dip_cap = round(usable / 100.0 / 1.03276, 2)
    return pullback_cap, dip_cap


def _detect_recent_bench_date(lookback: int = 20) -> str:
    """动态从近 lookback 个已完成交易日的上证指数中定位最近一根放量中长阴线作为标杆基准日。"""
    try:
        rows = fetch_kline_qfq("sh000001", count=lookback + 10)
        if len(rows) < 7:
            return ""
        today_str = now_bj().date().isoformat()
        is_intraday = rows[-1]["day"] == today_str and now_bj().strftime("%H:%M") < "15:01"
        completed = rows[:-1] if is_intraday and len(rows) >= 8 else rows
        start_idx = max(5, len(completed) - lookback)
        # 优先：最近一根放量中长阴线（收阴、跌幅 <= -0.8% 且量 >= 前 5 日均量 1.05 倍）
        for i in range(len(completed) - 1, start_idx - 1, -1):
            cur = completed[i]
            prev = completed[i - 1]
            if prev["close"] <= 0:
                continue
            pct = (cur["close"] / prev["close"] - 1.0) * 100.0
            avg5_vol = sum(r["vol"] for r in completed[i - 5 : i]) / 5.0
            if cur["close"] < cur["open"] and pct <= -0.8 and avg5_vol > 0 and cur["vol"] >= avg5_vol * 1.05:
                return cur["day"]
        # 兜底：窗口内跌幅最大的阴线
        bearish: list[tuple[float, str]] = []
        for i in range(start_idx, len(completed)):
            cur = completed[i]
            prev = completed[i - 1]
            if prev["close"] > 0 and cur["close"] < cur["open"]:
                pct = (cur["close"] / prev["close"] - 1.0) * 100.0
                bearish.append((pct, cur["day"]))
        if bearish:
            bearish.sort(key=lambda x: x[0])
            return bearish[0][1]
        return completed[-1]["day"]
    except Exception:
        return ""


def _scan_one_stock(
    item: dict,
    need_pullback: bool,
    need_dip: bool,
    need_surge: bool,
    need_noon: bool = False,
    pullback_max_price: float = 27.5,
    dip_max_price: float = 29.0,
) -> dict | None:
    sym, _ = _symbol_to_qq(item["code"])
    try:
        rows = fetch_kline_qfq(sym, count=75)
        if len(rows) < 20:
            return None
        today_str = now_bj().date().isoformat()
        has_today_bar = rows[-1]["day"] == today_str
        hist = rows[:-1] if has_today_bar else rows
        if len(hist) < 16:
            return None
        y_bar = hist[-1]
        y_prev = hist[-2]
        y_pct = round((y_bar["close"] / y_prev["close"] - 1.0) * 100.0, 2) if y_prev["close"] > 0 else 0.0
        y_amt_yi = round(y_bar["amt_wan"] / 10000.0, 2)

        res: dict = {"pullback": None, "dip": None, "surge": None, "noon": None}
        disp = f"{item['name']}（{item['code']}）"
        prev_c = y_bar["close"]
        had_lu15 = any(
            hist[j - 1]["close"] > 0 and (hist[j]["close"] / hist[j - 1]["close"] - 1.0) >= 0.095
            for j in range(len(hist) - 15, len(hist))
        )

        # 1. 老龙头右侧反包候选（V4 合并升级版，昨收 <= pullback_max_price）：
        #    支路 A（经典1~4日涨停反包）：近 1~4 日曾涨停 + 距 5 日高点回撤 <= 15%；
        #    支路 B（多头洗盘1~4日反包）：近 15 日曾涨停 + MA20 > MA60 + 昨收 >= MA20
        #          + 自 15 日阶段高点洗盘 1~4 天且回撤 5%~22%（3年双池回测验证通过）。
        if need_pullback and prev_c <= pullback_max_price and y_pct < 6.0:
            lu_days_ago = None
            for ago in range(1, 5):
                idx = len(hist) - 1 - ago
                if idx >= 1 and hist[idx - 1]["close"] > 0:
                    p = (hist[idx]["close"] / hist[idx - 1]["close"] - 1.0) * 100.0
                    if p >= 9.5:
                        lu_days_ago = ago
                        break
            hi5 = max(r["high"] for r in hist[-5:])
            dd5 = round((1.0 - prev_c / hi5) * 100.0, 2) if hi5 > 0 else 0.0
            match_classic = (lu_days_ago is not None) and (dd5 <= 15.0)

            match_trend_washout = False
            peak_ago = None
            dd15_pb = None
            if had_lu15 and len(hist) >= 60:
                closes_pb = [r["close"] for r in hist]
                ma20_pb = sum(closes_pb[-20:]) / 20.0
                ma60_pb = sum(closes_pb[-60:]) / 60.0
                win15_h = [r["high"] for r in hist[-15:]]
                hi15_pb = max(win15_h)
                peak_pos = max(i for i, v in enumerate(win15_h) if v == hi15_pb)
                peak_ago = (len(win15_h) - 1) - peak_pos
                dd15_pb = round((1.0 - prev_c / hi15_pb) * 100.0, 2) if hi15_pb > 0 else 0.0
                if ma20_pb > ma60_pb and prev_c >= ma20_pb and 1 <= peak_ago <= 4 and 5.0 <= dd15_pb <= 22.0:
                    match_trend_washout = True

            if match_classic or match_trend_washout:
                if match_classic and match_trend_washout:
                    pb_tag = "双料命中（经典+多头洗盘反包）"
                elif match_classic:
                    pb_tag = "经典1~4日涨停反包"
                else:
                    pb_tag = "多头洗盘1~4日反包"
                wash_days = lu_days_ago if match_classic else peak_ago
                dd_ref = dd5 if match_classic else dd15_pb
                limit_up_p = calc_limit_price(prev_c, 0.10, decimals=2)
                trig75 = min(calc_limit_price(prev_c, 0.075, decimals=2), limit_up_p)
                trig80 = min(calc_limit_price(prev_c, 0.08, decimals=2), limit_up_p)
                lim83 = min(calc_limit_price(prev_c, 0.083, decimals=2), limit_up_p)
                res["pullback"] = {
                    "display_name": disp,
                    "code": item["code"],
                    "pullback_type": pb_tag,
                    "prev_close": round(prev_c, 2),
                    "yday_pct": y_pct,
                    "yday_amt_yi": y_amt_yi,
                    "washout_days": wash_days,
                    "dd_from_high_pct": dd_ref,
                    "dd_from_5d_high_pct": dd5,
                    "live_price": round(item["price"], 2),
                    "live_pct": round(item["pct"], 2),
                    "live_amt_yi": item["amt_yi"],
                    "trigger_75pct": trig75,
                    "trigger_80pct": trig80,
                    "limit_83pct": lim83,
                    "est_100sh_cost_83pct": round(lim83 * 100 + 5.0, 2),
                }

        # 2. 7天急跌修复黄金确认版预选（MA20>MA60 + 15日有涨停 + 距15日高回撤10%~23% + <= dip_max_price）
        if need_dip and prev_c <= dip_max_price and len(hist) >= 60:
            closes_h = [r["close"] for r in hist]
            ma20 = sum(closes_h[-20:]) / 20.0
            ma60 = sum(closes_h[-60:]) / 60.0
            hi15 = max(r["high"] for r in hist[-15:])
            dd15 = round((1.0 - prev_c / hi15) * 100.0, 2) if hi15 > 0 else 0.0
            if ma20 > ma60 and had_lu15 and 10.0 <= dd15 <= 23.0 and not (y_bar["close"] > y_bar["open"] and y_pct > 4.0):
                max_amt10_yi = max((r["amt_wan"] for r in hist[-10:]), default=0.0) / 10000.0
                max_vol10_w = max((r["vol"] for r in hist[-10:]), default=0.0) / 10000.0
                amp_live = round((item["high"] - item["low"]) / prev_c * 100.0, 2) if prev_c > 0 and item["high"] > 0 else 0.0
                cur_green_ok = (
                    item["price"] > item["open"] > 0
                    and 0.5 <= item["pct"] <= 4.0
                    and amp_live <= 12.0
                )
                res["dip"] = {
                    "display_name": disp,
                    "code": item["code"],
                    "prev_close": round(prev_c, 2),
                    "ma20": round(ma20, 2),
                    "ma60": round(ma60, 2),
                    "high_15d": round(hi15, 2),
                    "dd_from_15d_high_pct": dd15,
                    "today_dip_amt_10d_55pct_yi": round(max_amt10_yi * 0.55, 2),
                    "today_dip_vol_10d_55pct_wanshou": round(max_vol10_w * 0.55, 2),
                    "live_price": round(item["price"], 2),
                    "live_pct": round(item["pct"], 2),
                    "live_amt_yi": item["amt_yi"],
                    "live_amplitude_pct": amp_live,
                    "live_small_green_match": cur_green_ok,
                }

        # 3. 盘中突然放量拉升异动雷达（实时涨幅 >= 6.5% + 昨日未涨停）
        if need_surge and item["pct"] >= 6.5 and y_pct < 9.0:
            amt_ratio = round(item["amt_yi"] / y_amt_yi, 2) if y_amt_yi > 0 else None
            open_pct = round((item["open"] / prev_c - 1.0) * 100.0, 2) if prev_c > 0 and item["open"] > 0 else 0.0
            res["surge"] = {
                "display_name": disp,
                "code": item["code"],
                "prev_close": round(prev_c, 2),
                "open_pct": open_pct,
                "live_price": round(item["price"], 2),
                "live_pct": round(item["pct"], 2),
                "is_limit_up_now": item["pct"] >= 9.7,
                "yday_pct": y_pct,
                "yday_amt_yi": y_amt_yi,
                "live_amt_yi": item["amt_yi"],
                "amt_ratio_vs_yday": amt_ratio,
                "turnover_rate": item["turnover_rate"],
                "in_budget": prev_c <= pullback_max_price,
                "budget_max_price": pullback_max_price,
            }

        # 4. 午盘浅水下（-2.5% ~ 0%）午后钓鱼单（以午盘价 +7% 触发，上限 +7.5%，次日 T+1 兑现）
        if need_noon and prev_c <= pullback_max_price and -2.5 <= item["pct"] < 0.0:
            limit_up_p = calc_limit_price(prev_c, 0.10, decimals=2)
            trig7 = min(calc_limit_price(item["price"], 0.07, decimals=2), limit_up_p)
            lim75 = min(calc_limit_price(item["price"], 0.075, decimals=2), limit_up_p)
            trig_vs_prev = round((trig7 / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
            res["noon"] = {
                "display_name": disp,
                "code": item["code"],
                "prev_close": round(prev_c, 2),
                "noon_price": round(item["price"], 2),
                "noon_pct": round(item["pct"], 2),
                "had_lu_15d": had_lu15,
                "yday_pct": y_pct,
                "yday_amt_yi": y_amt_yi,
                "live_amt_yi": item["amt_yi"],
                "trigger_7pct": trig7,
                "trigger_vs_prev_pct": trig_vs_prev,
                "limit_75pct": lim75,
                "est_100sh_cost_75pct": round(lim75 * 100 + 5.0, 2),
            }
        return res
    except Exception:
        return None


def cmd_scan(args: argparse.Namespace) -> None:
    """按需全市场扫盘雷达：强势细分板块 / 洗盘1-4天老龙头反包 / 7天急跌修复 / 午盘浅水下钓鱼 / 盘中突发异动。"""
    mode = (args.mode or "all").strip().lower()
    pool_limit = max(20, min(150, int(args.pool)))
    budget = float(getattr(args, "budget", 3000.0) or 3000.0)
    pb_max, dip_max = calc_scan_price_caps(budget)
    do_sectors = mode in ("all", "sectors")
    do_pullback = mode in ("all", "pullback")
    do_dip = mode in ("all", "dip")
    do_noon = mode in ("all", "noon")
    do_surge = mode in ("surge",)

    raw_bench = (getattr(args, "bench_date", "") or "").strip()
    if raw_bench:
        bench_date = raw_bench
        bench_source = "manual"
    elif do_sectors:
        bench_date = _detect_recent_bench_date()
        bench_source = "auto_recent_bear_bar"
    else:
        bench_date = ""
        bench_source = "unused"

    out: dict = {
        "fetched_at_beijing": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "budget": budget,
        "pullback_max_price": pb_max,
        "dip_max_price": dip_max,
        "bench_date": bench_date or None,
        "bench_date_source": bench_source,
        "errors": [],
    }

    if do_sectors:
        sec_list: list[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            futs = [ex.submit(_scan_one_sector, sym, lbl, bench_date) for sym, lbl in SCAN_SECTOR_ETFS]
            for f in concurrent.futures.as_completed(futs):
                r = f.result()
                if r:
                    sec_list.append(r)
        sec_list.sort(key=lambda x: (x["vs_bench_mid_pct"] if x["vs_bench_mid_pct"] is not None else -999), reverse=True)
        out["sectors_cleared_bench"] = [x for x in sec_list if x["bench_status"] in ("过上沿", "过中位")]
        out["sectors_below_bench"] = [x for x in sec_list if x["bench_status"] == "未过中位"]

    if do_pullback or do_dip or do_noon:
        max_p = dip_max if do_dip else pb_max
        pool, src, errs = _fetch_mainboard_rank("amount", max_price=max_p, limit=pool_limit)
        out["active_pool_source"] = src
        out["active_pool_scanned"] = len(pool)
        out["errors"].extend(errs)
        pb_list: list[dict] = []
        dip_list: list[dict] = []
        noon_list: list[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            futs = [
                ex.submit(_scan_one_stock, it, do_pullback, do_dip, False, do_noon, pb_max, dip_max)
                for it in pool
            ]
            for f in concurrent.futures.as_completed(futs):
                r = f.result()
                if not r:
                    continue
                if r.get("pullback"):
                    pb_list.append(r["pullback"])
                if r.get("dip"):
                    dip_list.append(r["dip"])
                if r.get("noon"):
                    noon_list.append(r["noon"])
        if do_pullback:
            pb_list.sort(key=lambda x: (0 if 2 <= x["washout_days"] <= 4 else 1, -x["live_pct"], -x["yday_amt_yi"]))
            out["pullback_1_4d_candidates"] = pb_list
        if do_dip:
            dip_list.sort(key=lambda x: (not x["live_small_green_match"], -x["dd_from_15d_high_pct"]))
            out["dip_7d_candidates"] = dip_list
        if do_noon:
            noon_list.sort(key=lambda x: (not x["had_lu_15d"], -x["live_amt_yi"]))
            out["noon_underwater_candidates"] = noon_list

    if do_surge:
        pool, src, errs = _fetch_mainboard_rank("gainers", max_price=999.0, limit=pool_limit)
        # Keep only >= 6.5% gainers before fetching K-lines
        hot = [x for x in pool if x["pct"] >= 6.5]
        out["surge_source"] = src
        out["surge_gainers_checked"] = len(hot)
        out["errors"].extend(errs)
        s_list: list[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            futs = [
                ex.submit(_scan_one_stock, it, False, False, True, False, pb_max, dip_max)
                for it in hot
            ]
            for f in concurrent.futures.as_completed(futs):
                r = f.result()
                if r and r.get("surge"):
                    s_list.append(r["surge"])
        s_list.sort(key=lambda x: (x["amt_ratio_vs_yday"] if x["amt_ratio_vs_yday"] is not None else -1), reverse=True)
        out["intraday_surge_candidates"] = s_list

    print(json.dumps(out, ensure_ascii=False, indent=2))


def _feishu_sign(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _post_json(url: str, payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def cmd_notify(args: argparse.Namespace) -> None:
    webhook = (args.webhook or os.environ.get("FEISHU_WEBHOOK_URL") or "").strip()
    secret = (os.environ.get("FEISHU_SECRET") or "").strip()
    if not webhook:
        if args.if_configured:
            print(json.dumps({"status": "skipped", "reason": "未配置 FEISHU_WEBHOOK_URL，跳过飞书推送"}, ensure_ascii=False))
            return
        print("ERROR: 未提供飞书 Webhook（请设置环境变量 FEISHU_WEBHOOK_URL 或传入 --webhook）。", file=sys.stderr)
        sys.exit(1)

    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            content = f.read().strip()
    else:
        content = (args.text or "").strip()

    if not content:
        print("ERROR: 推送内容为空。", file=sys.stderr)
        sys.exit(1)

    first_line = content.splitlines()[0].lstrip("# ").strip()
    title = args.title or (first_line if ("早报" in first_line or "Quant" in first_line) else f"A股量化早报 · {first_line[:40]}")

    card_payload: dict = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": content},
            ],
        },
    }
    if secret:
        ts = int(time.time())
        card_payload["timestamp"] = str(ts)
        card_payload["sign"] = _feishu_sign(secret, ts)

    res = _post_json(webhook, card_payload)
    if res.get("code") == 0:
        print(json.dumps({"status": "sent", "mode": "interactive_card"}, ensure_ascii=False))
        return

    # 降级纯文本重试
    txt_payload: dict = {"msg_type": "text", "content": {"text": f"{title}\n\n{content}"}}
    if secret:
        ts = int(time.time())
        txt_payload["timestamp"] = str(ts)
        txt_payload["sign"] = _feishu_sign(secret, ts)
    res2 = _post_json(webhook, txt_payload)
    if res2.get("code") == 0:
        print(json.dumps({"status": "sent", "mode": "plain_text"}, ensure_ascii=False))
        return

    print(f"ERROR: 飞书推送失败: {json.dumps(res2, ensure_ascii=False)}", file=sys.stderr)
    sys.exit(2)


_US_MONTH_MAP = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}


def _expected_us_trade_date(today_dt: datetime.date) -> datetime.date:
    """给定北京时间交易日 today_dt，推算最近的“昨夜美股收盘日”（周一对应上周五，周二~周五对应昨日）。"""
    wd = today_dt.weekday()
    if wd == 0:
        return today_dt - datetime.timedelta(days=3)
    if wd == 6:
        return today_dt - datetime.timedelta(days=2)
    return today_dt - datetime.timedelta(days=1)


def _parse_sina_asia_index(raw_val: str, code_label: str, today_str: str, now_hhmm: str) -> dict | None:
    """解析新浪亚太指数行情（b_KOSPI / b_NKY），强校验 quote_date == today_date 且 >= 08:00 BJT 防休市旧数。"""
    parts = raw_val.split(",")
    if len(parts) < 12:
        return None
    try:
        name = parts[0].strip()
        price = float(parts[1])
        quote_date = parts[6].strip()
        quote_time_bj = parts[7].strip()
        open_p = float(parts[8])
        prev_c = float(parts[9])
        high_p = float(parts[10])
        low_p = float(parts[11])
    except (ValueError, IndexError):
        return None
    if prev_c <= 0 or open_p <= 0 or price <= 0:
        return None
    open_gap_pct = round((open_p / prev_c - 1.0) * 100.0, 2)
    live_pct = round((price / prev_c - 1.0) * 100.0, 2)
    if now_hhmm < "08:00":
        is_today = False
        stale_reason = f"当前北京时间 {now_hhmm} < 08:00，当地尚未开盘"
    elif quote_date != today_str:
        is_today = False
        stale_reason = f"返回日期 {quote_date} ≠ 今日 {today_str}（当地公众假期休市，严禁当今日信号）"
    else:
        is_today = True
        stale_reason = None
    return {
        "symbol": code_label,
        "name": name,
        "price": round(price, 2),
        "open": round(open_p, 2),
        "high": round(high_p, 2),
        "low": round(low_p, 2),
        "prev_close": round(prev_c, 2),
        "open_gap_pct": open_gap_pct,
        "live_pct": live_pct,
        "quote_date": quote_date,
        "quote_time_bj": quote_time_bj,
        "is_today_session": is_today,
        "stale_reason": stale_reason,
        "source": "sina",
    }


def _parse_sina_us_index(raw_val: str, code_label: str, today_dt: datetime.date) -> dict | None:
    """解析新浪美股指数行情（gb_ixic / gb_sox），校验昨夜美股日期防美国假期旧收盘。"""
    parts = raw_val.split(",")
    if len(parts) < 27:
        return None
    try:
        name = parts[0].strip()
        price = float(parts[1])
        change_pct = float(parts[2])
        bj_ts = parts[3].strip()
        open_p = float(parts[5])
        high_p = float(parts[6])
        low_p = float(parts[7])
        us_ts = parts[25].strip()
        prev_c = float(parts[26])
    except (ValueError, IndexError):
        return None
    if prev_c <= 0 or price <= 0:
        return None
    us_trade_date = None
    m = re.match(r"([A-Za-z]{3})\s+(\d{1,2})\b", us_ts)
    if m and m.group(1) in _US_MONTH_MAP:
        mon = _US_MONTH_MAP[m.group(1)]
        day_num = int(m.group(2))
        yr = today_dt.year
        if len(parts) > 29 and parts[29].strip().isdigit():
            yr = int(parts[29].strip())
        elif today_dt.month == 1 and mon == 12:
            yr = today_dt.year - 1
        try:
            us_trade_date = datetime.date(yr, mon, day_num).isoformat()
        except ValueError:
            us_trade_date = None
    expected_dt = _expected_us_trade_date(today_dt).isoformat()
    is_fresh = (us_trade_date == expected_dt)
    stale_reason = None if is_fresh else f"美股最新日期 {us_trade_date or '未知'} ≠ 预期隔夜 {expected_dt}（美股前一交易日可能休市）"
    return {
        "symbol": code_label,
        "name": name,
        "price": round(price, 2),
        "open": round(open_p, 2),
        "high": round(high_p, 2),
        "low": round(low_p, 2),
        "prev_close": round(prev_c, 2),
        "change_pct": round(change_pct, 2),
        "us_trade_date": us_trade_date,
        "expected_us_date": expected_dt,
        "bj_update_time": bj_ts,
        "is_fresh_overnight": is_fresh,
        "stale_reason": stale_reason,
        "source": "sina",
    }


def _fetch_overseas_yahoo_one(yahoo_sym: str, code_label: str, is_asia: bool, today_dt: datetime.date, now_hhmm: str) -> dict | None:
    """兜底源：雅虎财经海外指数（使用倒数第二根有效K线收盘作真实昨收，绝不用 chartPreviousClose）。"""
    enc = urllib.parse.quote(yahoo_sym, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?interval=1d&range=5d"
    txt = _http_get(url, timeout=8)
    data = json.loads(txt)
    res = ((data.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return None
    meta = res.get("meta") or {}
    ts_list = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    offset = int(meta.get("gmtoffset") or 0)
    valid = []
    for i, ts in enumerate(ts_list):
        if i < len(opens) and i < len(closes) and opens[i] is not None and closes[i] is not None:
            dt_str = (datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc) + datetime.timedelta(seconds=offset)).date().isoformat()
            valid.append((dt_str, float(opens[i]), float(highs[i] or closes[i]), float(lows[i] or closes[i]), float(closes[i])))
    if len(valid) < 2:
        return None
    last_dt, op, hi, lo, cl = valid[-1]
    prev_c = valid[-2][4]
    live_p = float(meta.get("regularMarketPrice") or cl)
    if prev_c <= 0 or op <= 0:
        return None
    today_str = today_dt.isoformat()
    if is_asia:
        if now_hhmm < "08:00":
            is_today, stale_reason = False, f"当前北京时间 {now_hhmm} < 08:00，当地尚未开盘"
        elif last_dt != today_str:
            is_today, stale_reason = False, f"返回日期 {last_dt} ≠ 今日 {today_str}（当地公众假期休市，严禁当今日信号）"
        else:
            is_today, stale_reason = True, None
        return {
            "symbol": code_label,
            "name": meta.get("shortName") or code_label,
            "price": round(live_p, 2),
            "open": round(op, 2),
            "high": round(hi, 2),
            "low": round(lo, 2),
            "prev_close": round(prev_c, 2),
            "open_gap_pct": round((op / prev_c - 1.0) * 100.0, 2),
            "live_pct": round((live_p / prev_c - 1.0) * 100.0, 2),
            "quote_date": last_dt,
            "quote_time_bj": now_hhmm,
            "is_today_session": is_today,
            "stale_reason": stale_reason,
            "source": "yahoo",
        }
    expected_dt = _expected_us_trade_date(today_dt).isoformat()
    is_fresh = (last_dt == expected_dt)
    stale_reason = None if is_fresh else f"美股最新日期 {last_dt} ≠ 预期隔夜 {expected_dt}（美股前一交易日可能休市）"
    return {
        "symbol": code_label,
        "name": meta.get("shortName") or code_label,
        "price": round(live_p, 2),
        "open": round(op, 2),
        "high": round(hi, 2),
        "low": round(lo, 2),
        "prev_close": round(prev_c, 2),
        "change_pct": round((live_p / prev_c - 1.0) * 100.0, 2),
        "us_trade_date": last_dt,
        "expected_us_date": expected_dt,
        "bj_update_time": now_hhmm,
        "is_fresh_overnight": is_fresh,
        "stale_reason": stale_reason,
        "source": "yahoo",
    }


def _classify_overseas_signals(indices: dict) -> dict:
    """按 2024-2026（722日/658日交集）实测边界输出海外先导信号：下跌看韩股主锚、上涨看日韩双高开≥+1%过滤、防日经独跌误导与休市防呆。"""
    ks = indices.get("ks11")
    nk = indices.get("n225")
    ix = indices.get("ixic")
    sox = indices.get("sox")

    ks_ok = bool(ks and ks.get("is_today_session"))
    nk_ok = bool(nk and nk.get("is_today_session"))
    ix_ok = bool(ix and ix.get("is_fresh_overnight"))
    sox_ok = bool(sox and sox.get("is_fresh_overnight"))

    ks_gap = ks["open_gap_pct"] if ks_ok else None
    nk_gap = nk["open_gap_pct"] if nk_ok else None
    ix_chg = ix["change_pct"] if ix_ok else None
    sox_chg = sox["change_pct"] if sox_ok else None

    flags = {
        "ks_strong_down": bool(ks_ok and ks_gap <= -1.5),
        "ks_mild_down": bool(ks_ok and -1.5 < ks_gap <= -1.0),
        "ks_nk_dual_down_small_sample": bool(ks_ok and nk_ok and ks_gap <= -1.5 and nk_gap <= -1.5),
        "nk_solo_down_trap": bool(nk_ok and ks_ok and nk_gap <= -1.0 and ks_gap > -1.0),
        "us_up_kr_down_divergence": bool(sox_ok and ks_ok and sox_chg >= 1.0 and ks_gap <= 0.0),
        "us_down_kr_up_divergence_small_sample": bool(ix_ok and ks_ok and ix_chg <= -1.0 and ks_gap >= 0.0),
        "ks_nk_up_resonance": bool(ks_ok and nk_ok and ks_gap >= 1.0 and nk_gap >= 1.0),
        "ks_up_nk_unconfirmed": bool(ks_ok and nk_ok and ks_gap >= 1.0 and nk_gap < 1.0),
        "sox_ks_up_resonance": bool(sox_ok and ks_ok and sox_chg >= 1.0 and ks_gap >= 1.0),
        "ks_up_weak_asymmetry": bool(ks_ok and (not nk_ok) and ks_gap >= 1.5 and not (sox_ok and sox_chg >= 1.0)),
        "nasdaq_drain_muyuan": bool(ix_ok and ix_chg >= 2.0),
        "kr_holiday_fallback_nk": bool((not ks_ok) and nk_ok),
        "intraday_gap_fade_reminder": bool((ix_ok and abs(ix_chg) >= 2.0) or (sox_ok and abs(sox_chg) >= 1.5)),
    }
    alerts: list[str] = []
    if flags["ks_strong_down"]:
        if ks_gap <= -2.0:
            msg = f"【强下跌信号】08:00 韩股低开 {ks_gap:+.2f}%（≤-2.0%，历史 510300 收跌 76% / 159516 收跌 74%），全天预测可果断看跌"
        else:
            msg = f"【强下跌信号】08:00 韩股低开 {ks_gap:+.2f}%（≤-1.5%，历史 510300 收跌 73% / 159516 收跌 66%），全天预测偏看跌"
        if flags["ks_nk_dual_down_small_sample"]:
            msg += f"（叠加日经225 低开 {nk_gap:+.2f}%，双低开共振小样本 n=17 历史 510300 收跌 94%）"
        alerts.append(msg)
    elif flags["ks_mild_down"]:
        alerts.append(f"【偏弱信号】08:00 韩股低开 {ks_gap:+.2f}%（≤-1.0%，历史 510300 收跌 71%～72%）")

    if flags["nk_solo_down_trap"]:
        alerts.append(f"【防日经独跌误判】日经225 低开 {nk_gap:+.2f}% 但韩股仅 {ks_gap:+.2f}% 未跟跌（常系日元/日央行扰动，历史 n=20 510300 反有 55% 收涨），切忌单凭日经跌看空 A 股")

    if flags["us_up_kr_down_divergence"]:
        alerts.append(f"【美涨韩跌背离排雷】隔夜费半 {sox_chg:+.2f}% 但 08:00 韩股反手低开 {ks_gap:+.2f}%（历史 159516 收涨率暴跌至 38.8%，严禁线性看多）")
    if flags["us_down_kr_up_divergence_small_sample"]:
        alerts.append(f"【美跌韩涨背离·小样本n=18参考】隔夜纳指 {ix_chg:+.2f}% 但 08:00 韩股高开 {ks_gap:+.2f}%，隔夜美股利空大概率衰减")

    if flags["ks_nk_up_resonance"]:
        msg = f"【日韩双高开上涨共振】08:00 韩股高开 {ks_gap:+.2f}% 且日经225 同步高开 {nk_gap:+.2f}%（大样本 n=40：历史 510300 收涨 72.5% / 159516 收涨 65.0%，有效补齐上涨侧短板）"
        if flags["sox_ks_up_resonance"]:
            msg += f"；叠加隔夜费半 {sox_chg:+.2f}% 三重共振（09:25 实盘仍防高开兑现）"
        alerts.append(msg)
    elif flags["ks_up_nk_unconfirmed"]:
        msg = f"【韩股独涨·日经未跟滤噪】08:00 韩股高开 {ks_gap:+.2f}% 但日经225 仅 {nk_gap:+.2f}%（<+1.0%，大样本 n=82 历史 510300 收涨仅 57.3% / 159516 仅 53.7%，近似抛硬币，勿当高把握看多）"
        if flags["sox_ks_up_resonance"]:
            msg += f"（注：隔夜费半 {sox_chg:+.2f}% 仍有一定支撑，但须防高开回落）"
        alerts.append(msg)
    elif flags["sox_ks_up_resonance"]:
        alerts.append(f"【费半+韩股双涨共振】隔夜费半 {sox_chg:+.2f}% 且 08:00 韩股高开 {ks_gap:+.2f}%（2026 年 159516 收涨率 67.2%；09:25 仍防高开兑现）")
    elif flags["ks_up_weak_asymmetry"]:
        alerts.append(f"【上涨侧不对称提醒】08:00 韩股高开 {ks_gap:+.2f}%，但缺乏日经/费半共振时全天收涨仅 60% 左右，不可当高把握看多信号")

    if flags["nasdaq_drain_muyuan"]:
        alerts.append(
            f"【科技分流防御板块提示】隔夜纳指大涨 {ix_chg:+.2f}%（≥+2%），内需/农业等防御标的常受科技资金分流（示例基准 牧原股份（002714）历史全天收涨率降至 34.2%）"
        )
    if flags["kr_holiday_fallback_nk"]:
        alerts.append(f"【韩国休市日经兜底】韩股未开盘（已屏蔽旧数），改看日经225 08:00 开盘 {nk_gap:+.2f}%（盘中 {nk['live_pct']:+.2f}%）作亚太参考（留意日元单独扰动）")
    if flags["intraday_gap_fade_reminder"]:
        alerts.append("【09:25实盘拆分提醒】隔夜美股/费半波动较大，实盘严守不追高开（高开低走率65.8%）/不割低开（低开高走率65.2%），与全天方向预测拆分执行")

    return {
        "flags": flags,
        "alerts": alerts,
        "should_mention_in_brief": bool(alerts),
    }


def cmd_overseas(args: argparse.Namespace) -> None:
    """拉取隔夜美股（^IXIC/^SOX）与 08:00 亚太先导（^KS11 主信号 + ^N225 副参考），带休市防呆校验。"""
    now = now_bj()
    today_dt = now.date()
    today_str = today_dt.isoformat()
    now_hhmm = now.strftime("%H:%M")
    if getattr(args, "date", None):
        today_dt = datetime.date.fromisoformat(args.date)
        today_str = today_dt.isoformat()

    indices: dict = {"ks11": None, "n225": None, "ixic": None, "sox": None}
    errors: list[str] = []

    try:
        url = "https://hq.sinajs.cn/list=b_KOSPI,b_NKY,gb_ixic,gb_sox"
        txt = _http_get(url, headers={"Referer": "https://finance.sina.com.cn/"}, encoding="gbk", timeout=8)
        raw_map: dict[str, str] = {}
        for line in txt.splitlines():
            m = re.search(r'hq_str_([A-Za-z0-9_]+)="([^"]*)"', line)
            if m and m.group(2):
                raw_map[m.group(1)] = m.group(2)
        if "b_KOSPI" in raw_map:
            indices["ks11"] = _parse_sina_asia_index(raw_map["b_KOSPI"], "^KS11", today_str, now_hhmm)
        if "b_NKY" in raw_map:
            indices["n225"] = _parse_sina_asia_index(raw_map["b_NKY"], "^N225", today_str, now_hhmm)
        if "gb_ixic" in raw_map:
            indices["ixic"] = _parse_sina_us_index(raw_map["gb_ixic"], "^IXIC", today_dt)
        if "gb_sox" in raw_map:
            indices["sox"] = _parse_sina_us_index(raw_map["gb_sox"], "^SOX", today_dt)
    except Exception as exc:
        errors.append(f"sina_overseas: {exc}")

    fallback_spec = [
        ("ks11", "^KS11", True),
        ("n225", "^N225", True),
        ("ixic", "^IXIC", False),
        ("sox", "^SOX", False),
    ]
    for key, ysym, is_asia in fallback_spec:
        if indices[key] is None:
            try:
                indices[key] = _fetch_overseas_yahoo_one(ysym, ysym, is_asia, today_dt, now_hhmm)
            except Exception as exc:
                errors.append(f"yahoo_{key}: {exc}")

    signals = _classify_overseas_signals(indices)
    out = {
        "fetched_at_beijing": now.strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today_str,
        "methodology_note": "主口径为 08:00 韩股开盘跳空 open_gap_pct（722日回测验证）；live_pct 为 08:30 盘初参考（未经分钟级回测）；日经225 仅作韩国休市替补与双共振小样本辅助。",
        "indices": indices,
        "signals": signals,
        "errors": errors,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="A-Share Quant Agent 行情校验、预测复盘与飞书推送工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="输出当前北京时间、星期、是否交易日、是否超09:15及待复盘日期")

    p_q = sub.add_parser("quotes", help="四源交叉拉取精确行情并校验交易日期与收盘状态")
    p_q.add_argument("codes", nargs="+", help="6位证券代码列表，如 510300 159516 002714 512500 002371")

    p_reg = sub.add_parser("regime", help="精确拉取三大指数、沪深两市成交额及核心ETF/个股前复权MA20/EXPMA17/EXPMA55")
    p_reg.add_argument("codes", nargs="*", help="可选：追加监测的6位证券代码（如机动仓持仓股）")

    p_ovs = sub.add_parser("overseas", help="拉取隔夜纳指/费半与08:00韩股KOSPI/日经225开盘跳空（带休市日期防呆与信号分类）")
    p_ovs.add_argument("--date", help="可选：指定基准日期 YYYY-MM-DD（测试用）")

    p_ipo = sub.add_parser("ipo", help="扫描今日及未来N个交易日可打新主板新股日历（东财主源+新浪兜底）")
    p_ipo.add_argument("--days", type=int, default=3, help="前瞻交易日数（默认 3，覆盖今日及未来 3 个交易日）")
    p_ipo.add_argument("--markets", default="sz00", help="监控板块逗号分隔：sz00（默认）/ sh60 / all")
    p_ipo.add_argument("--date", help="可选：指定基准日期 YYYY-MM-DD（用于回测/测试）")

    p_scan = sub.add_parser("scan", help="按需全市场扫盘：强势细分板块 / 洗盘1-4天反包 / 7天急跌修复 / 午盘浅水下钓鱼 / 盘中突发异动")
    p_scan.add_argument("--mode", default="all", choices=["all", "sectors", "pullback", "dip", "noon", "surge"], help="扫描模式（默认 all）")
    p_scan.add_argument("--pool", type=int, default=80, help="高成交/涨幅主板扫描样本数（默认 80）")
    p_scan.add_argument("--budget", type=float, default=3000.0, help="单笔预算金额（元，默认 3000，按 1 手 100 股含最低 5 元佣金自动换算反包/低吸股价上限）")
    p_scan.add_argument("--bench-date", default="", help="可选：板块突破对比的标杆阴线日期 YYYY-MM-DD（不传则自动从近 20 日上证指数定位最新放量阴线）")

    p_rec = sub.add_parser("record", help="校验并写入当日预测记录，自动重绘 预测记录.md")
    p_rec.add_argument("--input", required=True, help="预测 JSON 文件路径")
    p_rec.add_argument("--allow-non-trading", action="store_true", help="测试用：允许非交易日写入")

    p_rev = sub.add_parser("review", help="拉取精确收盘价完成指定日期复盘，自动更新统计面板")
    p_rev.add_argument("--date", required=True, help="待复盘交易日 YYYY-MM-DD")
    p_rev.add_argument("--quotes-file", help="可选：外部核实后的行情 JSON 文件路径")
    p_rev.add_argument("--counter", nargs="*", help="可选：明确因预测所列反向证据兑现导致方向错判的标的代码，如 510300")
    p_rev.add_argument("--gap-fade", nargs="*", help="可选：因隔夜外盘大幅波动导致早盘跳空高开/低开反杀的标的代码，如 159516")
    p_rev.add_argument("--neither", nargs="*", help="可选：方向错且主因/反向均未覆盖（突发黑天鹅）的标的代码，如 002714")

    p_not = sub.add_parser("notify", help="推送消息卡片到飞书自定义机器人 Webhook")
    p_not.add_argument("--file", help="要推送的 Markdown/文本文件路径")
    p_not.add_argument("--text", help="直接传入要推送的文本内容")
    p_not.add_argument("--title", help="可选卡片标题（默认含‘早报’以匹配飞书关键词校验）")
    p_not.add_argument("--webhook", help="可选直接指定飞书 Webhook（默认读环境变量 FEISHU_WEBHOOK_URL）")
    p_not.add_argument("--if-configured", action="store_true", help="若未配置 FEISHU_WEBHOOK_URL 则静默跳过不报错")

    args = parser.parse_args()
    if args.cmd == "status":
        cmd_status(args)
    elif args.cmd == "quotes":
        cmd_quotes(args)
    elif args.cmd == "regime":
        cmd_regime(args)
    elif args.cmd == "overseas":
        cmd_overseas(args)
    elif args.cmd == "ipo":
        cmd_ipo(args)
    elif args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "record":
        cmd_record(args)
    elif args.cmd == "review":
        cmd_review(args)
    elif args.cmd == "notify":
        cmd_notify(args)


if __name__ == "__main__":
    main()
