#!/usr/bin/env python3
"""
OddStockTrader - Sub-$1 Stocks Down 60%+ YTD screener updater.

Modes
  default   Render from a saved CSV (fast, no network):
              python3 update_sub1_screener.py
              python3 update_sub1_screener.py --from-csv /workspace/research/sub1_down60_ytd_2026-12-20.csv
            Without --from-csv it uses /workspace/sub1-screener/latest.csv if present,
            otherwise the newest /workspace/research/sub1_down60_ytd_*.csv.

  --refresh Nightly refresh (network):
              python3 update_sub1_screener.py --refresh
            1. TradingView Scanner (america): NASDAQ / NYSE / AMEX, type stock (common)
               or dr (ADR), loose pre-filter on price and Perf.YTD.
            2. Keep common stocks + ordinary ADRs; drop preferreds / ETFs / funds /
               warrants / units / rights by type and name.
            3. Cross-check every candidate against CNBC split-adjusted daily bars
               (Yahoo Finance chart API as fallback): last completed close must be
               strictly > $0.10 and < $1.00, and split-adjusted YTD must be < -60%
               (vs the Dec 31 prior-year close, or vs the first 2026 trade for
               names first listed in 2026).
            4. Writes sub1_down60_ytd_<as-of>.csv, latest.csv, sub1-screener.json and
               oddstocktrader-sub1-screener.html. If the refresh fails or returns an
               implausibly small list, existing outputs are left untouched.

  --json-only
            Write only sub1-screener.json (skip CSV/HTML artifacts). Intended for
            the hosted GitHub Action:
              python3 scripts/update_sub1_screener.py --refresh --out-dir . --json-only

Outputs (in /workspace/sub1-screener/ unless --out-dir is given)
  oddstocktrader-sub1-screener.html        standalone page (open directly in a browser)
  oddstocktrader-sub1-screener.ghost.html  just the fragment (paste into a Ghost HTML card)
  sub1-screener.json                       data payload (optional hosted auto-update source)
  latest.csv, sub1_down60_ytd_<date>.csv
"""
import argparse, collections, csv, datetime as dt, glob, html, json, os, re, shutil, statistics, sys, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
PHX = ZoneInfo("America/Phoenix")
NY = ZoneInfo("America/New_York")
TOP_N = 100
PRICE_MIN, PRICE_MAX, YTD_MAX = 0.10, 1.00, -60.0
UA = {"User-Agent": "Mozilla/5.0"}

CSV_FIELDS = ["Rank", "Ticker", "Company Name", "Exchange", "Security Type", "Price ($)",
              "YTD Change (%)", "Day Change (%)", "Week Change (%)", "Market Cap ($)", "Avg Volume 30d", "Avg Volume 10d", "Sector",
              "YTD Basis", "Independent Check YTD (%)", "Independent Check Source", "In Top 100"]

EXCH_LABEL = {"NASDAQ": "NASDAQ", "NYSE": "NYSE", "AMEX": "NYSE American", "NYSE American": "NYSE American"}
EXCLUDE_NAME = re.compile(r"\b(preferred|pfd|pref)\b|\bwarrants?\b|\bunits?\b|\brights?\b|\bnotes? due\b", re.I)
EXCLUDE_TICKER = re.compile(r"(\.WS|\.U|\.R|\.WT|/WS|/U|/R|-WT|-UN|-RT)$", re.I)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def http_json(url, data=None, tries=3, timeout=25):
    last = None
    for i in range(tries):
        try:
            hdr = dict(UA)
            if data:
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=hdr)
            return json.load(urllib.request.urlopen(req, timeout=timeout))
        except Exception as e:  # noqa
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError("%s: %s" % (url, last))


# ---------------------------------------------------------------- refresh
TV_COLS = ["name", "description", "exchange", "close", "Perf.YTD", "market_cap_basic",
           "average_volume_30d_calc", "sector", "type", "subtype", "volume", "typespecs",
           "average_volume_10d_calc", "industry"]


def tv_scan():
    body = {
        "columns": TV_COLS,
        "filter": [
            {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
            {"left": "close", "operation": "in_range", "right": [0.05, 1.05]},
            {"left": "Perf.YTD", "operation": "less", "right": -55},
            {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
        ],
        "sort": {"sortBy": "average_volume_30d_calc", "sortOrder": "desc"},
        "range": [0, 5000],
    }
    d = http_json("https://scanner.tradingview.com/america/scan", json.dumps(body).encode())
    return [dict(zip(TV_COLS, x["d"])) for x in d.get("data", [])]


def last_completed_session(now_utc=None):
    """Date (NY) of the most recent weekday session whose 4 PM ET close has passed."""
    now = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(NY)
    d = now.date()
    if now.hour < 16 or d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def cnbc_bars(t, start, end):
    u = ("https://ts-api.cnbc.com/harmony/app/bars/%s/1D/%s000000/%s000000/adjusted/EST5EDT.json"
         % (t.replace(".", "/"), start.strftime("%Y%m%d"), end.strftime("%Y%m%d")))
    j = http_json(u)
    bars = (j.get("barData") or {}).get("priceBars") or []
    out = []
    for x in bars:
        if x.get("close") in (None, ""):
            continue
        d = dt.datetime.strptime(x["tradeTime"][:8], "%Y%m%d").date()
        out.append((d, float(x["close"]), int(float(x.get("volume") or 0))))
    return out


def yahoo_bars(t, start, end):
    p1 = int(dt.datetime.combine(start, dt.time(), NY).timestamp())
    p2 = int(dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), NY).timestamp())
    u = ("https://query1.finance.yahoo.com/v8/finance/chart/%s?period1=%d&period2=%d&interval=1d"
         % (t.replace(".", "-"), p1, p2))
    r = http_json(u)["chart"]["result"][0]
    ts = r.get("timestamp") or []
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    out = []
    for i, (a, c, v) in enumerate(zip(ts, q["close"], q["volume"])):
        px = adj[i] if adj and adj[i] is not None else c
        if px is None:
            continue
        out.append((dt.datetime.fromtimestamp(a, dt.timezone.utc).astimezone(NY).date(), float(px), int(v or 0)))
    return out


def day_week_changes(bars):
    """(day %, week %) from split-adjusted daily bars already fetched for this ticker.

    day  = last close vs the prior trading day's close
    week = last close vs the close 5 trading days earlier (6th bar from the end)
    Uses one bar per session date; returns None when history is too short.
    """
    by_date = {}
    for d, c, _v in bars:
        if c:
            by_date[d] = c
    closes = [by_date[d] for d in sorted(by_date)]
    day = round((closes[-1] / closes[-2] - 1) * 100, 2) if len(closes) >= 2 else None
    week = round((closes[-1] / closes[-6] - 1) * 100, 2) if len(closes) >= 6 else None
    return day, week


