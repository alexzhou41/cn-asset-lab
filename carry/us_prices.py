# -*- coding: utf-8 -*-
"""Fetch US daily closes from Sina for congressional-trade tickers, with cache."""
import io
import json
import os
import re
import time

import pandas as pd
import requests

S = requests.Session()
S.trust_env = False
S.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                   "Referer": "https://finance.sina.com.cn/"})

# 缓存目录可用环境变量 US_PRICE_CACHE 覆盖。
# 自托管 runner 的 checkout 每次都会被 actions/checkout 清空，所以那里必须指向
# 一个跨运行持久的目录；否则每次运行都要重抓 700+ 个 ticker 的日线。
CACHE = os.environ.get("US_PRICE_CACHE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "us_stocks")
os.makedirs(CACHE, exist_ok=True)

# 缓存失效策略：命中缓存不等于数据还是最新的。
# 原来只有「文件不存在」才重抓，于是缓存自 2026-11-01 起就冻结在 2026-10-30，
# 事后 30/90 日收益的前瞻窗口永远走不完，统计数字不再滚动；本地补抓甚至会用
# 这份陈旧缓存把云端算出来的更大样本覆盖成更小的（2026-12-26 实测：30 日有效
# 样本 3408 -> 2765，90 日 1794 -> 917）。
# 现在按「缓存序列的最后日期距今超过 N 天」强制重抓。N 由 US_PRICE_MAX_AGE_DAYS
# 控制，设成 0 或负数表示关闭失效策略（恢复旧行为）。
MAX_AGE_DAYS = int(os.environ.get("US_PRICE_MAX_AGE_DAYS", "3"))

KLINE = ("https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_/"
         "US_MinKService.getDailyK?symbol={sym}&_={ts}")


def clean(sym):
    return sym.replace(".", "-").replace("/", "-").replace("^", "_")


def _cached_series(path):
    """Read a cached price series. Returns None when it cannot be parsed."""
    try:
        df = pd.read_csv(path)
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df = df.dropna(subset=["date", "close"])
        if df.empty:
            return None
        return df.set_index("date")["close"].astype(float)
    except Exception:  # noqa: BLE001
        return None


def _is_stale(path, max_age_days):
    """True when the cached series ends more than max_age_days before today."""
    if max_age_days <= 0:
        return False
    s = _cached_series(path)
    if s is None or s.empty:
        return True
    last = s.index.max()
    if pd.isna(last):
        return True
    today = pd.Timestamp.now("UTC").tz_localize(None).normalize()
    return (today - pd.Timestamp(last).tz_localize(None).normalize()) > pd.Timedelta(days=max_age_days)


def fetch_daily(sym, force=False):
    """Return pandas Series indexed by datetime with close price.

    A cache hit is reused only while it is still fresh (see MAX_AGE_DAYS).
    When a refresh fails the stale cache is kept instead of dropping the
    ticker, so a transient Sina outage cannot shrink the post-trade return
    sample — losing coverage silently is worse than using slightly old closes.
    """
    path = os.path.join(CACHE, clean(sym) + ".csv")
    cached = _cached_series(path) if os.path.exists(path) else None
    if cached is not None and not force and not _is_stale(path, MAX_AGE_DAYS):
        return cached
    url = KLINE.format(sym=sym, ts=int(time.time() * 1000))
    r = S.get(url, timeout=30)
    txt = r.text
    m = re.search(r"var _\((\[.*\])\)", txt, re.S)
    if not m:
        return cached
    try:
        arr = json.loads(m.group(1))
    except Exception:
        return cached
    if not arr:
        return cached
    df = pd.DataFrame(arr)[["d", "c"]].rename(columns={"d": "date", "c": "close"})
    df["date"] = pd.to_datetime(df["date"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna().sort_values("date").reset_index(drop=True)
    df.to_csv(path, index=False)
    return df.set_index("date")["close"].astype(float)


if __name__ == "__main__":
    tests = ["AAPL", "MSFT", "NVDA", "SPY", "TSLA", "T", "LRCX", "MPC", "PLD"]
    for t in tests:
        s = fetch_daily(t)
        if s is None:
            print(f"{t}: FAILED")
        else:
            print(f"{t}: n={len(s)} first={s.index[0].date()} last={s.index[-1].date()} "
                  f"lastclose={s.iloc[-1]:.2f}")
        time.sleep(1.2)
