# -*- coding: utf-8 -*-
"""东财 App 口径实时溢价（供 qdii_premium_watch 使用）。"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Optional, Tuple

import requests

_ETF_LIST_CACHE: Dict[str, Any] = {"ts": 0.0, "map": {}}
_ETF_LIST_TTL_SEC = 90.0
_LOF_CODES = frozenset({"161128", "161125"})
_EASTMONEY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}


def is_etf_code(code: str) -> bool:
    code = (code or "").strip()
    if len(code) != 6 or not code.isdigit():
        return False
    prefixes = ("15", "16", "17", "18", "50", "51", "52", "53", "56", "58")
    return code.startswith(prefixes)


def _eastmoney_secid(code: str) -> str:
    code = (code or "").strip()
    if code.startswith("6") or code.startswith("5"):
        return f"1.{code}"
    return f"0.{code}"


def _load_eastmoney_etf_discount_map() -> Dict[str, float]:
    now = time.time()
    cached = _ETF_LIST_CACHE.get("map") or {}
    cache_ts = float(_ETF_LIST_CACHE.get("ts", 0) or 0)
    if cached and now - cache_ts < _ETF_LIST_TTL_SEC:
        return cached

    url = "https://push2.eastmoney.com/api/qt/clist/get"
    params_base = {
        "po": "1",
        "np": "1",
        "fltt": "2",
        "invt": "2",
        "fid": "f12",
        "fs": "b:MK0021,b:MK0022,b:MK0023,b:MK0024,b:MK0827",
        "fields": "f12,f402",
        "pz": "100",
    }
    out: Dict[str, float] = {}
    pn = 1
    page_size = 100
    max_pages = 20
    while pn <= max_pages:
        params = dict(params_base)
        params["pn"] = str(pn)
        page_ok = False
        for attempt in range(4):
            try:
                resp = requests.get(
                    url, params=params, headers=_EASTMONEY_HEADERS, timeout=12
                )
                resp.raise_for_status()
                data_obj = (resp.json() or {}).get("data") or {}
                diff = data_obj.get("diff") or []
                if not diff:
                    page_ok = True
                    pn = max_pages + 1
                    break
                for row in diff:
                    c = str(row.get("f12", "") or "").strip()
                    if not c:
                        continue
                    disc = row.get("f402")
                    if disc in (None, "", "-"):
                        continue
                    try:
                        out[c] = -float(disc)
                    except (TypeError, ValueError):
                        continue
                total = data_obj.get("total")
                if total is not None and pn * page_size >= int(total):
                    pn = max_pages + 1
                    break
                page_ok = True
                break
            except Exception:
                if attempt < 3:
                    time.sleep(1.5 + attempt)
        if not page_ok:
            break
        pn += 1

    if out:
        _ETF_LIST_CACHE["ts"] = now
        _ETF_LIST_CACHE["map"] = out
        return out
    if cached:
        return cached
    return {}


def _haoetf_realtime_estimate(code: str) -> Optional[float]:
    try:
        resp = requests.get(
            f"https://www.haoetf.com/qdii/{code}",
            headers=_EASTMONEY_HEADERS,
            timeout=8,
        )
        if resp.status_code != 200:
            return None
        cells = re.findall(r"<td[^>]*>\s*([^<]+?)\s*</td>", resp.text, flags=re.I)
        if code not in cells:
            return None
        idx = cells.index(code)
        if idx + 2 >= len(cells):
            return None
        est = float(cells[idx + 2])
        if est <= 0:
            return None
        return est
    except Exception:
        return None


def _fundgz_realtime_estimate(code: str) -> Tuple[Optional[float], str]:
    url = f"https://fundgz.1234567.com.cn/js/{code}.js"
    headers = {
        **_EASTMONEY_HEADERS,
        "Referer": f"https://fund.eastmoney.com/{code}.html",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=8)
        resp.raise_for_status()
        m = re.search(r"jsonpgz\((.*)\)\s*;?\s*$", resp.text.strip())
        if not m:
            return None, ""
        data = json.loads(m.group(1))
        gsz = float(data.get("gsz", 0) or 0)
        if gsz <= 0:
            return None, ""
        return gsz, str(data.get("gztime", "") or "")
    except Exception:
        return None, ""


def _eastmoney_iopv_premium(code: str, price: float) -> Optional[float]:
    if price <= 0:
        return None
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {
        "secid": _eastmoney_secid(code),
        "fields": "f43,f441,f402",
        "fltt": "2",
    }
    try:
        resp = requests.get(
            url, params=params, headers=_EASTMONEY_HEADERS, timeout=8
        )
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}
        iopv_raw = data.get("f441")
        if iopv_raw in (None, "", "-"):
            return None
        iopv = float(iopv_raw)
        if not (0.05 < iopv < 500):
            return None
        if abs(iopv - price) > max(price * 0.35, 0.5):
            return None
        return (price - iopv) / iopv * 100.0
    except Exception:
        return None


def get_etf_premium_pct(code: str, price: float) -> Tuple[Optional[float], str]:
    """溢价率 = (现价 - 实时参考估值) / 参考估值 * 100，与东财 App 一致。"""
    if not is_etf_code(code) or price <= 0:
        return None, ""

    disc_map = _load_eastmoney_etf_discount_map()
    if code in disc_map:
        return disc_map[code], "eastmoney_etf"

    if code in _LOF_CODES:
        gsz, _gztime = _fundgz_realtime_estimate(code)
        if gsz is not None and gsz > 0:
            return (price - gsz) / gsz * 100.0, "fundgz"

    iopv_prem = _eastmoney_iopv_premium(code, price)
    if iopv_prem is not None:
        return iopv_prem, "iopv"

    hao_est = _haoetf_realtime_estimate(code)
    if hao_est is not None and hao_est > 0:
        return (price - hao_est) / hao_est * 100.0, "haoetf"

    gsz, _gztime = _fundgz_realtime_estimate(code)
    if gsz is not None and gsz > 0:
        return (price - gsz) / gsz * 100.0, "fundgz"

    return None, ""
