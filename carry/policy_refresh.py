# -*- coding: utf-8 -*-
"""Incremental refresh of the US policy-trading data.

Two data sources, in order of preference:

1. bff.capitoltrades.com  — the JSON backend the site itself calls.  Supports
   real pagination (page/pageSize) and server-side sorting.  This is the source
   that must be used for anything beyond the newest page.
2. www.capitoltrades.com/trades — the server-rendered HTML page.  Since
   2026-11 the SSR payload only ever embeds the first 12 rows and ignores
   ?page=N, so it can only confirm what is already known; it is kept as a
   fallback so a BFF outage does not silently drop the whole refresh.

Why the change: the previous version scraped the SSR flight payload and paged
with ?page=N.  The site now caps the SSR payload at 12 rows and ignores the
page parameter, so every "page" returned the same 12 trades.  The refresh
looked like it succeeded (REFRESH_OK) while adding nothing, and 325 trades in
the published window were never collected.

Kept deliberately small: the point is to stay current, not to re-crawl history.
"""
import json
import os
import subprocess
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "output", "policy_trades_raw.csv")
PAGES = 5          # 5 x 100 = 500 freshest disclosures per run
MAX_PAGES = 40     # hard cap when back-filling a gap after downtime
SLEEP = 6.0

BFF = "https://bff.capitoltrades.com"
BFF_PAGE_SIZE = 100

S = requests.Session()
S.trust_env = False
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.capitoltrades.com",
    "Referer": "https://www.capitoltrades.com/trades",
})
# The HTML fallback wants browser-style headers on the same session.
S_SSR = requests.Session()
S_SSR.trust_env = False
S_SSR.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
})


# --------------------------------------------------------------------- BFF

def bff_get(url, tries=4):
    """GET with backoff. Returns the parsed JSON body, or None."""
    for attempt in range(tries):
        try:
            r = S.get(url, timeout=60)
            if r.status_code == 429:
                wait = (20, 45, 90)[min(attempt, 2)]
                print(f"  HTTP 429, retry in {wait}s", flush=True)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"  HTTP {r.status_code}", flush=True)
                return None
            return r.json()
        except Exception as exc:  # noqa: BLE001
            print(f"  ERR {type(exc).__name__}", flush=True)
            if attempt == tries - 1:
                return None
            time.sleep(5)
    return None


def flatten_bff(rows):
    """Map BFF trade rows onto the pipeline's stored schema."""
    out = []
    for r in rows:
        issuer = r.get("issuer") or {}
        pol = r.get("politician") or {}
        out.append({
            "txId": r.get("_txId"), "politicianId": r.get("_politicianId"),
            "name": (pol.get("firstName", "") + " " + pol.get("lastName", "")).strip(),
            "party": pol.get("party"), "chamber": r.get("chamber"),
            "state": pol.get("_stateId"), "dob": pol.get("dob"),
            "ticker": issuer.get("issuerTicker"), "issuerName": issuer.get("issuerName"),
            "sector": issuer.get("sector"), "c2iq": issuer.get("c2iq"),
            "txType": r.get("txType"), "txTypeExtended": r.get("txTypeExtended"),
            "txDate": r.get("txDate"), "pubDate": r.get("pubDate"),
            "price": r.get("price"), "value": r.get("value"),
            "reportingGap": r.get("reportingGap"), "owner": r.get("owner"),
            "comment": r.get("comment"),
        })
    return out


def fetch_bff():
    """Page the BFF until the snapshot gap is closed. Returns list of trade rows."""
    import pandas as pd
    known = snapshot_newest_txdate()
    rows = []
    page = 0
    while page < MAX_PAGES:
        page += 1
        url = (f"{BFF}/trades?page={page}&pageSize={BFF_PAGE_SIZE}"
               f"&sortBy=-txDate")
        j = bff_get(url)
        if j is None:
            print(f"  page {page}: fetch failed", flush=True)
            break
        got = j.get("data") or []
        rows.extend(got)
        print(f"  page {page}: {len(got)} rows", flush=True)
        if not got:
            break
        # 断点续抓：若本轮抓到的最老一笔仍比快照里的最新一笔更新，说明中间漏了一段，
        # 继续往后翻页直到接上快照（电脑关机几天后靠这段补齐）。
        if known is not None and len(rows) >= PAGES * BFF_PAGE_SIZE:
            oldest = min(x.get("txDate") for x in rows if x.get("txDate"))
            if oldest and pd.Timestamp(oldest) > known:
                print(f"  gap detected (fresh oldest {oldest} > snapshot "
                      f"{known.date()}); fetching more pages", flush=True)
                time.sleep(SLEEP)
                continue
            break
        if page >= PAGES and known is None:
            break
        time.sleep(SLEEP)
    return rows


