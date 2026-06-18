# -*- coding: utf-8 -*-
"""溢价策略回测：基于 qdii_premium/*.csv 寻找最佳买卖阈值。"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DATA_DIR = Path(__file__).resolve().parent / "data" / "qdii_premium"
CODES = ["159941", "159660", "161128"]
BATCH_CODES = [
    "513870", "513390", "513110", "159501", "159660", "159941", "161128",
    "159509", "513100", "513500", "159612", "159655", "161125",
]
NAMES = {
    "513870": "纳指ETF富国",
    "513390": "纳指100ETF",
    "513110": "纳斯达克100ETF",
    "159501": "嘉实纳斯达克",
    "159509": "纳指科技ETF",
    "159660": "汇添富纳指100",
    "159941": "广发纳指100",
    "161128": "标普科技LOF",
    "513100": "纳指ETF",
    "513500": "标普500ETF",
    "159612": "国泰标普500",
    "159655": "华夏标普500",
    "161125": "标普500LOF",
}

# 用户历史策略
USER_BUY = 2.0
USER_SELL = 10.0


@dataclass
class Row:
    date: str
    close: float
    premium: float


@dataclass
class Trade:
    buy_date: str
    sell_date: str
    buy_price: float
    sell_price: float
    buy_prem: float
    sell_prem: float
    hold_days: int
    ret_pct: float


def load_rows(code: str) -> List[Row]:
    path = DATA_DIR / f"{code}.csv"
    rows: List[Row] = []
    with path.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            try:
                prem_raw = r.get("premium_em_pct") or r.get("premium_t1_pct")
                if prem_raw in (None, ""):
                    continue
                rows.append(
                    Row(
                        date=r["date"],
                        close=float(r["close"]),
                        premium=float(prem_raw),
                    )
                )
            except (KeyError, ValueError):
                continue
    return rows


def backtest(
    rows: List[Row],
    buy_th: float,
    sell_th: float,
    start_idx: int = 0,
    min_profit_pct: float = 0.0,
) -> Tuple[List[Trade], float, float]:
    """
    溢价策略：溢价<=buy_th 买入，>=sell_th 卖出。
    min_profit_pct>0 时：溢价达卖线但浮盈不足则继续持仓，避免亏损卖出。
    返回 (交易列表, 策略总收益%, 买入持有收益%)
    """
    if len(rows) < 2:
        return [], 0.0, 0.0

    trades: List[Trade] = []
    holding = False
    buy_i = -1
    equity = 1.0  # 复利

    for i in range(start_idx, len(rows)):
        p = rows[i].premium
        if not holding and p <= buy_th:
            holding = True
            buy_i = i
        elif holding and p >= sell_th:
            b, s = rows[buy_i], rows[i]
            ret = (s.close / b.close - 1) * 100
            if ret < min_profit_pct:
                continue
            trades.append(
                Trade(
                    buy_date=b.date,
                    sell_date=s.date,
                    buy_price=b.close,
                    sell_price=s.close,
                    buy_prem=b.premium,
                    sell_prem=s.premium,
                    hold_days=i - buy_i,
                    ret_pct=ret,
                )
            )
            equity *= s.close / b.close
            holding = False
            buy_i = -1

    # 未平仓：按最后收盘价计入
    if holding and buy_i >= 0:
        b, s = rows[buy_i], rows[-1]
        ret = (s.close / b.close - 1) * 100
        trades.append(
            Trade(
                buy_date=b.date,
                sell_date=s.date + " (持仓中)",
                buy_price=b.close,
                sell_price=s.close,
                buy_prem=b.premium,
                sell_prem=s.premium,
                hold_days=len(rows) - 1 - buy_i,
                ret_pct=ret,
            )
        )
        equity *= s.close / b.close

    bh_ret = (rows[-1].close / rows[start_idx].close - 1) * 100
    strat_ret = (equity - 1) * 100
    return trades, strat_ret, bh_ret


def grid_search(
    rows: List[Row],
    start_idx: int = 0,
    fee_pct: float = 0.0,
    min_trades: int = 1,
    min_profit_pct: float = 0.0,
    exclude_overfit: bool = False,
) -> List[dict]:
    """细网格搜索；fee_pct 为每笔买卖单边费率(%)。"""
    results = []
    buy_range = [round(x * 0.25, 2) for x in range(0, 49)]  # 0 ~ 12%
    sell_range = [round(x * 0.25, 2) for x in range(12, 100)]  # 3 ~ 24.75%
    sample = rows[start_idx:]

    for buy_th in buy_range:
        for sell_th in sell_range:
            if sell_th < buy_th + 1.5:
                continue
            if exclude_overfit and is_overfit(sample, buy_th, sell_th, 1)[0]:
                continue
            trades, strat_ret, bh_ret = backtest(
                rows, buy_th, sell_th, start_idx, min_profit_pct=min_profit_pct
            )
            if len(trades) < min_trades:
                continue
            # 扣除往返手续费
            net_ret = strat_ret
            if fee_pct > 0:
                factor = 1.0
                for _ in trades:
                    factor *= (1 - fee_pct / 100) ** 2
                net_ret = (factor * (1 + strat_ret / 100) - 1) * 100

            wins = sum(1 for t in trades if t.ret_pct > 0)
            avg_hold = sum(t.hold_days for t in trades) / len(trades)
            avg_ret = sum(t.ret_pct for t in trades) / len(trades)
            results.append(
                {
                    "buy_th": buy_th,
                    "sell_th": sell_th,
                    "trades": len(trades),
                    "win_rate": round(wins / len(trades) * 100, 1),
                    "avg_hold_days": round(avg_hold, 1),
                    "avg_trade_ret": round(avg_ret, 2),
                    "strat_ret": round(net_ret, 2),
                    "strat_ret_gross": round(strat_ret, 2),
                    "bh_ret": round(bh_ret, 2),
                    "excess": round(net_ret - bh_ret, 2),
                }
            )
    results.sort(key=lambda x: x["strat_ret"], reverse=True)
    return results


# 过拟合过滤：排除「高价买入 / 卖不出 / 几乎天天可买」的参数
OVERFIT_MAX_BUY_TH = 3.0          # 买入线上限(%)；高于此需额外满足 buy_zone 约束
OVERFIT_MAX_BUY_ZONE_PCT = 65.0    # 买入区天数占比上限(%)
OVERFIT_HARD_BUY_ZONE_PCT = 80.0   # 超过此占比直接判过拟合
OVERFIT_HARD_BUY_TH = 5.0          # 买入线硬上限(%)
OVERFIT_MIN_SELL_ZONE_PCT = 3.0    # 卖出区天数占比下限(%)；样本≥500日时启用
OVERFIT_HIGH_SELL_TH = 12.0        # 卖线过高且极少触发时判过拟合
OVERFIT_EXTREME_SELL_TH = 15.0     # 卖线硬上限(%)

# 东财 App 口径回测：卖线过低会导致「App 显示 10% 却要按 3% 卖」的错位
EM_MIN_SELL_ETF = 7.0
EM_MIN_SELL_LOF = 2.5


def _csv_uses_em_premium(code: str) -> bool:
    path = DATA_DIR / f"{code}.csv"
    if not path.is_file():
        return False
    try:
        with path.open(encoding="utf-8-sig") as f:
            row = next(csv.DictReader(f), None)
        return bool(row and row.get("premium_em_pct") not in (None, ""))
    except Exception:
        return False


def _em_min_sell_th(code: str) -> float:
    if code in ("161125", "161128"):
        return EM_MIN_SELL_LOF
    return EM_MIN_SELL_ETF


def is_em_impractical(code: str, sell_th: float) -> Tuple[bool, str]:
    if not _csv_uses_em_premium(code):
        return False, ""
    floor = _em_min_sell_th(code)
    if sell_th < floor:
        return True, f"sell_th<{floor}% (东财口径卖线过低)"
    return False, ""


def premium_zone_stats(rows: List[Row], buy_th: float, sell_th: float) -> dict:
    prems = [r.premium for r in rows]
    n = len(prems) or 1
    return {
        "buy_zone_pct": round(sum(1 for p in prems if p <= buy_th) / n * 100, 1),
        "sell_zone_pct": round(sum(1 for p in prems if p >= sell_th) / n * 100, 1),
    }


def is_overfit(
    rows: List[Row],
    buy_th: float,
    sell_th: float,
    trades: int = 0,
) -> Tuple[bool, str]:
    """
    判定网格参数是否过拟合（不可实盘照抄）。
    典型过拟合：买入线很宽(如12%)导致溢价5%仍叫买；卖线很高(如15%)几乎卖不出。
    """
    zones = premium_zone_stats(rows, buy_th, sell_th)
    buy_z = zones["buy_zone_pct"]
    sell_z = zones["sell_zone_pct"]
    reasons: List[str] = []

    if buy_th >= OVERFIT_HARD_BUY_TH:
        reasons.append(f"buy_th>={OVERFIT_HARD_BUY_TH}%")
    if buy_z >= OVERFIT_HARD_BUY_ZONE_PCT:
        reasons.append(f"buy_zone>={OVERFIT_HARD_BUY_ZONE_PCT}%")
    if buy_th > OVERFIT_MAX_BUY_TH and buy_z > OVERFIT_MAX_BUY_ZONE_PCT:
        reasons.append(f"buy_th>{OVERFIT_MAX_BUY_TH}%且buy_zone>{OVERFIT_MAX_BUY_ZONE_PCT}%")
    if sell_th >= OVERFIT_EXTREME_SELL_TH:
        reasons.append(f"sell_th>={OVERFIT_EXTREME_SELL_TH}%")
    if sell_th >= OVERFIT_HIGH_SELL_TH and sell_z < OVERFIT_MIN_SELL_ZONE_PCT:
        reasons.append(f"sell_th>={OVERFIT_HIGH_SELL_TH}%且sell_zone<{OVERFIT_MIN_SELL_ZONE_PCT}%")
    if len(rows) >= 500 and sell_z < 2.0 and sell_th >= 10.0:
        reasons.append("长样本卖线≥10%但卖出区<2%")

    return bool(reasons), "; ".join(reasons)


def _attach_trade_details(
    rows: List[Row], item: dict, start_idx: int = 0, min_profit_pct: float = 0.0
) -> dict:
    trades, _, bh = backtest(
        rows, item["buy_th"], item["sell_th"], start_idx, min_profit_pct=min_profit_pct
    )
    item = dict(item)
    item["trade_details"] = [
        {
            "buy": t.buy_date,
            "sell": t.sell_date,
            "buy_prem": t.buy_prem,
            "sell_prem": t.sell_prem,
            "ret_pct": round(t.ret_pct, 2),
            "days": t.hold_days,
        }
        for t in trades
    ]
    item["bh_ret"] = round(bh, 2)
    return item


def _enrich_strategy(
    rows: List[Row],
    item: dict,
    start_idx: int = 0,
    min_profit_pct: float = 0.0,
) -> dict:
    item = _attach_trade_details(rows, item, start_idx, min_profit_pct)
    sample = rows[start_idx:]
    zones = premium_zone_stats(sample, item["buy_th"], item["sell_th"])
    overfit, reason = is_overfit(sample, item["buy_th"], item["sell_th"], item["trades"])
    item["buy_zone_pct"] = zones["buy_zone_pct"]
    item["sell_zone_pct"] = zones["sell_zone_pct"]
    item["overfit"] = overfit
    item["overfit_reason"] = reason
    item["min_profit_pct"] = min_profit_pct
    item["loss_trades"] = sum(1 for t in item.get("trade_details", []) if t["ret_pct"] <= 0)
    return item


def find_best_profit_guard(
    rows: List[Row],
    start_idx: int = 0,
    min_profit_pct: float = 0.2,
    code: str = "",
) -> Optional[dict]:
    """
    盈利才卖 + 排除过拟合：溢价达卖线时若浮盈 < min_profit_pct 则继续持仓。
    min_profit_pct 默认 0.2% 约覆盖往返手续费。
    """
    grid = grid_search(
        rows,
        start_idx,
        fee_pct=0.1,
        min_trades=1,
        min_profit_pct=min_profit_pct,
        exclude_overfit=True,
    )
    if not grid:
        return None
    pool = [
        g for g in grid
        if g["trades"] >= 2 and not is_em_impractical(code, g["sell_th"])[0]
    ] or [g for g in grid if not is_em_impractical(code, g["sell_th"])[0]] or grid
    # 优先：无亏损卖出；其次总收益
    zero_loss = [g for g in pool if g["win_rate"] >= 100.0]
    pick_from = zero_loss if zero_loss else pool
    best = max(pick_from, key=lambda x: (x["strat_ret"], x["win_rate"], -x["trades"]))
    best = _enrich_strategy(rows, best, start_idx, min_profit_pct)
    return best


def compare_strategies(code: str, min_profit_pct: float = 0.2) -> dict:
    """对比：原可实盘策略 vs 盈利才卖策略。"""
    rows = load_rows(code)
    name = NAMES.get(code, code)
    if not rows:
        return {"code": code, "error": "no data"}
    _, old = find_best_raw_and_practical(rows, 0, code)
    new = find_best_profit_guard(rows, 0, min_profit_pct, code)
    return {
        "code": code,
        "name": name,
        "period": f"{rows[0].date} ~ {rows[-1].date}",
        "min_profit_pct": min_profit_pct,
        "legacy": old,
        "profit_guard": new,
    }


def find_best_strategy(
    rows: List[Row],
    start_idx: int = 0,
    min_trades: int = 1,
    practical_only: bool = False,
) -> Optional[dict]:
    """按策略总收益最大化选最优阈值；practical_only 时排除过拟合参数。"""
    grid = grid_search(rows, start_idx, fee_pct=0.1, min_trades=min_trades)
    if not grid:
        return None
    sample = rows[start_idx:]
    pool = [g for g in grid if g["trades"] >= min_trades] or grid
    if practical_only:
        filtered = []
        for g in pool:
            bad, _ = is_overfit(sample, g["buy_th"], g["sell_th"], g["trades"])
            if not bad:
                filtered.append(g)
        pool = filtered or pool
    best = max(pool, key=lambda x: x["strat_ret"])
    return _enrich_strategy(rows, best, start_idx)


def find_best_raw_and_practical(
    rows: List[Row], start_idx: int = 0, code: str = ""
) -> Tuple[Optional[dict], Optional[dict]]:
    """返回 (全样本收益最大, 排除过拟合后的最优)。"""
    grid = grid_search(rows, start_idx, fee_pct=0.1, min_trades=1)
    if not grid:
        return None, None
    sample = rows[start_idx:]
    raw = max(grid, key=lambda x: x["strat_ret"])
    raw = _enrich_strategy(rows, raw, start_idx)
    practical_pool = [
        g for g in grid
        if not is_overfit(sample, g["buy_th"], g["sell_th"], g["trades"])[0]
        and not is_em_impractical(code, g["sell_th"])[0]
    ]
    practical = None
    if practical_pool:
        practical = _enrich_strategy(
            rows, max(practical_pool, key=lambda x: x["strat_ret"]), start_idx
        )
    return raw, practical


def find_trade_frequency_analysis(rows: List[Row], start_idx: int = 0) -> dict:
    """
    笔数 vs 收益：在「至少 N 笔」约束下找收益最高的策略；
    并给出各笔数档位的收益前沿。
    """
    grid = grid_search(rows, start_idx, fee_pct=0.1, min_trades=1)
    if not grid:
        return {}

    _, _, bh_ret = backtest(rows, USER_BUY, USER_SELL, start_idx)
    bh_ret = round(bh_ret, 2)

    max_ret = max(grid, key=lambda x: x["strat_ret"])
    max_ret = _attach_trade_details(rows, max_ret, start_idx)

    # 各 min_trades 档位下的最优（放宽买入/收紧卖出 → 笔数增加）
    min_trade_levels = [3, 5, 8, 10, 12, 15, 20]
    by_min_trades: List[dict] = []
    for n in min_trade_levels:
        cands = [g for g in grid if g["trades"] >= n]
        if not cands:
            continue
        best_n = max(cands, key=lambda x: x["strat_ret"])
        entry = _attach_trade_details(rows, best_n, start_idx)
        entry["min_trades_req"] = n
        by_min_trades.append(entry)

    # 按实际笔数分桶：每个笔数取该笔数下收益最高的参数组合
    trade_buckets: Dict[int, dict] = {}
    for g in grid:
        tc = g["trades"]
        if tc not in trade_buckets or g["strat_ret"] > trade_buckets[tc]["strat_ret"]:
            trade_buckets[tc] = g

    frontier = sorted(
        [_attach_trade_details(rows, v, start_idx) for v in trade_buckets.values()],
        key=lambda x: x["trades"],
    )

    # 收益不低于 max_ret*90% 的策略中，笔数最多的（高频高收候选）
    floor = max_ret["strat_ret"] * 0.9
    high_freq_good = [g for g in grid if g["strat_ret"] >= floor]
    most_trades_near_best: Optional[dict] = None
    if high_freq_good:
        pick = max(high_freq_good, key=lambda x: (x["trades"], x["strat_ret"]))
        most_trades_near_best = _attach_trade_details(rows, pick, start_idx)

    return {
        "hold_return_pct": bh_ret,
        "max_return_strategy": max_ret,
        "best_with_min_trades": by_min_trades,
        "most_trades_near_90pct_max": most_trades_near_best,
        "frontier_by_trade_count": frontier,
    }


def premium_expansion_analysis(rows: List[Row]) -> dict:
    """买入低溢价后，溢价扩张与价格收益的关系。"""
    buy_signals = [i for i, r in enumerate(rows) if r.premium <= USER_BUY]
    expansions_20d = []
    price_rets_20d = []
    for i in buy_signals:
        if i + 20 >= len(rows):
            continue
        prem_chg = rows[i + 20].premium - rows[i].premium
        price_chg = (rows[i + 20].close / rows[i].close - 1) * 100
        expansions_20d.append(prem_chg)
        price_rets_20d.append(price_chg)

    if not expansions_20d:
        return {}
    return {
        "signals_le_2pct": len(buy_signals),
        "avg_premium_chg_20d": round(sum(expansions_20d) / len(expansions_20d), 2),
        "avg_price_ret_20d": round(sum(price_rets_20d) / len(price_rets_20d), 2),
        "prem_expand_positive_pct": round(
            sum(1 for x in expansions_20d if x > 0) / len(expansions_20d) * 100, 1
        ),
    }


def analyze_code(code: str, recent_years: int = 3) -> dict:
    rows = load_rows(code)
    if not rows:
        return {"code": code, "error": "no data"}

    cutoff_year = int(rows[-1].date[:4]) - recent_years
    start_idx = next((i for i, r in enumerate(rows) if int(r.date[:4]) >= cutoff_year), 0)

    user_trades, user_strat, user_bh = backtest(rows, USER_BUY, USER_SELL, start_idx)
    full_trades, full_strat, full_bh = backtest(rows, USER_BUY, USER_SELL, 0)
    exp = premium_expansion_analysis(rows)

    best_raw, best_practical = find_best_raw_and_practical(rows, 0, code)
    _, best_recent_practical = find_best_raw_and_practical(rows, start_idx, code)
    best_recent = find_best_strategy(rows, start_idx, practical_only=False)
    grid_full_top10 = grid_search(rows, 0, fee_pct=0.1)[:10]
    freq_full = find_trade_frequency_analysis(rows, 0)
    freq_recent = find_trade_frequency_analysis(rows, start_idx)

    return {
        "code": code,
        "name": NAMES.get(code, code),
        "total_days": len(rows),
        "period": f"{rows[0].date} ~ {rows[-1].date}",
        "recent_period": f"{rows[start_idx].date} ~ {rows[-1].date}",
        "premium_stats": {
            "mean": round(sum(r.premium for r in rows) / len(rows), 2),
            "min": round(min(r.premium for r in rows), 2),
            "max": round(max(r.premium for r in rows), 2),
            "pct_le_2": round(sum(1 for r in rows if r.premium <= 2) / len(rows) * 100, 1),
            "pct_ge_8": round(sum(1 for r in rows if r.premium >= 8) / len(rows) * 100, 1),
            "pct_ge_10": round(sum(1 for r in rows if r.premium >= 10) / len(rows) * 100, 1),
        },
        "user_strategy_2_10_recent": _pack_result(user_trades, user_strat, user_bh),
        "user_strategy_2_10_full": _pack_result(full_trades, full_strat, full_bh),
        "best_max_return_full": best_raw,
        "best_practical_full": best_practical,
        "best_max_return_recent_3y": best_recent,
        "best_practical_recent_3y": best_recent_practical,
        "trade_frequency_full": freq_full,
        "trade_frequency_recent_3y": freq_recent,
        "top10_full_by_return": grid_full_top10,
        "expansion_analysis": exp,
    }


def _pack_result(trades: List[Trade], strat_ret: float, bh_ret: float) -> dict:
    if not trades:
        return {"trades": 0, "strat_ret": 0, "bh_ret": round(bh_ret, 2), "excess": 0}
    wins = sum(1 for t in trades if t.ret_pct > 0)
    return {
        "trades": len(trades),
        "win_rate": round(wins / len(trades) * 100, 1),
        "avg_hold_days": round(sum(t.hold_days for t in trades) / len(trades), 1),
        "avg_trade_ret": round(sum(t.ret_pct for t in trades) / len(trades), 2),
        "strat_ret": round(strat_ret, 2),
        "bh_ret": round(bh_ret, 2),
        "excess": round(strat_ret - bh_ret, 2),
        "last_trades": [
            {
                "buy": t.buy_date,
                "sell": t.sell_date,
                "buy_prem": t.buy_prem,
                "sell_prem": t.sell_prem,
                "ret_pct": round(t.ret_pct, 2),
                "days": t.hold_days,
            }
            for t in trades[-5:]
        ],
    }


def _pack_summary(code: str, name: str, rows: List[Row], best: Optional[dict]) -> dict:
    if not best:
        return {"code": code, "name": name, "error": "no practical strategy", "rows": len(rows)}
    trades_raw, _, _ = backtest(
        rows,
        best["buy_th"],
        best["sell_th"],
        0,
        min_profit_pct=best.get("min_profit_pct", 0.0),
    )
    completed = sum(1 for t in trades_raw if "持仓中" not in t.sell_date)
    return {
        "code": code,
        "name": name,
        "period": f"{rows[0].date} ~ {rows[-1].date}",
        "rows": len(rows),
        "buy_th": best["buy_th"],
        "sell_th": best["sell_th"],
        "buy_zone_pct": best.get("buy_zone_pct"),
        "sell_zone_pct": best.get("sell_zone_pct"),
        "strat_ret": best["strat_ret"],
        "bh_ret": best["bh_ret"],
        "excess": best["excess"],
        "trades": best["trades"],
        "completed_trades": completed,
        "open_positions": best["trades"] - completed,
        "win_rate": best["win_rate"],
        "avg_hold_days": best["avg_hold_days"],
        "overfit": best.get("overfit", False),
        "overfit_reason": best.get("overfit_reason", ""),
    }


def summarize_code(code: str) -> dict:
    """单标的：排除过拟合后的最优溢价策略摘要。"""
    rows = load_rows(code)
    name = NAMES.get(code, code)
    if not rows:
        return {"code": code, "name": name, "error": "no data", "rows": 0}
    if len(rows) < 30:
        return {"code": code, "name": name, "error": "insufficient data", "rows": len(rows)}

    raw, practical = find_best_raw_and_practical(rows, 0, code)
    best = practical or raw
    out = _pack_summary(code, name, rows, best)
    if raw and practical and raw["buy_th"] != practical["buy_th"]:
        out["raw_overfit"] = {
            "buy_th": raw["buy_th"],
            "sell_th": raw["sell_th"],
            "strat_ret": raw["strat_ret"],
            "overfit_reason": raw.get("overfit_reason", ""),
        }
    elif raw and raw.get("overfit"):
        out["raw_overfit"] = {
            "buy_th": raw["buy_th"],
            "sell_th": raw["sell_th"],
            "strat_ret": raw["strat_ret"],
            "overfit_reason": raw.get("overfit_reason", ""),
        }
    return out


def summarize_profit_guard(code: str, min_profit_pct: float = 0.2) -> dict:
    rows = load_rows(code)
    name = NAMES.get(code, code)
    if not rows:
        return {"code": code, "name": name, "error": "no data", "rows": 0}
    if len(rows) < 30:
        return {"code": code, "name": name, "error": "insufficient data", "rows": len(rows)}

    legacy = find_best_raw_and_practical(rows, 0, code)[1]
    best = find_best_profit_guard(rows, 0, min_profit_pct, code)
    if not best:
        return {"code": code, "name": name, "error": "no profit-guard strategy", "rows": len(rows)}

    out = _pack_summary(code, name, rows, best)
    out["strategy_mode"] = "profit_guard"
    out["min_profit_pct"] = min_profit_pct
    out["loss_trades"] = best.get("loss_trades", 0)
    if legacy:
        out["legacy_practical"] = {
            "buy_th": legacy["buy_th"],
            "sell_th": legacy["sell_th"],
            "strat_ret": legacy["strat_ret"],
            "win_rate": legacy["win_rate"],
            "trades": legacy["trades"],
            "loss_trades": legacy.get("loss_trades", sum(
                1 for t in legacy.get("trade_details", []) if t["ret_pct"] <= 0
            )),
        }
    return out


def run_profit_guard_batch(codes: List[str], min_profit_pct: float = 0.2) -> List[dict]:
    return [summarize_profit_guard(c, min_profit_pct) for c in codes]


def print_profit_guard_table(results: List[dict], min_profit_pct: float) -> None:
    print("=" * 110)
    print(
        f"PROFIT-GUARD STRATEGY (sell only if gross profit >= {min_profit_pct}%, exclude overfit, fee 0.1%/side)"
    )
    print("=" * 110)
    hdr = (
        f"{'代码':<8}{'名称':<14}{'买<=':>6}{'卖>=':>6}"
        f"{'策略收益':>9}{'持有':>8}{'超额':>8}{'笔':>4}{'亏笔':>4}{'胜率':>6}{'均持':>7}  原策略收益"
    )
    print(hdr)
    print("-" * 110)
    ok = sorted([r for r in results if "error" not in r], key=lambda x: x["strat_ret"], reverse=True)
    for r in ok:
        leg = (r.get("legacy_practical") or {}).get("strat_ret", 0)
        print(
            f"{r['code']:<8}{r['name']:<14}"
            f"{r['buy_th']:>5.2f}%{r['sell_th']:>5.2f}%"
            f"{r['strat_ret']:>8.1f}%{r['bh_ret']:>7.1f}%"
            f"{r['excess']:>+7.1f}%"
            f"{r['trades']:>4}{r.get('loss_trades', 0):>4}"
            f"{r['win_rate']:>5.1f}%{r['avg_hold_days']:>6.1f}d"
            f"  {leg:>7.1f}%"
        )


def export_profit_guard_summary(results: List[dict], min_profit_pct: float) -> Path:
    path = DATA_DIR / "batch_profit_guard_summary.json"
    with path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                "strategy_mode": "profit_guard",
                "min_profit_pct": min_profit_pct,
                "fee_assumption_pct_per_side": 0.1,
                "exclude_overfit": True,
                "funds": {r["code"]: r for r in results if "error" not in r},
                "errors": {r["code"]: r for r in results if "error" in r},
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    return path


def run_batch(codes: List[str]) -> List[dict]:
    return [summarize_code(c) for c in codes]


def print_batch_table(results: List[dict]) -> None:
    print("=" * 105)
    print("QDII/ETF 溢价策略批量回测 (排除过拟合 | 机械执行 | 单边手续费 0.1%)")
    print("=" * 105)
    hdr = (
        f"{'代码':<8}{'名称':<14}{'买<=':>6}{'卖>=':>6}"
        f"{'策略收益':>9}{'持有收益':>9}{'超额':>8}{'笔数':>5}{'均持天':>7}{'胜率':>6}  区间"
    )
    print(hdr)
    print("-" * 105)
    ok = [r for r in results if "error" not in r]
    ok.sort(key=lambda x: x["strat_ret"], reverse=True)
    for r in ok:
        print(
            f"{r['code']:<8}{r['name']:<14}"
            f"{r['buy_th']:>5.2f}%{r['sell_th']:>5.2f}%"
            f"{r['strat_ret']:>8.1f}%{r['bh_ret']:>8.1f}%"
            f"{r['excess']:>+7.1f}%"
            f"{r['trades']:>5}{r['avg_hold_days']:>7.1f}{r['win_rate']:>5.1f}%"
            f"  {r['period']}"
        )
    excluded = [r for r in ok if r.get("raw_overfit")]
    if excluded:
        print("-" * 105)
        print("已排除的过拟合参数 (仅供参考，不可实盘):")
        for r in excluded:
            raw = r["raw_overfit"]
            print(
                f"  {r['code']} raw buy<={raw['buy_th']}% sell>={raw['sell_th']}% "
                f"ret={raw['strat_ret']}% | {raw['overfit_reason']}"
            )
    errs = [r for r in results if "error" in r]
    if errs:
        print("-" * 100)
        print("数据不足/失败:")
        for r in errs:
            print(f"  {r['code']} {r.get('name','')}: {r['error']} (rows={r.get('rows',0)})")


def export_batch_summary(results: List[dict]) -> Path:
    path = DATA_DIR / "batch_optimal_summary.json"
    excluded = {
        r["code"]: r["raw_overfit"]
        for r in results
        if "error" not in r and r.get("raw_overfit")
    }
    with path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                "fee_assumption_pct_per_side": 0.1,
                "optimized_for": "eastmoney_em_aligned_excluding_overfit",
                "overfit_rules": {
                    "max_buy_th_pct": OVERFIT_MAX_BUY_TH,
                    "max_buy_zone_pct": OVERFIT_MAX_BUY_ZONE_PCT,
                    "hard_buy_zone_pct": OVERFIT_HARD_BUY_ZONE_PCT,
                    "hard_buy_th_pct": OVERFIT_HARD_BUY_TH,
                    "extreme_sell_th_pct": OVERFIT_EXTREME_SELL_TH,
                },
                "funds": {r["code"]: r for r in results if "error" not in r},
                "excluded_overfit": excluded,
                "errors": {r["code"]: r for r in results if "error" in r},
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    return path


def export_optimal_thresholds(all_results: List[dict]) -> Path:
    """写出各 ETF 可实盘阈值（排除过拟合），供 qdii_premium_watch 读取。"""
    optimal: Dict[str, dict] = {}
    for r in all_results:
        if "error" in r:
            continue
        b = r.get("best_practical_full") or r.get("best_max_return_full")
        if not b or b.get("overfit"):
            continue
        optimal[r["code"]] = {
            "name": r["name"],
            "buy_th": b["buy_th"],
            "sell_th": b["sell_th"],
            "strat_ret_full": b["strat_ret"],
            "bh_ret_full": b["bh_ret"],
            "excess_full": b["excess"],
            "trades": b["trades"],
            "win_rate": b["win_rate"],
            "avg_hold_days": b["avg_hold_days"],
            "buy_zone_pct": b.get("buy_zone_pct"),
            "sell_zone_pct": b.get("sell_zone_pct"),
            "period": r["period"],
        }
    path = DATA_DIR / "optimal_thresholds.json"
    with path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "optimized_for": "eastmoney_em_aligned_excluding_overfit",
                "fee_assumption_pct_per_side": 0.1,
                "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                "funds": optimal,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    return path


def _fmt_strategy(label: str, s: Optional[dict], hold: float) -> None:
    if not s:
        return
    print(
        f"  {label}: buy<={s['buy_th']}% sell>={s['sell_th']}%  "
        f"策略总收益 {s['strat_ret']}%  持有收益 {hold}%  超额 {s['excess']}%  "
        f"笔数 {s['trades']}  胜率 {s['win_rate']}%  均持 {s['avg_hold_days']}d"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="QDII premium strategy backtest")
    parser.add_argument(
        "--codes",
        type=str,
        default="",
        help="comma-separated codes; default uses built-in list",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="batch mode: compact table for multiple codes",
    )
    parser.add_argument("--fetch-history", action="store_true", help="fetch CSV history before backtest")
    parser.add_argument(
        "--nav-t1-history",
        action="store_true",
        help="use legacy T-1 NAV premium when fetching history (default: eastmoney em aligned)",
    )
    parser.add_argument(
        "--profit-guard",
        action="store_true",
        help="optimize with profit-only sell (skip sell if below min profit)",
    )
    parser.add_argument(
        "--min-profit",
        type=float,
        default=0.2,
        help="min gross profit %% to allow sell when premium hits sell line (default 0.2)",
    )
    args = parser.parse_args()

    codes = [c.strip() for c in args.codes.split(",") if c.strip()] if args.codes else (
        BATCH_CODES if args.batch else CODES
    )

    if args.fetch_history:
        import sys
        tool_dir = Path(__file__).resolve().parent
        if str(tool_dir) not in sys.path:
            sys.path.insert(0, str(tool_dir))
        from qdii_premium_watch import update_all_history

        code_map = {c: NAMES.get(c, c) for c in codes}
        print("fetching premium history for", ", ".join(codes))
        update_all_history(code_map, em_mode=not args.nav_t1_history)

    if args.profit_guard:
        results = run_profit_guard_batch(codes, args.min_profit)
        print_profit_guard_table(results, args.min_profit)
        out = export_profit_guard_summary(results, args.min_profit)
        pg_path = DATA_DIR / "profit_guard_thresholds.json"
        funds = {
            r["code"]: {
                "name": r["name"],
                "buy_th": r["buy_th"],
                "sell_th": r["sell_th"],
                "min_profit_pct": args.min_profit,
                "strat_ret_full": r["strat_ret"],
                "win_rate": r["win_rate"],
                "trades": r["trades"],
                "loss_trades": r.get("loss_trades", 0),
                "period": r["period"],
            }
            for r in results
            if "error" not in r
        }
        with pg_path.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "strategy_mode": "profit_guard",
                    "min_profit_pct": args.min_profit,
                    "fee_assumption_pct_per_side": 0.1,
                    "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                    "funds": funds,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        print(f"\nsummary -> {out}")
        print(f"thresholds -> {pg_path}")
        # 161125 detail
        for r in results:
            if r.get("code") == "161125" and "error" not in r:
                cmp = compare_strategies("161125", args.min_profit)
                pg = cmp.get("profit_guard") or {}
                print("\n--- 161125 trade details (profit-guard) ---")
                for i, t in enumerate(pg.get("trade_details", []), 1):
                    tag = "WIN" if t["ret_pct"] > 0 else ("OPEN" if "持仓" in t["sell"] else "LOSS")
                    print(
                        f"  {i}. {tag} {t['buy']}->{t['sell']} "
                        f"prem {t['buy_prem']:.2f}->{t['sell_prem']:.2f}% "
                        f"{t['days']}d {t['ret_pct']:+.2f}%"
                    )
        return

    if args.batch:
        results = run_batch(codes)
        print_batch_table(results)
        out = export_batch_summary(results)
        # 同步可实盘阈值供 watch 使用
        opt_path = DATA_DIR / "optimal_thresholds.json"
        funds = {
            r["code"]: {
                "name": r["name"],
                "buy_th": r["buy_th"],
                "sell_th": r["sell_th"],
                "strat_ret_full": r["strat_ret"],
                "bh_ret_full": r["bh_ret"],
                "excess_full": r["excess"],
                "trades": r["trades"],
                "win_rate": r["win_rate"],
                "avg_hold_days": r["avg_hold_days"],
                "buy_zone_pct": r.get("buy_zone_pct"),
                "sell_zone_pct": r.get("sell_zone_pct"),
                "period": r["period"],
            }
            for r in results
            if "error" not in r
        }
        with opt_path.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "optimized_for": "eastmoney_em_aligned_excluding_overfit",
                    "fee_assumption_pct_per_side": 0.1,
                    "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                    "funds": funds,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        print(f"\nsummary -> {out}")
        print(f"thresholds -> {opt_path}")
        return

    all_results = [analyze_code(c) for c in codes]
    out_path = DATA_DIR / "strategy_backtest.json"
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(all_results, f, ensure_ascii=False, indent=2)
    opt_path = export_optimal_thresholds(all_results)

    print("=" * 72)
    print("PREMIUM STRATEGY: 持有收益 vs 策略总收益 (fee 0.1%/side)")
    print("=" * 72)
    for r in all_results:
        if "error" in r:
            print(r["code"], r["error"])
            continue
        ff = r.get("trade_frequency_full") or {}
        fr = r.get("trade_frequency_recent_3y") or {}
        hold_full = ff.get("hold_return_pct", 0)
        hold_recent = fr.get("hold_return_pct", 0)

        print(f"\n{'='*72}")
        print(f"【{r['code']} {r['name']}】")
        print(f"  全样本 {r['period']}  |  持有收益(买入不动) {hold_full}%")
        print(f"  近3年 {r['recent_period']}  |  持有收益(买入不动) {hold_recent}%")
        print("-" * 72)
        print("  [全样本] 收益最大化 vs 增加笔数")
        _fmt_strategy("最大总收益", ff.get("max_return_strategy"), hold_full)
        _fmt_strategy("笔数最多且收益>=最大收益90%", ff.get("most_trades_near_90pct_max"), hold_full)
        for item in ff.get("best_with_min_trades", []):
            n = item.get("min_trades_req", item["trades"])
            _fmt_strategy(f"至少{n}笔约束下最优", item, hold_full)

        print("-" * 72)
        print("  [近3年] 收益最大化 vs 增加笔数")
        _fmt_strategy("最大总收益", fr.get("max_return_strategy"), hold_recent)
        _fmt_strategy("笔数最多且收益>=最大收益90%", fr.get("most_trades_near_90pct_max"), hold_recent)
        for item in fr.get("best_with_min_trades", []):
            n = item.get("min_trades_req", item["trades"])
            _fmt_strategy(f"至少{n}笔约束下最优", item, hold_recent)

        u = r.get("user_strategy_2_10_full") or {}
        print("-" * 72)
        print(
            f"  [对照] 你的2%/10% 全样本: 策略总收益 {u.get('strat_ret')}%  "
            f"持有收益 {u.get('bh_ret')}%  笔数 {u.get('trades')}  胜率 {u.get('win_rate')}%"
        )

    print(f"\nbacktest -> {out_path}")
    print(f"thresholds -> {opt_path}")


if __name__ == "__main__":
    main()
