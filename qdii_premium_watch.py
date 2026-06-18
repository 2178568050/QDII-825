# -*- coding: utf-8 -*-
"""
QDII 场内基金溢价提醒 + 历史溢价采集。

用法（在 QDII 目录下）：
  python qdii_premium_watch.py              # 实时溢价提醒
  python qdii_premium_watch.py --history    # 拉取/更新历史溢价到 data/qdii_premium/
  python qdii_premium_watch.py --watch 60   # 每 60 秒刷新提醒
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

# 默认监控标的
DEFAULT_CODES: Dict[str, str] = {
    "159941": "广发纳指100ETF",
    "159660": "汇添富纳指100ETF",
    "161128": "标普科技LOF",
}

# 161128 为 LOF，其余按 ETF 处理
LOF_CODES = frozenset({"161128", "161125"})

# 东财 App 估值口径：T-1 公布净值 + 跟踪指数日涨跌（与 HaoETF「最新估值」一致）
INDEX_FOR_CODE: Dict[str, str] = {
    "513870": ".IXIC",
    "513390": ".IXIC",
    "513110": ".IXIC",
    "159501": ".IXIC",
    "159660": ".IXIC",
    "159941": ".IXIC",
    "161128": ".IXIC",
    "159509": ".IXIC",
    "513100": ".IXIC",
    "513500": ".INX",
    "159612": ".INX",
    "159655": ".INX",
    "161125": ".INX",
}

_INDEX_RET_CACHE: Dict[str, Dict[str, float]] = {}

# 全局默认（无 optimal_thresholds.json 时回退）
DEFAULT_BUY_TH = 2.0
DEFAULT_SELL_TH = 8.0


def _load_optimal_thresholds() -> Dict[str, Dict[str, float]]:
    """从回测结果加载各 ETF 最优买卖阈值。"""
    path = _data_dir() / "optimal_thresholds.json"
    if not path.is_file():
        return {}
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return {
            code: {"buy_th": float(v["buy_th"]), "sell_th": float(v["sell_th"])}
            for code, v in data.get("funds", {}).items()
        }
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return {}


def _thresholds_for(code: str, optimal: Dict[str, Dict[str, float]]) -> Tuple[float, float]:
    th = optimal.get(code, {})
    return th.get("buy_th", DEFAULT_BUY_TH), th.get("sell_th", DEFAULT_SELL_TH)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}

_HISTORY_ROW_RE = re.compile(
    r"\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)\s*\|"
    r"\s*([^|]*?)\s*\|\s*([-\d.]+)%\s*\|"
)


def _data_dir() -> Path:
    d = Path(__file__).resolve().parent / "data" / "qdii_premium"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sina_symbol(code: str) -> str:
    code = code.strip()
    if code.startswith(("5", "6")) and not code.startswith("159"):
        return f"sh{code}"
    return f"sz{code}"


def _eastmoney_secid(code: str) -> str:
    code = code.strip()
    if code.startswith(("5", "6", "9")) and not code.startswith("159"):
        return f"1.{code}"
    return f"0.{code}"


def _fetch_price_sina(code: str) -> Tuple[Optional[float], str]:
    """新浪实时价（东财不可用时的备用）。"""
    url = f"https://hq.sinajs.cn/list={_sina_symbol(code)}"
    headers = {**_HEADERS, "Referer": "https://finance.sina.com.cn/"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        text = resp.text
        m = re.search(r'="([^"]+)"', text)
        if not m:
            return None, ""
        parts = m.group(1).split(",")
        if len(parts) < 4:
            return None, ""
        price = float(parts[3])
        if price <= 0:
            return None, ""
        ts = f"{parts[30]} {parts[31]}" if len(parts) > 31 else ""
        return price, ts.strip()
    except Exception:
        return None, ""


def _fetch_price_eastmoney(code: str) -> Tuple[Optional[float], str]:
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {"secid": _eastmoney_secid(code), "fields": "f43,f57,f58", "fltt": "2"}
    try:
        resp = requests.get(url, params=params, headers=_HEADERS, timeout=10)
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}
        price = data.get("f43")
        if price in (None, "", "-"):
            return None, ""
        p = float(price)
        if p <= 0:
            return None, ""
        return p, str(data.get("f57") or data.get("f58") or "")
    except Exception:
        return None, ""


def fetch_live_price(code: str) -> Tuple[Optional[float], str, str]:
    """返回 (现价, 时间, 来源)。"""
    price, ts = _fetch_price_eastmoney(code)
    if price is not None:
        return price, ts, "eastmoney"
    price, ts = _fetch_price_sina(code)
    if price is not None:
        return price, ts, "sina"
    return None, "", ""


def _fetch_premium(code: str, price: float) -> Tuple[Optional[float], str]:
    from data_provider_premium import get_etf_premium_pct

    return get_etf_premium_pct(code, price)


def _signal_tag(premium: Optional[float], buy_th: float, sell_th: float) -> str:
    if premium is None:
        return "[?]"
    if premium <= buy_th:
        return "[买]"
    if premium >= sell_th:
        return "[卖]"
    return "[望]"


def _signal_label(premium: Optional[float], buy_th: float, sell_th: float) -> str:
    if premium is None:
        return "无数据"
    if premium <= buy_th:
        return "可考虑买入"
    if premium >= sell_th:
        return "可考虑卖出"
    return "观望"


def fetch_haoetf_history(code: str) -> List[Dict[str, Any]]:
    """尝试从 HaoETF 页面解析近期历史（页面为 JS 渲染时可能为空）。"""
    url = f"https://www.haoetf.com/qdii/{code}"
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        text = resp.text
    except Exception:
        return []

    rows: List[Dict[str, Any]] = []
    for m in _HISTORY_ROW_RE.finditer(text):
        date_s, close_s, nav_t1_s, est_t1_s, est_err_s, prem_s = m.groups()
        try:
            rows.append(
                {
                    "date": date_s,
                    "close": float(close_s),
                    "nav_t1": float(nav_t1_s),
                    "estimate_t1": float(est_t1_s),
                    "estimate_error_pct": est_err_s.strip(),
                    "premium_t1_pct": float(prem_s),
                    "source": "haoetf",
                }
            )
        except ValueError:
            continue
    return rows


def _fetch_close_sina(code: str, datalen: int = 2000) -> Dict[str, float]:
    """新浪财经日 K 收盘价（ETF/LOF 场内）。"""
    url = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
    params = {
        "symbol": _sina_symbol(code),
        "scale": 240,
        "ma": "no",
        "datalen": datalen,
    }
    out: Dict[str, float] = {}
    try:
        resp = requests.get(url, params=params, headers=_HEADERS, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return out
        for row in data:
            day = str(row.get("day", ""))[:10]
            close = row.get("close")
            if day and close not in (None, ""):
                out[day] = float(close)
    except Exception:
        pass
    return out


def _fetch_close_akshare(code: str) -> Dict[str, float]:
    try:
        import akshare as ak
    except ImportError:
        return {}
    out: Dict[str, float] = {}
    try:
        if code in LOF_CODES:
            df = ak.fund_lof_hist_em(
                symbol=code, period="daily", start_date="20150101", end_date="20991231", adjust=""
            )
        else:
            df = ak.fund_etf_hist_em(
                symbol=code, period="daily", start_date="20150101", end_date="20991231", adjust=""
            )
        if df is None or df.empty:
            return out
        date_col = df.columns[0]
        close_col = "收盘" if "收盘" in df.columns else df.columns[2]
        for _, row in df.iterrows():
            d = row[date_col]
            key = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
            out[key] = float(row[close_col])
    except Exception:
        pass
    return out


def _fetch_close_eastmoney(code: str, limit: int = 1200) -> Dict[str, float]:
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {
        "secid": _eastmoney_secid(code),
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "0",
        "end": "20500101",
        "lmt": str(limit),
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
    }
    out: Dict[str, float] = {}
    for attempt in range(4):
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=25)
            resp.raise_for_status()
            klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
            for line in klines:
                parts = line.split(",")
                if len(parts) >= 3:
                    out[parts[0]] = float(parts[2])
            if out:
                break
        except Exception:
            if attempt < 3:
                time.sleep(1.5 + attempt)
    return out


def fetch_close_history(code: str) -> Dict[str, float]:
    """多数据源合并收盘价，优先新浪（稳定）。"""
    merged: Dict[str, float] = {}
    for fetcher in (_fetch_close_sina, _fetch_close_akshare, _fetch_close_eastmoney):
        part = fetcher(code)
        for d, c in part.items():
            if d not in merged:
                merged[d] = c
    return merged


def _fetch_nav_akshare(code: str) -> Dict[str, float]:
    try:
        import akshare as ak
    except ImportError:
        return {}
    try:
        df = ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势")
    except Exception:
        return {}
    if df is None or df.empty:
        return {}
    out: Dict[str, float] = {}
    cols = list(df.columns)
    date_col, nav_col = cols[0], cols[1]
    for _, row in df.iterrows():
        d = row[date_col]
        key = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
        try:
            out[key] = float(row[nav_col])
        except (TypeError, ValueError):
            continue
    return out


def _fetch_index_daily_pct(symbol: str) -> Dict[str, float]:
    """美股指数日涨跌幅(%)，用于估算东财「最新估值」。"""
    if symbol in _INDEX_RET_CACHE:
        return _INDEX_RET_CACHE[symbol]
    try:
        import akshare as ak
    except ImportError:
        return {}
    try:
        df = ak.index_us_stock_sina(symbol=symbol)
    except Exception:
        return {}
    if df is None or df.empty:
        return {}
    df = df.sort_values("date")
    out: Dict[str, float] = {}
    prev_close: Optional[float] = None
    for _, row in df.iterrows():
        d = row["date"]
        key = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
        try:
            close = float(row["close"])
        except (TypeError, ValueError):
            continue
        if prev_close and prev_close > 0:
            out[key] = (close / prev_close - 1.0) * 100.0
        prev_close = close
    _INDEX_RET_CACHE[symbol] = out
    return out


def fetch_close_em_history(code: str) -> Dict[str, float]:
    """东财口径收盘价（push2his 优先，失败则 AKShare/新浪补全）。"""
    out = _fetch_close_eastmoney(code, limit=3000)
    if len(out) < 100:
        extra = _fetch_close_akshare(code)
        for d, c in extra.items():
            if d not in out:
                out[d] = c
    if len(out) < 100:
        for d, c in fetch_close_history(code).items():
            if d not in out:
                out[d] = c
    return out


def _estimate_ref_on_date(
    day: str,
    nav_dates: List[str],
    navs: Dict[str, float],
    trading_days: List[str],
    idx_ret: Dict[str, float],
) -> Tuple[Optional[float], Optional[float]]:
    """东财最新估值 ≈ T-1 公布净值 × 自净值日以来指数复合涨跌。"""
    nav_t1: Optional[float] = None
    nav_date: Optional[str] = None
    for nd in reversed(nav_dates):
        if nd < day:
            nav_t1 = navs[nd]
            nav_date = nd
            break
    if nav_t1 is None or nav_t1 <= 0 or not nav_date:
        return None, None
    est = nav_t1
    for td in trading_days:
        if td <= nav_date or td > day:
            continue
        r = idx_ret.get(td, 0.0)
        est *= 1.0 + r / 100.0
    return est, nav_t1


def build_em_aligned_history(code: str) -> List[Dict[str, Any]]:
    """
    东财 App 对齐口径（日终）：
      close = 东财收盘价
      ref_estimate = T-1 公布净值 × 指数日涨跌复合（≈ App 最新估值/IOPV）
      premium_em_pct = (close - ref_estimate) / ref_estimate × 100
    """
    closes = fetch_close_em_history(code)
    navs = _fetch_nav_akshare(code)
    if not closes:
        return []
    idx_sym = INDEX_FOR_CODE.get(code, ".IXIC")
    idx_ret = _fetch_index_daily_pct(idx_sym)
    nav_dates = sorted(navs.keys())
    trading_days = sorted(closes.keys())
    rows: List[Dict[str, Any]] = []
    for d in trading_days:
        close = closes[d]
        ref, nav_t1 = _estimate_ref_on_date(d, nav_dates, navs, trading_days, idx_ret)
        if ref is None or ref <= 0 or nav_t1 is None:
            continue
        # LOF：App 用 fundgz 估值，日终回测用 T-1 公布净值作参考（比指数复合更贴近 App）
        if code in LOF_CODES:
            ref = nav_t1
        prem_em = (close - ref) / ref * 100.0
        prem_t1 = (close - nav_t1) / nav_t1 * 100.0
        rows.append(
            {
                "date": d,
                "close": round(close, 4),
                "ref_estimate": round(ref, 4),
                "nav_t1": round(nav_t1, 4),
                "estimate_t1": round(ref, 4),
                "estimate_error_pct": "",
                "premium_em_pct": round(prem_em, 2),
                "premium_t1_pct": round(prem_t1, 2),
                "source": "eastmoney_em",
            }
        )
    return rows


def build_long_history(code: str) -> List[Dict[str, Any]]:
    """
    溢价口径与 HaoETF 一致：
      premium_t1_pct = (当日收盘 - 上一公布净值日净值) / 净值 * 100
    """
    hao_rows = {r["date"]: r for r in fetch_haoetf_history(code)}
    closes = fetch_close_history(code)
    navs = _fetch_nav_akshare(code)
    if not closes:
        return sorted(hao_rows.values(), key=lambda x: x["date"])

    nav_dates = sorted(navs.keys())
    rows: Dict[str, Dict[str, Any]] = dict(hao_rows)

    for d in sorted(closes.keys()):
        close = closes[d]
        nav_t1: Optional[float] = None
        for nd in reversed(nav_dates):
            if nd < d:
                nav_t1 = navs[nd]
                break
        if nav_t1 is None or nav_t1 <= 0:
            continue
        prem = (close - nav_t1) / nav_t1 * 100.0
        if d in rows and rows[d].get("source") == "haoetf":
            continue
        rows[d] = {
            "date": d,
            "close": round(close, 4),
            "nav_t1": round(nav_t1, 4),
            "estimate_t1": None,
            "estimate_error_pct": "",
            "premium_t1_pct": round(prem, 2),
            "source": "calc",
        }

    return sorted(rows.values(), key=lambda x: x["date"])


def save_history_csv(code: str, rows: List[Dict[str, Any]], em_mode: bool = True) -> Path:
    path = _data_dir() / f"{code}.csv"
    if em_mode:
        fields = [
            "date",
            "close",
            "ref_estimate",
            "nav_t1",
            "estimate_t1",
            "estimate_error_pct",
            "premium_em_pct",
            "premium_t1_pct",
            "source",
        ]
    else:
        fields = [
            "date",
            "close",
            "nav_t1",
            "estimate_t1",
            "estimate_error_pct",
            "premium_t1_pct",
            "source",
        ]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def update_all_history(codes: Dict[str, str], em_mode: bool = True) -> Dict[str, Any]:
    optimal = _load_optimal_thresholds()
    summary: Dict[str, Any] = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "premium_mode": "eastmoney_em" if em_mode else "nav_t1",
        "funds": {},
    }
    for code, name in codes.items():
        buy_th, sell_th = _thresholds_for(code, optimal)
        rows = build_em_aligned_history(code) if em_mode else build_long_history(code)
        path = save_history_csv(code, rows, em_mode=em_mode)
        prem_key = "premium_em_pct" if em_mode else "premium_t1_pct"
        prems = [r[prem_key] for r in rows if r.get(prem_key) is not None]
        summary["funds"][code] = {
            "name": name,
            "rows": len(rows),
            "csv": str(path),
            "date_from": rows[0]["date"] if rows else "",
            "date_to": rows[-1]["date"] if rows else "",
            "premium_mean": round(sum(prems) / len(prems), 2) if prems else None,
            "premium_min": round(min(prems), 2) if prems else None,
            "premium_max": round(max(prems), 2) if prems else None,
            "buy_th": buy_th,
            "sell_th": sell_th,
            "days_in_buy_zone": sum(1 for p in prems if p <= buy_th),
            "days_in_sell_zone": sum(1 for p in prems if p >= sell_th),
        }
    meta_path = _data_dir() / "history_meta.json"
    with meta_path.open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def run_alerts(codes: Dict[str, str]) -> List[Dict[str, Any]]:
    optimal = _load_optimal_thresholds()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    results: List[Dict[str, Any]] = []
    print(f"\n=== QDII premium alert  {now} ===")
    print("rule: per-ETF optimal thresholds (from backtest)\n")

    for code, name in codes.items():
        buy_th, sell_th = _thresholds_for(code, optimal)
        price, quote_ts, price_src = fetch_live_price(code)
        prem, prem_src = (None, "")
        if price is not None:
            prem, prem_src = _fetch_premium(code, price)

        item = {
            "code": code,
            "name": name,
            "price": price,
            "price_source": price_src,
            "premium_pct": round(prem, 2) if prem is not None else None,
            "premium_source": prem_src,
            "quote_time": quote_ts,
            "buy_th": buy_th,
            "sell_th": sell_th,
            "signal": _signal_label(prem, buy_th, sell_th),
            "checked_at": now,
        }
        results.append(item)

        tag = _signal_tag(prem, buy_th, sell_th)
        price_s = f"{price:.3f}" if price is not None else "--"
        prem_s = f"{prem:+.2f}%" if prem is not None else "N/A"
        src_s = f" [{prem_src}]" if prem_src else ""
        psrc_s = f" ({price_src})" if price_src else ""
        print(f"{tag} {code} {name}  (buy<={buy_th}%  sell>={sell_th}%)")
        print(f"   price {price_s}{psrc_s}  premium {prem_s}{src_s}  -> {item['signal']}")
        if quote_ts:
            print(f"   quote_time {quote_ts}")
        print()

    alert_path = _data_dir() / "latest_alerts.json"
    with alert_path.open("w", encoding="utf-8") as f:
        json.dump({"checked_at": now, "alerts": results}, f, ensure_ascii=False, indent=2)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="QDII premium alert and history")
    parser.add_argument(
        "--codes",
        type=str,
        default=",".join(DEFAULT_CODES.keys()),
        help="codes comma-separated, default 159941,159660,161128",
    )
    parser.add_argument("--history", action="store_true", help="fetch and save daily premium history")
    parser.add_argument(
        "--nav-t1-history",
        action="store_true",
        help="legacy T-1 NAV premium history (default: eastmoney em aligned)",
    )
    parser.add_argument("--watch", type=int, default=0, metavar="SEC", help="poll interval seconds")
    args = parser.parse_args()

    codes = {c.strip(): DEFAULT_CODES.get(c.strip(), c.strip()) for c in args.codes.split(",") if c.strip()}

    if args.history:
        mode = "nav_t1" if args.nav_t1_history else "eastmoney_em"
        print(f"fetching history (mode={mode}: EM close + index-adjusted estimate)...")
        summary = update_all_history(codes, em_mode=not args.nav_t1_history)
        for code, info in summary["funds"].items():
            print(
                f"  {code} {info['name']}: {info['rows']} rows "
                f"({info['date_from']} ~ {info['date_to']})"
            )
            print(f"      -> {info['csv']}")
            if info["premium_mean"] is not None:
                print(
                    f"      mean {info['premium_mean']}%  "
                    f"range [{info['premium_min']}%, {info['premium_max']}%]  "
                    f"buy<={info['buy_th']}%: {info['days_in_buy_zone']}d  "
                    f"sell>={info['sell_th']}%: {info['days_in_sell_zone']}d"
                )
        print(f"\nmeta -> {_data_dir() / 'history_meta.json'}")
        if args.watch <= 0:
            run_alerts(codes)
            return

    if args.watch > 0:
        while True:
            run_alerts(codes)
            time.sleep(args.watch)
    else:
        run_alerts(codes)


if __name__ == "__main__":
    main()