def check_one(t, as_of, year):
    start = dt.date(year - 1, 12, 15)
    end = as_of + dt.timedelta(days=1)
    pending = None
    for src, fn in (("CNBC adjusted daily bars", cnbc_bars), ("Yahoo daily chart", yahoo_bars)):
        try:
            bars = [b for b in fn(t, start, end) if b[0] <= as_of]
        except Exception:
            continue
        if not bars:
            continue
        # CNBC sometimes lags a session after the close. If its latest bar is
        # older than the session being refreshed, try Yahoo before accepting it.
        post_dates = [b[0] for b in bars if b[0] >= dt.date(year, 1, 1)]
        if post_dates and post_dates[-1] < as_of and src.startswith("CNBC"):
            if pending is None:
                pending = (src, bars)
            continue
        pre = [b for b in bars if b[0] <= dt.date(year - 1, 12, 31)]
        post = [b for b in bars if b[0] >= dt.date(year, 1, 1)]
        if not post:
            continue
        res = {"src": src, "last_date": post[-1][0], "last_close": post[-1][1]}
        if pre and pre[-1][1]:
            res["ytd"] = (post[-1][1] / pre[-1][1] - 1) * 100
            res["basis"] = "Dec 31, %d close" % (year - 1)
        else:
            res["ytd"] = (post[-1][1] / post[0][1] - 1) * 100
            res["basis"] = "%d listing (since first trade)" % year
            res["src"] = src + " since first %d trade" % year
        v = [b[2] for b in post[-30:]]
        res["avgvol30"] = sum(v) / len(v) if v else None
        res["day"], res["week"] = day_week_changes(bars)
        if pending is not None and pending[1] and res["last_date"] < max(b[0] for b in pending[1]):
            break
        return res
    if pending is not None:
        src, bars = pending
        pre = [b for b in bars if b[0] <= dt.date(year - 1, 12, 31)]
        post = [b for b in bars if b[0] >= dt.date(year, 1, 1)]
        if post:
            res = {"src": src, "last_date": post[-1][0], "last_close": post[-1][1]}
            if pre and pre[-1][1]:
                res["ytd"] = (post[-1][1] / pre[-1][1] - 1) * 100
                res["basis"] = "Dec 31, %d close" % (year - 1)
            else:
                res["ytd"] = (post[-1][1] / post[0][1] - 1) * 100
                res["basis"] = "%d listing (since first trade)" % year
                res["src"] = src + " since first %d trade" % year
            v = [b[2] for b in post[-30:]]
            res["avgvol30"] = sum(v) / len(v) if v else None
            res["day"], res["week"] = day_week_changes(bars)
            return res
    return None


def refresh():
    as_of_target = last_completed_session()
    year = as_of_target.year
    raw = tv_scan()
    log("TradingView candidates: %d" % len(raw))
    cands, dropped = [], []
    for r in raw:
        t, name = r["name"], r["description"] or ""
        if r["type"] == "stock" and r["subtype"] != "common":
            dropped.append((t, "not common stock")); continue
        if r["type"] not in ("stock", "dr"):
            dropped.append((t, "not stock/ADR")); continue
        if EXCLUDE_NAME.search(name) or EXCLUDE_TICKER.search(t):
            dropped.append((t, "preferred/warrant/unit/right")); continue
        cands.append(r)

    with ThreadPoolExecutor(6) as ex:
        checks = list(ex.map(lambda r: check_one(r["name"], as_of_target, year), cands))

    dates = collections.Counter(c["last_date"] for c in checks if c)
    as_of = dates.most_common(1)[0][0] if dates else as_of_target

    rows, unverified = [], 0
    for r, c in zip(cands, checks):
        t = r["name"]
        if not c:
            unverified += 1; dropped.append((t, "no independent data")); continue
        if c["last_date"] != as_of:
            dropped.append((t, "stale last bar %s" % c["last_date"])); continue
        price = c["last_close"]
        if not (PRICE_MIN < price < PRICE_MAX):
            dropped.append((t, "price %s" % price)); continue
        if not (c["ytd"] < YTD_MAX):
            dropped.append((t, "independent YTD %.2f" % c["ytd"])); continue
        rows.append({
            "Ticker": t, "Company Name": r["description"], "Exchange": EXCH_LABEL.get(r["exchange"], r["exchange"]),
            "Security Type": "ADR" if r["type"] == "dr" else "Common stock",
            "Price ($)": round(price, 4), "YTD Change (%)": round(c["ytd"], 2),
            "Day Change (%)": "" if c.get("day") is None else c["day"],
            "Week Change (%)": "" if c.get("week") is None else c["week"],
            "Market Cap ($)": round(r["market_cap_basic"]) if r["market_cap_basic"] else "",
            "Avg Volume 30d": round(r["average_volume_30d_calc"] or c["avgvol30"] or 0),
            "Avg Volume 10d": round(r["average_volume_10d_calc"]) if r["average_volume_10d_calc"] else "",
            "Sector": r["sector"] or "", "YTD Basis": c["basis"],
            "Independent Check YTD (%)": round(c["ytd"], 2), "Independent Check Source": c["src"],
        })
    rows.sort(key=lambda x: -(x["Avg Volume 30d"] or 0))
    for i, x in enumerate(rows, 1):
        x["Rank"] = i
        x["In Top 100"] = "Yes" if i <= TOP_N else "No"
    log("As of %s: %d matched; dropped %d (%d unverified)" % (as_of, len(rows), len(dropped), unverified))
    return rows, as_of, dropped


# ---------------------------------------------------------------- csv
def load_csv(path):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        p = float(r["Price ($)"]); y = float(r["YTD Change (%)"])
        if not (PRICE_MIN < p < PRICE_MAX and y < YTD_MAX):
            continue
        out.append(r)
    out.sort(key=lambda x: -float(x["Avg Volume 30d"] or 0))
    for i, x in enumerate(out, 1):
        x["Rank"] = i
        x["In Top 100"] = "Yes" if i <= TOP_N else "No"
    m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
    as_of = dt.date.fromisoformat(m.group(1)) if m else None
    # A CSV named for a weekend/after-hours run day still reflects the prior session close.
    if as_of is not None:
        while as_of.weekday() >= 5:
            as_of -= dt.timedelta(days=1)
    return out, as_of