# --------------------------------------------------------------------- SSR

def flight_payload(html):
    import re
    chunks = re.findall(r"self\.__next_f\.push\(\[1,(\"(?:[^\"\\]|\\.)*\")\]\)", html)
    return "".join(json.loads(c) for c in chunks)


def extract_rows(payload):
    key = '"data":['
    idx = payload.find(key)
    if idx < 0:
        return []
    start = idx + len(key) - 1
    depth, in_str, esc = 0, False, False
    for i in range(start, len(payload)):
        ch = payload[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(payload[start:i + 1])
                except Exception:
                    return []
    return []


def flatten(rows):
    out = []
    for r in rows:
        issuer = r.get("issuer") or {}
        pol = r.get("politician") or {}
        out.append({
            "txId": r.get("_txId"), "politicianId": r.get("_politicianId"),
            "name": (pol.get("firstName", "") + " " + pol.get("lastName", "")).strip(),
            "party": pol.get("party"), "chamber": r.get("chamber"),
            "state": pol.get("_stateId"), "dob": pol.get("dob"),
            "ticker": issuer.get("issuerTicker"), "issuerName": issuer.get("issuerName"),
            "sector": issuer.get("sector"), "c2iq": issuer.get("c2iq"),
            "txType": r.get("txType"), "txTypeExtended": r.get("txTypeExtended"),
            "txDate": r.get("txDate"), "pubDate": r.get("pubDate"),
            "price": r.get("price"), "value": r.get("value"),
            "reportingGap": r.get("reportingGap"), "owner": r.get("owner"),
            "comment": r.get("comment"),
        })
    return out


def fetch_ssr():
    """Fallback: the newest trades as rendered on the HTML page.

    The SSR payload no longer honours ?page=N, so this can only supply the
    newest handful of trades; it is a safety net, not a real pager.
    """
    url = "https://www.capitoltrades.com/trades?page=1&pageSize=100&sortBy=-txDate"
    try:
        r = S_SSR.get(url, timeout=60)
    except Exception as exc:  # noqa: BLE001
        print(f"  SSR ERR {type(exc).__name__}", flush=True)
        return []
    if r.status_code != 200:
        print(f"  SSR HTTP {r.status_code}", flush=True)
        return []
    rows = extract_rows(flight_payload(r.text))
    print(f"  SSR: {len(rows)} rows (page 1 only)", flush=True)
    return rows


def snapshot_newest_txdate():
    """Newest trade date already stored in the accumulated snapshot (None if empty)."""
    import pandas as pd
    path = os.path.join(HERE, "output", "policy_trades_snapshot.csv")
    if not os.path.exists(path):
        return None
    try:
        df = pd.read_csv(path, usecols=["txDate"])
        d = pd.to_datetime(df["txDate"], errors="coerce").max()
        return None if pd.isna(d) else d
    except Exception:
        return None


def fetch():
    """Pull the newest disclosures, then keep paging until the snapshot gap is closed."""
    import pandas as pd
    raw_rows = fetch_bff()
    if raw_rows:
        df = pd.DataFrame(flatten_bff(raw_rows))
    else:
        print("BFF unavailable; falling back to the HTML page", flush=True)
        raw_rows = fetch_ssr()
        if not raw_rows:
            print("no rows fetched; keeping previous snapshot", flush=True)
            return False
        df = pd.DataFrame(flatten(raw_rows))
    df.to_csv(RAW, index=False, encoding="utf-8")
    print(f"wrote {RAW} ({len(df)} fresh rows, {df['txId'].nunique()} unique)", flush=True)
    return True


def run(script):
    print(f"--- {script} ---", flush=True)
    r = subprocess.run([sys.executable, "-X", "utf8", "-u", os.path.join(HERE, script)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    tail = (r.stdout or "").strip().splitlines()[-12:]
    for line in tail:
        print("   ", line, flush=True)
    if r.returncode != 0:
        print("   STDERR:", (r.stderr or "")[-1200:], flush=True)
        return False
    return True


def main():
    ok = fetch()
    if not ok:
        print("refresh skipped (network)", flush=True)
        return
    for s in ["policy_analysis.py", "cn_policy_export.py", "cn_site_build.py"]:
        if not run(s):
            print(f"step failed: {s}", flush=True)
            return
    print("REFRESH_OK", flush=True)


if __name__ == "__main__":
    main()