def write_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ---------------------------------------------------------------- payload
def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def build_payload(rows, as_of, source_note):
    top = rows[:TOP_N]

    def row(r):
        return {
            "rank": int(r["Rank"]), "ticker": r["Ticker"], "name": r["Company Name"],
            "exchange": r["Exchange"], "type": r["Security Type"],
            "price": num(r["Price ($)"]), "ytd": num(r["YTD Change (%)"]),
            "day": None if num(r.get("Day Change (%)")) is None else round(num(r.get("Day Change (%)")), 2),
            "week": None if num(r.get("Week Change (%)")) is None else round(num(r.get("Week Change (%)")), 2),
            "mcap": num(r["Market Cap ($)"]), "avgvol30": num(r["Avg Volume 30d"]),
            "sector": r["Sector"], "new2026": "2026 listing" in (r.get("YTD Basis") or ""),
        }
    prices = [num(r["Price ($)"]) for r in top]
    ytds = [num(r["YTD Change (%)"]) for r in top]
    now = dt.datetime.now(PHX)
    return {
        "title": "Sub-$1 Stocks Down 60%+ YTD",
        "as_of": as_of.isoformat() if as_of else None,
        "as_of_label": as_of.strftime("%a, %b %-d, %Y") if as_of else "latest close",
        "updated_at": now.isoformat(timespec="seconds"),
        "updated_label": now.strftime("%b %-d, %Y, %-I:%M %p") + " Phoenix time",
        "matched": len(rows),
        "shown": len(top),
        "criteria": {"price_min_exclusive": PRICE_MIN, "price_max_exclusive": PRICE_MAX, "ytd_below": YTD_MAX},
        "kpis": {
            "median_price": round(statistics.median(prices), 4) if prices else None,
            "median_ytd": round(statistics.median(ytds), 2) if ytds else None,
            "most_liquid": {"ticker": top[0]["Ticker"], "avgvol30": num(top[0]["Avg Volume 30d"])} if top else None,
        },
        "source": source_note,
        "rows": [row(r) for r in top],
    }


# ---------------------------------------------------------------- html
CSS = r"""
#ost-s1{--s1-bg:#0F1115;--s1-bg2:#12151A;--s1-card:#15181E;--s1-card2:#14171C;--s1-line:#1C2027;--s1-line2:#23272F;--s1-text:#E8EAED;--s1-text2:#B4BAC4;--s1-muted:#9AA1AC;--s1-white:#FFFFFF;--s1-green:#3DDC97;--s1-red:#FF5A5F;--s1-blue:#5B9BFF;--s1-gold:#FFC83D;--s1-fh:"Space Grotesk",system-ui,sans-serif;--s1-fb:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;--s1-fm:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
container-type:inline-size;display:block;position:relative;width:min(1240px,94vw);max-width:none;left:50%;transform:translateX(-50%);margin:0;box-sizing:border-box;text-align:left;color:var(--s1-text);font-family:var(--s1-fb);font-size:15px;line-height:1.5;-webkit-font-smoothing:antialiased}
#ost-s1 *,#ost-s1 *::before,#ost-s1 *::after{box-sizing:border-box}
#ost-s1 .ost-s1-card{background:var(--s1-card2);border:1px solid var(--s1-line2);border-radius:22px;overflow:hidden}
#ost-s1 .ost-s1-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:16px 20px;padding:30px 32px 22px;border-bottom:1px solid var(--s1-line)}
#ost-s1 .ost-s1-brand{display:flex;align-items:center;gap:10px;margin:0 0 12px;font:700 13px/1 var(--s1-fm);letter-spacing:.1em;text-transform:uppercase;color:var(--s1-green)}
#ost-s1 .ost-s1-brand b{font:700 14px/1 var(--s1-fh);letter-spacing:-.01em;text-transform:none;color:var(--s1-white)}
#ost-s1 .ost-s1-brand b i{font-style:normal;color:var(--s1-green)}
#ost-s1 .ost-s1-brand span{color:var(--s1-muted)}
#ost-s1 h2.ost-s1-title{margin:0;text-wrap:balance;font:700 clamp(26px,3.2cqw,36px)/1.12 var(--s1-fh);letter-spacing:-.02em;color:var(--s1-white)}
#ost-s1 .ost-s1-sub{margin:8px 0 0;font-size:15px;color:var(--s1-muted)}
#ost-s1 .ost-s1-pills{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-start;flex:none}
#ost-s1 .ost-s1-pill{display:inline-flex;align-items:center;gap:7px;padding:7px 12px;border-radius:999px;border:1px solid var(--s1-line2);background:var(--s1-bg2);font:500 12px/1 var(--s1-fm);letter-spacing:.04em;color:var(--s1-text2);white-space:nowrap}
#ost-s1 .ost-s1-pill.ost-s1-live{color:var(--s1-green);border-color:rgba(61,220,151,.28);background:rgba(61,220,151,.07)}
#ost-s1 .ost-s1-dot{width:7px;height:7px;border-radius:50%;background:var(--s1-green);box-shadow:0 0 0 3px rgba(61,220,151,.18)}
#ost-s1 .ost-s1-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;padding:20px 32px 4px}
#ost-s1 .ost-s1-kpi{background:var(--s1-card);border:1px solid var(--s1-line2);border-radius:14px;padding:16px 18px;min-width:0}
#ost-s1 .ost-s1-kpi-l{font:700 11px/1 var(--s1-fm);letter-spacing:.1em;text-transform:uppercase;color:var(--s1-muted)}
#ost-s1 .ost-s1-kpi-v{margin-top:10px;font:700 28px/1 var(--s1-fh);letter-spacing:-.02em;color:var(--s1-white);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#ost-s1 .ost-s1-kpi-v.ost-s1-neg{color:var(--s1-red)}
#ost-s1 .ost-s1-kpi-v small{font:500 14px/1 var(--s1-fm);color:var(--s1-muted);letter-spacing:0;margin-left:6px}
#ost-s1 .ost-s1-kpi-s{margin-top:7px;font-size:13px;color:var(--s1-text2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#ost-s1 .ost-s1-nw{white-space:nowrap}
#ost-s1 .ost-s1-controls{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:18px 32px 16px}
#ost-s1 .ost-s1-search{position:relative;flex:1 1 260px;min-width:200px}
#ost-s1 .ost-s1-search svg{position:absolute;left:13px;top:50%;transform:translateY(-50%);width:16px;height:16px;stroke:var(--s1-muted);fill:none;stroke-width:2;pointer-events:none}
#ost-s1 input.ost-s1-input,#ost-s1 select.ost-s1-select{appearance:none;-webkit-appearance:none;width:100%;height:40px;margin:0;padding:0 12px;border-radius:10px;border:1px solid var(--s1-line2);background-color:var(--s1-bg2);color:var(--s1-text);font:500 14px/1 var(--s1-fb);outline:none;box-shadow:none}
#ost-s1 input.ost-s1-input{padding-left:38px}
#ost-s1 input.ost-s1-input::placeholder{color:var(--s1-muted);opacity:1}
#ost-s1 input.ost-s1-input:focus,#ost-s1 select.ost-s1-select:focus{border-color:rgba(61,220,151,.55);box-shadow:0 0 0 3px rgba(61,220,151,.14)}
#ost-s1 select.ost-s1-select{width:auto;min-width:170px;padding-right:34px;cursor:pointer;background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'><path d='M1 1.5l5 5 5-5' fill='none' stroke='%239AA1AC' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/></svg>");background-repeat:no-repeat;background-position:right 12px center}
#ost-s1 select.ost-s1-select option{background:#15181E;color:#E8EAED}
#ost-s1 button.ost-s1-btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:40px;margin:0;padding:0 15px;border-radius:10px;border:1px solid var(--s1-line2);background:var(--s1-card);color:var(--s1-text);font:600 13px/1 var(--s1-fb);letter-spacing:0;text-transform:none;cursor:pointer;white-space:nowrap;box-shadow:none;transition:border-color .15s,background .15s,color .15s}
#ost-s1 button.ost-s1-btn:hover{border-color:#343a45;background:#1A1E25;color:var(--s1-white)}
#ost-s1 button.ost-s1-btn.ost-s1-primary{background:var(--s1-green);border-color:var(--s1-green);color:#06281A}
#ost-s1 button.ost-s1-btn.ost-s1-primary:hover{background:#55e4a6;border-color:#55e4a6;color:#06281A}
#ost-s1 button.ost-s1-btn svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
#ost-s1 .ost-s1-count{padding:0 32px 10px;font:500 12px/1.4 var(--s1-fm);letter-spacing:.04em;color:var(--s1-muted)}
#ost-s1 .ost-s1-tablewrap{overflow-x:auto;-webkit-overflow-scrolling:touch;border-top:1px solid var(--s1-line)}
#ost-s1 table.ost-s1-table{width:100%;min-width:860px;margin:0;border-collapse:collapse;border-spacing:0;background:transparent;font-variant-numeric:tabular-nums}
#ost-s1 table.ost-s1-table th,#ost-s1 table.ost-s1-table td{border:0;border-bottom:1px solid var(--s1-line);padding:11px 12px;text-align:left;vertical-align:middle;background:transparent}
#ost-s1 table.ost-s1-table th:first-child,#ost-s1 table.ost-s1-table td:first-child{padding-left:32px}
#ost-s1 table.ost-s1-table th:last-child,#ost-s1 table.ost-s1-table td:last-child{padding-right:32px}
#ost-s1 table.ost-s1-table thead th{background:#12151A;font:700 11px/1 var(--s1-fm);letter-spacing:.1em;text-transform:uppercase;color:var(--s1-muted);white-space:nowrap;padding-top:13px;padding-bottom:13px;border-bottom:1px solid var(--s1-line2)}
#ost-s1 table.ost-s1-table thead th.ost-s1-sortable{cursor:pointer;user-select:none}
#ost-s1 table.ost-s1-table thead th.ost-s1-sortable:hover{color:var(--s1-text)}
#ost-s1 table.ost-s1-table thead th .ost-s1-arr{display:inline-block;width:12px;margin-left:3px;color:var(--s1-green);font-size:9px}
#ost-s1 table.ost-s1-table thead th.ost-s1-sorted{color:var(--s1-text)}
#ost-s1 .ost-s1-num,#ost-s1 table.ost-s1-table th.ost-s1-num{text-align:right!important}
#ost-s1 table.ost-s1-table tbody tr{transition:background .12s}
#ost-s1 table.ost-s1-table tbody tr:hover td{background:rgba(255,255,255,.025)}
#ost-s1 table.ost-s1-table tbody tr:last-child td{border-bottom:0}
#ost-s1 td.ost-s1-rank{width:52px;font:500 13px/1 var(--s1-fm);color:var(--s1-muted)}
#ost-s1 .ost-s1-tk{display:flex;align-items:center;gap:7px;white-space:nowrap}
#ost-s1 .ost-s1-sym{font:700 15px/1 var(--s1-fh);letter-spacing:-.01em;color:var(--s1-white);cursor:pointer;border-bottom:1px dashed transparent}
#ost-s1 .ost-s1-sym:hover{color:var(--s1-green);border-bottom-color:rgba(61,220,151,.5)}
#ost-s1 .ost-s1-badge{display:inline-block;padding:3px 6px;border-radius:5px;border:1px solid var(--s1-line2);background:var(--s1-bg2);font:500 10px/1 var(--s1-fm);letter-spacing:.04em;color:var(--s1-muted);white-space:nowrap}
#ost-s1 .ost-s1-badge.ost-s1-adr{color:var(--s1-blue);border-color:rgba(91,155,255,.3);background:rgba(91,155,255,.08)}
#ost-s1 .ost-s1-badge.ost-s1-ipo{color:var(--s1-gold);border-color:rgba(255,200,61,.3);background:rgba(255,200,61,.08)}
#ost-s1 td.ost-s1-co{max-width:250px;color:var(--s1-text2);font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#ost-s1 td.ost-s1-px{font:500 14px/1 var(--s1-fm);color:var(--s1-white)}
#ost-s1 td.ost-s1-ytd{width:190px}
#ost-s1 .ost-s1-ytdwrap{display:flex;align-items:center;justify-content:flex-end;gap:10px}
#ost-s1 .ost-s1-ytdpill{display:inline-block;min-width:76px;padding:4px 8px;border-radius:6px;text-align:right;font:700 12.5px/1 var(--s1-fm);color:var(--s1-red);background:rgba(255,90,95,.10);border:1px solid rgba(255,90,95,.22)}
#ost-s1 .ost-s1-bar{position:relative;display:block;width:64px;height:5px;border-radius:3px;background:#23272F;overflow:hidden;flex:none}
#ost-s1 .ost-s1-bar i{position:absolute;right:0;top:0;bottom:0;border-radius:3px;background:linear-gradient(90deg,rgba(255,90,95,.45),#FF5A5F)}
#ost-s1 td.ost-s1-vol,#ost-s1 td.ost-s1-mc{font:500 13.5px/1 var(--s1-fm);color:var(--s1-text)}
#ost-s1 td.ost-s1-sec{font-size:13px;color:var(--s1-muted);white-space:nowrap}
#ost-s1 .ost-s1-empty{display:none;padding:36px 32px;text-align:center;color:var(--s1-muted);font-size:14px}
#ost-s1 .ost-s1-foot{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 20px;padding:16px 32px 20px;border-top:1px solid var(--s1-line);font:500 12px/1.5 var(--s1-fm);letter-spacing:.03em;color:var(--s1-muted)}
#ost-s1 .ost-s1-toast{position:fixed;left:50%;bottom:28px;transform:translate(-50%,12px);padding:10px 16px;border-radius:10px;background:#1A1E25;border:1px solid rgba(61,220,151,.35);color:var(--s1-white);font:600 13px/1 var(--s1-fb);opacity:0;pointer-events:none;transition:opacity .2s,transform .2s;z-index:9999}
#ost-s1 .ost-s1-toast.ost-s1-show{opacity:1;transform:translate(-50%,0)}
@container (min-width:861px){
#ost-s1 h2.ost-s1-title{white-space:nowrap}
}
@container (max-width:860px){
#ost-s1 .ost-s1-head{flex-direction:column;align-items:flex-start}
#ost-s1 .ost-s1-pills{justify-content:flex-start}
#ost-s1 .ost-s1-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@container (max-width:600px){
#ost-s1 .ost-s1-card{border-radius:18px}
#ost-s1 .ost-s1-head{padding:22px 18px 18px}
#ost-s1 .ost-s1-kpis{padding:16px 18px 2px;gap:10px}
#ost-s1 .ost-s1-kpi{padding:13px 14px}
#ost-s1 .ost-s1-kpi-v{font-size:23px}
#ost-s1 .ost-s1-controls{padding:14px 18px 12px}
#ost-s1 .ost-s1-search{flex-basis:100%}
#ost-s1 select.ost-s1-select{flex:1 1 140px;min-width:0;width:auto}
#ost-s1 button.ost-s1-btn{flex:1 1 120px}
#ost-s1 .ost-s1-count{padding:0 18px 10px}
#ost-s1 table.ost-s1-table th:first-child,#ost-s1 table.ost-s1-table td:first-child{padding-left:18px}
#ost-s1 table.ost-s1-table th:last-child,#ost-s1 table.ost-s1-table td:last-child{padding-right:18px}
#ost-s1 td.ost-s1-co{max-width:170px}
#ost-s1 .ost-s1-bar{display:none}
#ost-s1 .ost-s1-kpi-s{white-space:normal;font-size:12px;line-height:1.35}
#ost-s1 .ost-s1-kpi-v small{display:block;margin:6px 0 0;font-size:12px}
#ost-s1 table.ost-s1-table{min-width:760px}
#ost-s1 .ost-s1-foot{padding:14px 18px 18px}
}
"""

JS = r"""
(function(){
  var root=document.getElementById('ost-s1'); if(!root||root.__s1init) return; root.__s1init=true;
  var $=function(s){return root.querySelector(s)};
  var data=null;
  try{ data=JSON.parse($('.ost-s1-data').textContent); }catch(e){ data={rows:[]}; }
  var state={q:'',sector:'',sort:'rank',dir:1};
  var view=[];
  var SORT_LABEL={ticker:'ticker',price:'price',ytd:'YTD change',avgvol30:'30-day average volume',mcap:'market cap'};
  var SORT_DEFAULT_DIR={rank:1,ticker:1,price:-1,ytd:1,avgvol30:-1,mcap:-1};
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function fmtVol(v){ if(v==null||v==='') return '\u2013'; v=Number(v); if(v>=1e9) return (v/1e9).toFixed(2)+'B'; if(v>=1e6) return (v/1e6).toFixed(2)+'M'; if(v>=1e3) return (v/1e3).toFixed(1)+'K'; return String(Math.round(v)); }
  function fmtCap(v){ if(v==null||v==='') return '\u2013'; return '$'+fmtVol(v); }
  function fmtPx(v){ return v==null?'\u2013':'$'+Number(v).toFixed(4); }
  function fmtYtd(v){ return v==null?'\u2013':Number(v).toFixed(2)+'%'; }
  function exchShort(e){ return e==='NYSE American'?'NYSE AM':(e||''); }

  function fillStatic(){
    var m=data.matched||data.rows.length, s=data.rows.length;
    $('.ost-s1-asof').textContent='As of '+(data.as_of_label||'latest close')+' close';
    $('.ost-s1-matched').textContent=m+' matched \u00b7 Top '+s+' by liquidity';
    $('.ost-s1-sub').textContent='Top '+s+' most liquid US-listed stocks priced $0.10\u2013$1.00 \u00b7 down >60% in '+((data.as_of||'').slice(0,4)||'2026');
    var k=data.kpis||{};
    $('.ost-s1-k-matched').innerHTML=m+'<small>/ top '+s+' shown</small>';
    $('.ost-s1-k-price').textContent=k.median_price!=null?'$'+Number(k.median_price).toFixed(4):'\u2013';
    $('.ost-s1-k-ytd').textContent=k.median_ytd!=null?Number(k.median_ytd).toFixed(2)+'%':'\u2013';
    $('.ost-s1-k-liq').textContent=k.most_liquid?k.most_liquid.ticker:'\u2013';
    $('.ost-s1-k-liqs').textContent=k.most_liquid?fmtVol(k.most_liquid.avgvol30)+' avg shares / day (30D)':'';
    $('.ost-s1-foot-upd').textContent='Updated '+(data.updated_label||'');
    var sel=$('.ost-s1-sector'), cur=state.sector, counts={};
    data.rows.forEach(function(r){ if(r.sector) counts[r.sector]=(counts[r.sector]||0)+1; });
    var opts=Object.keys(counts).sort();
    sel.innerHTML='<option value="">All sectors ('+s+')</option>'+opts.map(function(o){return '<option value="'+esc(o)+'">'+esc(o)+' ('+counts[o]+')</option>'}).join('');
    sel.value=cur;
  }
  function apply(){
    var q=state.q.trim().toLowerCase();
    view=data.rows.filter(function(r){
      if(state.sector && r.sector!==state.sector) return false;
      if(!q) return true;
      return (r.ticker+' '+(r.name||'')+' '+(r.sector||'')+' '+(r.exchange||'')).toLowerCase().indexOf(q)!==-1;
    });
    var key=state.sort==='rank'?'rank':state.sort, d=state.dir;
    view.sort(function(a,b){
      var x=a[key], y=b[key];
      if(typeof x==='string'||typeof y==='string'){ x=String(x||'').toLowerCase(); y=String(y||'').toLowerCase(); return x<y?-d:x>y?d:0; }
      if(x==null&&y==null) return a.rank-b.rank;
      if(x==null) return 1; if(y==null) return -1;
      return (x-y)*d || (a.rank-b.rank);
    });
    render();
  }
  function render(){
    var tb=$('.ost-s1-body'), h='';
    var maxDrop=Math.max.apply(null,data.rows.map(function(r){return Math.abs(r.ytd||0)}).concat([60]));
    view.forEach(function(r){
      var w=Math.max(4,Math.min(100,Math.abs(r.ytd||0)/maxDrop*100));
      h+='<tr>'
        +'<td class="ost-s1-rank">'+r.rank+'</td>'
        +'<td><div class="ost-s1-tk"><span class="ost-s1-sym" data-t="'+esc(r.ticker)+'" title="Copy '+esc(r.ticker)+'">'+esc(r.ticker)+'</span>'
        +'<span class="ost-s1-badge">'+esc(exchShort(r.exchange))+'</span>'
        +(r.type==='ADR'?'<span class="ost-s1-badge ost-s1-adr">ADR</span>':'')
        +(r.new2026?'<span class="ost-s1-badge ost-s1-ipo">2026 IPO</span>':'')
        +'</div></td>'
        +'<td class="ost-s1-co" title="'+esc(r.name)+'">'+esc(r.name)+'</td>'
        +'<td class="ost-s1-num ost-s1-px">'+fmtPx(r.price)+'</td>'
        +'<td class="ost-s1-num ost-s1-ytd"><div class="ost-s1-ytdwrap"><span class="ost-s1-bar"><i style="width:'+w.toFixed(1)+'%"></i></span><span class="ost-s1-ytdpill">'+fmtYtd(r.ytd)+'</span></div></td>'
        +'<td class="ost-s1-num ost-s1-vol">'+fmtVol(r.avgvol30)+'</td>'
        +'<td class="ost-s1-num ost-s1-mc">'+fmtCap(r.mcap)+'</td>'
        +'<td class="ost-s1-sec">'+esc(r.sector||'\u2013')+'</td>'
        +'</tr>';
    });
    tb.innerHTML=h;
    $('.ost-s1-empty').style.display=view.length?'none':'block';
    var total=data.rows.length;
    $('.ost-s1-count').textContent=(view.length===total?'Showing all '+total+' stocks':'Showing '+view.length+' of '+total+' stocks')+' \u00b7 sorted by '+(state.sort==='rank'?'30-day average volume (rank)':SORT_LABEL[state.sort]);
    root.querySelectorAll('th.ost-s1-sortable').forEach(function(th){
      var on=th.getAttribute('data-sort')===state.sort;
      th.classList.toggle('ost-s1-sorted',on);
      th.querySelector('.ost-s1-arr').textContent=on?(state.dir===1?'\u25b2':'\u25bc'):'';
      th.setAttribute('aria-sort',on?(state.dir===1?'ascending':'descending'):'none');
    });
    var sd=$('.ost-s1-sortsel'), want=state.sort+':'+(SORT_DEFAULT_DIR[state.sort]===state.dir?'d':'x');
    sd.value=[].some.call(sd.options,function(o){return o.value===want})?want:'';
  }

  function toast(msg){ var t=$('.ost-s1-toast'); t.textContent=msg; t.classList.add('ost-s1-show'); clearTimeout(t._h); t._h=setTimeout(function(){t.classList.remove('ost-s1-show')},1800); }
  function copyText(txt){
    if(navigator.clipboard&&window.isSecureContext){ return navigator.clipboard.writeText(txt); }
    return new Promise(function(res,rej){ var ta=document.createElement('textarea'); ta.value=txt; ta.style.position='fixed'; ta.style.opacity='0'; root.appendChild(ta); ta.select(); try{ document.execCommand('copy')?res():rej(); }catch(e){rej(e)} root.removeChild(ta); });
  }
  function csvCell(v){ v=v==null?'':String(v); return /[",\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v; }

  $('.ost-s1-input').addEventListener('input',function(e){ state.q=e.target.value; apply(); });
  $('.ost-s1-sector').addEventListener('change',function(e){ state.sector=e.target.value; apply(); });
  $('.ost-s1-sortsel').addEventListener('change',function(e){
    var p=e.target.value.split(':'); if(!p[0]) return;
    state.sort=p[0]; var dd=SORT_DEFAULT_DIR[p[0]]||1; state.dir=p[1]==='x'?-dd:dd; apply();
  });
  root.querySelectorAll('th.ost-s1-sortable').forEach(function(th){
    th.addEventListener('click',function(){
      var s=th.getAttribute('data-sort');
      if(state.sort===s){ state.dir=-state.dir; } else { state.sort=s; state.dir=SORT_DEFAULT_DIR[s]||1; }
      apply();
    });
  });
  $('.ost-s1-copy').addEventListener('click',function(){
    copyText(view.map(function(r){return r.ticker}).join(', ')).then(function(){ toast('Copied '+view.length+' tickers'); },function(){ toast('Copy failed'); });
  });
  $('.ost-s1-body').addEventListener('click',function(e){
    var el=e.target.closest?e.target.closest('.ost-s1-sym'):null; if(!el) return;
    var t=el.getAttribute('data-t'); if(t) copyText(t).then(function(){ toast('Copied '+t); },function(){});
  });
  $('.ost-s1-dl').addEventListener('click',function(){
    var head=['Rank','Ticker','Company','Exchange','Type','Price ($)','YTD Change (%)','30D Avg Volume','Market Cap ($)','Sector','As Of'];
    var lines=[head.join(',')].concat(view.map(function(r){
      return [r.rank,r.ticker,r.name,r.exchange,r.type,r.price,r.ytd,r.avgvol30==null?'':Math.round(r.avgvol30),r.mcap==null?'':Math.round(r.mcap),r.sector,data.as_of||''].map(csvCell).join(',');
    }));
    var blob=new Blob(['\ufeff'+lines.join('\n')],{type:'text/csv;charset=utf-8'});
    var a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download='oddstocktrader-sub1-screener-'+(data.as_of||'latest')+'.csv';
    root.appendChild(a); a.click(); setTimeout(function(){ URL.revokeObjectURL(a.href); root.removeChild(a); },500);
    toast('Downloaded '+view.length+' rows');
  });

  fillStatic(); apply();

  var url=root.getAttribute('data-json-url');
  if(url){
    fetch(url+(url.indexOf('?')===-1?'?':'&')+'t='+Date.now(),{cache:'no-store'})
      .then(function(r){ if(!r.ok) throw new Error('HTTP '+r.status); return r.json(); })
      .then(function(d){ if(d&&Array.isArray(d.rows)&&d.rows.length){ data=d; state.sector=''; fillStatic(); apply(); root.setAttribute('data-source','live-json'); } })
      .catch(function(){ root.setAttribute('data-source','embedded'); });
  }
})();
"""

FRAGMENT = """<!-- ============================================================
  OddStockTrader - Sub-$1 Stocks Down 60%+ YTD screener
  Paste this whole block into a Ghost HTML card.
  All CSS/JS is scoped to #ost-s1 / .ost-s1-* so nothing leaks into the theme.
  Data is embedded below. Optional: add data-json-url="https://.../sub1-screener.json"
  on the screener <section> root tag to auto-load a hosted JSON instead.
  Generated {generated} by update_sub1_screener.py
============================================================= -->
<section id="ost-s1" class="kg-width-wide" aria-label="Sub-$1 stocks down 60%+ YTD screener"{json_attr}>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500;700&display=swap">
<style>{css}</style>
<div class="ost-s1-card">
  <div class="ost-s1-head">
    <div>
      <p class="ost-s1-brand"><b><i>odd</i>stocktrader</b><span>&middot;</span><span>Nightly Screener</span></p>
      <h2 class="ost-s1-title">Sub-$1 Stocks Down 60%+ <span class="ost-s1-nw">YTD</span></h2>
      <p class="ost-s1-sub">{subtitle}</p>
    </div>
    <div class="ost-s1-pills">
      <span class="ost-s1-pill ost-s1-live"><span class="ost-s1-dot"></span><span class="ost-s1-asof">As of {asof} close</span></span>
      <span class="ost-s1-pill ost-s1-matched">{matched} matched &middot; Top {shown} by liquidity</span>
    </div>
  </div>
  <div class="ost-s1-kpis">
    <div class="ost-s1-kpi"><div class="ost-s1-kpi-l">Total Matched</div><div class="ost-s1-kpi-v ost-s1-k-matched">{matched}<small>/ top {shown} shown</small></div><div class="ost-s1-kpi-s">$0.10 &lt; price &lt; $1.00 &middot; YTD &lt; &minus;60%</div></div>
    <div class="ost-s1-kpi"><div class="ost-s1-kpi-l">Median Price</div><div class="ost-s1-kpi-v ost-s1-k-price">{medpx}</div><div class="ost-s1-kpi-s">Across the top {shown} shown</div></div>
    <div class="ost-s1-kpi"><div class="ost-s1-kpi-l">Median YTD</div><div class="ost-s1-kpi-v ost-s1-neg ost-s1-k-ytd">{medytd}</div><div class="ost-s1-kpi-s">Across the top {shown} shown</div></div>
    <div class="ost-s1-kpi"><div class="ost-s1-kpi-l">Most Liquid</div><div class="ost-s1-kpi-v ost-s1-k-liq">{liq}</div><div class="ost-s1-kpi-s ost-s1-k-liqs">{liqs}</div></div>
  </div>
  <div class="ost-s1-controls">
    <label class="ost-s1-search"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg><input class="ost-s1-input" type="search" placeholder="Search ticker, company, sector" aria-label="Search ticker, company or sector"></label>
    <select class="ost-s1-select ost-s1-sector" aria-label="Filter by sector"><option value="">All sectors</option></select>
    <select class="ost-s1-select ost-s1-sortsel" aria-label="Sort by" title="Sort by">
      <option value="" disabled hidden>Sort: Custom</option>
      <option value="rank:d">Sort: Liquidity</option>
      <option value="ticker:d">Sort: Ticker A&ndash;Z</option>
      <option value="price:d">Sort: Price high &rarr; low</option>
      <option value="price:x">Sort: Price low &rarr; high</option>
      <option value="ytd:d">Sort: YTD worst first</option>
      <option value="ytd:x">Sort: YTD best first</option>
      <option value="avgvol30:d">Sort: 30D volume high &rarr; low</option>
      <option value="mcap:d">Sort: Market cap high &rarr; low</option>
      <option value="mcap:x">Sort: Market cap low &rarr; high</option>
    </select>
    <button type="button" class="ost-s1-btn ost-s1-primary ost-s1-copy"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/></svg>Copy Tickers</button>
    <button type="button" class="ost-s1-btn ost-s1-dl"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11"/><path d="M7 10l5 5 5-5"/><path d="M5 20h14"/></svg>Download CSV</button>
  </div>
  <div class="ost-s1-count"></div>
  <div class="ost-s1-tablewrap">
    <table class="ost-s1-table">
      <thead><tr>
        <th class="ost-s1-sortable" data-sort="rank">#<span class="ost-s1-arr"></span></th>
        <th class="ost-s1-sortable" data-sort="ticker">Ticker<span class="ost-s1-arr"></span></th>
        <th>Company</th>
        <th class="ost-s1-num ost-s1-sortable" data-sort="price">Price<span class="ost-s1-arr"></span></th>
        <th class="ost-s1-num ost-s1-sortable" data-sort="ytd">YTD %<span class="ost-s1-arr"></span></th>
        <th class="ost-s1-num ost-s1-sortable" data-sort="avgvol30">30D Avg Vol<span class="ost-s1-arr"></span></th>
        <th class="ost-s1-num ost-s1-sortable" data-sort="mcap">Market Cap<span class="ost-s1-arr"></span></th>
        <th>Sector</th>
      </tr></thead>
      <tbody class="ost-s1-body">{noscript_rows}</tbody>
    </table>
    <div class="ost-s1-empty">No stocks match your search.</div>
  </div>
  <div class="ost-s1-foot">
    <span>Source: TradingView Scanner, cross-checked vs CNBC / Yahoo Finance split-adjusted daily bars &middot; NASDAQ, NYSE, NYSE American common stocks &amp; ADRs &middot; Not financial advice.</span>
    <span class="ost-s1-foot-upd">Updated {updated}</span>
  </div>
</div>
<div class="ost-s1-toast" role="status" aria-live="polite"></div>
<script type="application/json" class="ost-s1-data">{payload}</script>
<script>{js}</script>
</section>
<!-- ====================== END OddStockTrader sub-$1 screener ====================== -->
"""

STANDALONE_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sub-$1 Stocks Down 60%+ YTD &middot; OddStockTrader</title>
<meta name="robots" content="noindex">
<style>html,body{margin:0;background:#0F1115;color:#E8EAED}body{padding:32px 24px 48px;font-family:Inter,system-ui,sans-serif}@media (max-width:600px){body{padding:16px 12px 32px}}</style>
</head>
<body>
"""


def fmt_vol(v):
    if v is None:
        return "\u2013"
    if v >= 1e9:
        return "%.2fB" % (v / 1e9)
    if v >= 1e6:
        return "%.2fM" % (v / 1e6)
    if v >= 1e3:
        return "%.1fK" % (v / 1e3)
    return str(round(v))


def noscript_rows(p):
    e = html.escape
    out = []
    mx = max([abs(r["ytd"] or 0) for r in p["rows"]] + [60])
    for r in p["rows"]:
        w = max(4, min(100, abs(r["ytd"] or 0) / mx * 100))
        ex = "NYSE AM" if r["exchange"] == "NYSE American" else r["exchange"]
        badges = '<span class="ost-s1-badge">%s</span>' % e(ex)
        if r["type"] == "ADR":
            badges += '<span class="ost-s1-badge ost-s1-adr">ADR</span>'
        if r["new2026"]:
            badges += '<span class="ost-s1-badge ost-s1-ipo">2026 IPO</span>'
        mc = "\u2013" if r["mcap"] is None else "$" + fmt_vol(r["mcap"])
        out.append(
            '<tr><td class="ost-s1-rank">%d</td>'
            '<td><div class="ost-s1-tk"><span class="ost-s1-sym" data-t="%s">%s</span>%s</div></td>'
            '<td class="ost-s1-co" title="%s">%s</td>'
            '<td class="ost-s1-num ost-s1-px">$%.4f</td>'
            '<td class="ost-s1-num ost-s1-ytd"><div class="ost-s1-ytdwrap"><span class="ost-s1-bar"><i style="width:%.1f%%"></i></span><span class="ost-s1-ytdpill">%.2f%%</span></div></td>'
            '<td class="ost-s1-num ost-s1-vol">%s</td>'
            '<td class="ost-s1-num ost-s1-mc">%s</td>'
            '<td class="ost-s1-sec">%s</td></tr>' % (
                r["rank"], e(r["ticker"]), e(r["ticker"]), badges, e(r["name"] or ""), e(r["name"] or ""),
                r["price"], w, r["ytd"], fmt_vol(r["avgvol30"]), mc, e(r["sector"] or "\u2013")))
    return "\n".join(out)


def render_html(p, out_dir, json_url=None):
    k = p["kpis"]
    year = (p["as_of"] or "2026")[:4]
    payload = json.dumps(p, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    frag = FRAGMENT.format(
        generated=p["updated_label"], css=CSS, js=JS, payload=payload,
        json_attr=(' data-json-url="%s"' % html.escape(json_url)) if json_url else "",
        subtitle="Top %d most liquid US-listed stocks priced $0.10&ndash;$1.00 &middot; down &gt;60%% in %s" % (p["shown"], year),
        asof=html.escape(p["as_of_label"]), matched=p["matched"], shown=p["shown"],
        medpx=("$%.4f" % k["median_price"]) if k["median_price"] is not None else "\u2013",
        medytd=("%.2f%%" % k["median_ytd"]) if k["median_ytd"] is not None else "\u2013",
        liq=html.escape(k["most_liquid"]["ticker"]) if k["most_liquid"] else "\u2013",
        liqs=(fmt_vol(k["most_liquid"]["avgvol30"]) + " avg shares / day (30D)") if k["most_liquid"] else "",
        updated=html.escape(p["updated_label"]),
        noscript_rows=noscript_rows(p),
    )
    full = STANDALONE_HEAD + frag + "\n</body>\n</html>\n"
    with open(os.path.join(out_dir, "oddstocktrader-sub1-screener.html"), "w") as f:
        f.write(full)
    with open(os.path.join(out_dir, "oddstocktrader-sub1-screener.ghost.html"), "w") as f:
        f.write(frag + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="pull fresh data from TradingView + CNBC/Yahoo")
    ap.add_argument("--from-csv", help="render from this CSV")
    ap.add_argument("--out-dir", default=HERE)
    ap.add_argument("--json-url", help="optional hosted JSON URL to bake into data-json-url")
    ap.add_argument("--min-rows", type=int, default=50, help="refresh sanity floor; abort if fewer match")
    ap.add_argument("--json-only", action="store_true",
                    help="write only sub1-screener.json (skip CSV and HTML artifacts)")
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    latest = os.path.join(a.out_dir, "latest.csv")

    if a.refresh:
        try:
            rows, as_of, dropped = refresh()
        except Exception as e:
            log("REFRESH FAILED: %s; existing outputs left untouched" % e); sys.exit(2)
        if len(rows) < a.min_rows:
            log("REFRESH ABORTED: only %d matched (< %d); existing outputs left untouched" % (len(rows), a.min_rows)); sys.exit(3)
        dated = os.path.join(a.out_dir, "sub1_down60_ytd_%s.csv" % as_of.isoformat())
        if not a.json_only:
            write_csv(dated, rows)
            shutil.copyfile(dated, latest)
            with open(os.path.join(a.out_dir, "last_refresh_dropped.json"), "w") as f:
                json.dump([{"ticker": t, "reason": why} for t, why in dropped], f, indent=1)
        note = "TradingView Scanner + CNBC/Yahoo split-adjusted cross-check (live refresh)"
        src = dated if not a.json_only else "live refresh"
    else:
        src = a.from_csv
        if not src:
            if os.path.exists(latest):
                src = latest
            else:
                c = sorted(glob.glob("/workspace/research/sub1_down60_ytd_*.csv"))
                if not c:
                    log("No CSV found; run with --refresh or --from-csv"); sys.exit(1)
                src = c[-1]
        rows, as_of = load_csv(src)
        if as_of is None:
            as_of = last_completed_session()
        if not a.json_only and os.path.abspath(src) != os.path.abspath(latest):
            shutil.copyfile(src, latest)
        note = "Rendered from %s" % os.path.basename(src)

    p = build_payload(rows, as_of, note)
    with open(os.path.join(a.out_dir, "sub1-screener.json"), "w") as f:
        json.dump(p, f, indent=1, ensure_ascii=False)
    html_path = None
    if not a.json_only:
        render_html(p, a.out_dir, a.json_url)
        html_path = os.path.join(a.out_dir, "oddstocktrader-sub1-screener.html")
    print(json.dumps({"mode": "refresh" if a.refresh else "csv", "source": src, "as_of": p["as_of"],
                      "matched": p["matched"], "shown": p["shown"], "kpis": p["kpis"],
                      "html": html_path,
                      "json": os.path.join(a.out_dir, "sub1-screener.json")}, indent=1))


if __name__ == "__main__":
    main()
