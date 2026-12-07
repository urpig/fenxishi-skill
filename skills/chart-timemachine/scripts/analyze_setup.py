#!/usr/bin/env python3
"""Universal Live Market Fetcher + 10,000x Time Machine Replay + Setup Backtester.

Pure Python 3 standard library (zero pip dependencies).
Supports:
  - Crypto 24/7 via OKX public v5 API (e.g. BTC/USDT, ETH-USDT, SOLUSDT)
  - US Stocks, Taiwan Stocks, Futures, ETFs, FX via Yahoo Finance chart API
    (e.g. TSLA, NVDA, 2330.TW, 2330, NQ=F, GC=F, SPY)
  - Both LONG and SHORT setups
  - 10,000x time-of-day bootstrap Monte Carlo simulation (conservative stop-first rule)
  - Historical similar-regime setup backtesting on real past bars
  - SL / TP sensitivity grid optimization to maximize Expected R
"""

import argparse
import concurrent.futures
import datetime as dt
import gzip
import json
import math
import random
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; chart-timemachine/1.0)"
CRYPTO_QUOTES = ("USDT", "USDC", "USD", "BTC", "ETH")


def http_get_json(url, timeout=10):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def resolve_market_symbol(symbol, market="auto"):
    """Normalize user symbol into ('crypto'|'yahoo', normalized_symbol)."""
    s = symbol.strip().upper()
    if market == "crypto":
        s = s.replace("/", "-")
        if "-" not in s:
            for q in CRYPTO_QUOTES:
                if s.endswith(q) and len(s) > len(q):
                    s = f"{s[:-len(q)]}-{q}"
                    break
        return ("crypto", s)
    if market == "yahoo":
        if re.fullmatch(r"\d{4,6}", s):
            s = f"{s}.TW"
        return ("yahoo", s)

    # Auto-detect
    if "/" in s:
        base, quote = s.split("/", 1)
        return ("crypto", f"{base}-{quote}")
    if re.fullmatch(r"\d{4,6}", s):
        return ("yahoo", f"{s}.TW")
    if s.endswith((".TW", ".TWO", "=F", "=X")):
        return ("yahoo", s)
    if "-" in s:
        parts = s.split("-")
        if len(parts) >= 2 and parts[1] in ("USDT", "USDC", "SWAP"):
            return ("crypto", f"{parts[0]}-{parts[1]}")
    for q in ("USDT", "USDC"):
        if s.endswith(q) and len(s) > len(q):
            return ("crypto", f"{s[:-len(q)]}-{q}")
    return ("yahoo", s)


def interval_seconds(interval):
    mapping = {
        "1m": 60,
        "5m": 300,
        "15m": 900,
        "30m": 1800,
        "1h": 3600,
        "4h": 14400,
        "1d": 86400,
    }
    if interval not in mapping:
        raise ValueError(f"Unsupported interval '{interval}'. Choose from {list(mapping)}")
    return mapping[interval]


def fetch_okx_bars(inst_id, interval="5m", target_bars=4500):
    """Fetch live quote + historical closed candles from OKX public v5 API."""
    bar_map = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "4h": "4H", "1d": "1D"}
    okx_bar = bar_map.get(interval, "5m")
    step_ms = interval_seconds(interval) * 1000

    live_price = None
    try:
        tk = http_get_json(f"https://www.okx.com/api/v5/market/ticker?instId={urllib.parse.quote(inst_id)}")
        if tk.get("data"):
            live_price = float(tk["data"][0]["last"])
    except Exception:
        pass

    first = http_get_json(
        f"https://www.okx.com/api/v5/market/candles?instId={urllib.parse.quote(inst_id)}&bar={okx_bar}&limit=300"
    )
    rows = first.get("data") or []
    if not rows:
        raise RuntimeError(f"OKX returned no candles for {inst_id}")

    oldest_ms = int(rows[-1][0])
    pages_needed = max(0, math.ceil((target_bars - len(rows)) / 100))
    pages_needed = min(pages_needed, 45)  # cap at ~4,800 bars (~16.6 days of 5m or 50 days of 15m)

    def fetch_page(page_idx):
        after_ts = oldest_ms - page_idx * 100 * step_ms
        url = (
            f"https://www.okx.com/api/v5/market/history-candles"
            f"?instId={urllib.parse.quote(inst_id)}&bar={okx_bar}&limit=100&after={after_ts}"
        )
        try:
            res = http_get_json(url, timeout=8)
            return res.get("data") or []
        except Exception:
            return []

    if pages_needed > 0:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for chunk in ex.map(fetch_page, range(pages_needed)):
                rows.extend(chunk)

    by_ts = {}
    for r in rows:
        # r = [ts_ms, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
        confirm = str(r[8]) if len(r) > 8 else "1"
        if confirm == "0":
            if live_price is None:
                live_price = float(r[4])
            continue
        ts_sec = int(r[0]) // 1000
        by_ts[ts_sec] = {
            "ts": ts_sec,
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
        }

    bars = [by_ts[k] for k in sorted(by_ts)]
    if live_price is None and bars:
        live_price = bars[-1]["close"]
    return bars, live_price, f"OKX ({inst_id})"


def fetch_yahoo_bars(symbol, interval="5m"):
    """Fetch historical candles + live regularMarketPrice from Yahoo Finance v8."""
    yf_interval_map = {
        "1m": ("7d", "1m"),
        "5m": ("60d", "5m"),
        "15m": ("60d", "15m"),
        "30m": ("60d", "30m"),
        "1h": ("730d", "60m"),
        "4h": ("730d", "60m"),
        "1d": ("5y", "1d"),
    }
    rng, yf_int = yf_interval_map.get(interval, ("60d", "5m"))
    last_err = None
    data = None
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{urllib.parse.quote(symbol)}?range={rng}&interval={yf_int}&includePrePost=false"
        try:
            data = http_get_json(url, timeout=10)
            break
        except Exception as e:
            last_err = e
    if not data or not data.get("chart", {}).get("result"):
        raise RuntimeError(f"Yahoo Finance failed for {symbol}: {last_err}")

    res = data["chart"]["result"][0]
    meta = res.get("meta", {})
    live_price = meta.get("regularMarketPrice")
    timestamps = res.get("timestamp") or []
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    bars = []
    now_sec = int(dt.datetime.now(dt.timezone.utc).timestamp())
    step = interval_seconds("1h" if interval == "4h" else interval)
    for i, ts in enumerate(timestamps):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = vols[i] if i < len(vols) else 0
        if None in (o, h, l, c) or c <= 0:
            continue
        # Skip an actively forming bar
        if now_sec - ts < step and i == len(timestamps) - 1:
            if live_price is None:
                live_price = float(c)
            continue
        bars.append(
            {
                "ts": int(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v or 0.0),
            }
        )

    if interval == "4h" and bars:
        bars = resample_bars(bars, 14400)

    if live_price is None and bars:
        live_price = bars[-1]["close"]
    return bars, float(live_price), f"Yahoo Finance ({meta.get('symbol', symbol)})"


def resample_bars(bars, bucket_sec):
    grouped = {}
    for b in bars:
        k = (b["ts"] // bucket_sec) * bucket_sec
        if k not in grouped:
            grouped[k] = dict(b, ts=k)
        else:
            g = grouped[k]
            g["high"] = max(g["high"], b["high"])
            g["low"] = min(g["low"], b["low"])
            g["close"] = b["close"]
            g["volume"] += b["volume"]
    return [grouped[k] for k in sorted(grouped)]


def fetch_bars(symbol, market="auto", interval="5m", target_bars=4500):
    mkt, norm = resolve_market_symbol(symbol, market)
    if mkt == "crypto":
        try:
            return fetch_okx_bars(norm, interval=interval, target_bars=target_bars)
        except Exception:
            yf_sym = norm.replace("-USDT", "-USD").replace("-USDC", "-USD")
            return fetch_yahoo_bars(yf_sym, interval=interval)
    return fetch_yahoo_bars(norm, interval=interval)


def ema_series(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def rsi_series(closes, period=14):
    n = len(closes)
    if n == 0:
        return []
    out = [50.0] * n
    if n <= period:
        return out
    gains = []
    losses = []
    for i in range(1, period + 1):
        ch = closes[i] - closes[i - 1]
        gains.append(max(ch, 0.0))
        losses.append(max(-ch, 0.0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    for i in range(period + 1, n):
        ch = closes[i] - closes[i - 1]
        g = max(ch, 0.0)
        l = max(-ch, 0.0)
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    return out


def atr_series(bars, period=14):
    n = len(bars)
    if n == 0:
        return []
    trs = [bars[0]["high"] - bars[0]["low"]]
    for i in range(1, n):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = [trs[0]] * n
    if n <= period:
        avg = sum(trs) / n
        return [avg] * n
    avg = sum(trs[:period]) / period
    out[period - 1] = avg
    for i in range(period, n):
        avg = (avg * (period - 1) + trs[i]) / period
        out[i] = avg
    return out


def compute_indicators(bars, live_price=None):
    if len(bars) < 20:
        raise ValueError(f"Need at least 20 historical bars, got {len(bars)}")
    closes = [b["close"] for b in bars]
    ema20 = ema_series(closes, 20)
    ema50 = ema_series(closes, 50)
    ema200 = ema_series(closes, 200)
    rsi14 = rsi_series(closes, 14)
    atr14 = atr_series(bars, 14)

    last_price = float(live_price if live_price is not None else closes[-1])
    recent = bars[-min(len(bars), 288) :]
    vwap_num = sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"] for b in recent)
    vwap_den = sum(b["volume"] for b in recent)
    vwap = vwap_num / vwap_den if vwap_den > 0 else last_price

    # 5-bar fractal swing highs & lows over last 300 bars
    look = bars[-min(len(bars), 300) :]
    swing_highs = []
    swing_lows = []
    for i in range(5, len(look) - 5):
        h = look[i]["high"]
        l = look[i]["low"]
        if all(h >= look[j]["high"] for j in range(i - 5, i + 6) if j != i):
            swing_highs.append(h)
        if all(l <= look[j]["low"] for j in range(i - 5, i + 6) if j != i):
            swing_lows.append(l)

    resistances = sorted({round(x, 6) for x in swing_highs if x > last_price})[:4]
    supports = sorted({round(x, 6) for x in swing_lows if x < last_price}, reverse=True)[:4]

    return {
        "live_price": last_price,
        "last_close": closes[-1],
        "ema20": ema20[-1],
        "ema50": ema50[-1],
        "ema200": ema200[-1],
        "rsi14": rsi14[-1],
        "atr14": atr14[-1],
        "atr_pct": (atr14[-1] / last_price) * 100.0 if last_price else 0.0,
        "vwap_recent": vwap,
        "recent_high": max(b["high"] for b in recent),
        "recent_low": min(b["low"] for b in recent),
        "supports": supports,
        "resistances": resistances,
        "_series": {
            "ema20": ema20,
            "ema50": ema50,
            "rsi14": rsi14,
            "atr14": atr14,
        },
    }


def validate_plan(side, entry, stop, target):
    side = side.lower()
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'")
    if entry <= 0 or stop <= 0 or target <= 0:
        raise ValueError("entry, stop, and target must all be positive")
    if side == "long":
        if stop >= entry:
            raise ValueError(f"Long stop ({stop}) must be strictly below entry ({entry})")
        if target <= entry:
            raise ValueError(f"Long target ({target}) must be strictly above entry ({entry})")
    else:
        if stop <= entry:
            raise ValueError(f"Short stop ({stop}) must be strictly above entry ({entry})")
        if target >= entry:
            raise ValueError(f"Short target ({target}) must be strictly below entry ({entry})")


def round_like(val, ref):
    if ref >= 1000:
        return round(val, 2)
    if ref >= 10:
        return round(val, 2)
    if ref >= 1:
        return round(val, 4)
    return round(val, 6)


def build_or_complete_plan(ctx, side="long", entry=None, stop=None, target=None, default_rr=2.0):
    """Validate or auto-propose missing entry/stop/target using ATR + swing pivots."""
    side = side.lower()
    e = float(entry) if entry is not None else float(ctx["live_price"])
    atr = max(ctx["atr14"], e * 0.002)

    auto_notes = []
    if stop is None:
        if side == "long":
            # Prefer nearest swing support minus 0.3 ATR if within [0.8 ATR, 3.0 ATR], else 1.5 ATR
            cand = e - 1.5 * atr
            for sup in ctx["supports"]:
                buffered = sup - 0.25 * atr
                if 0.7 * atr <= (e - buffered) <= 3.2 * atr:
                    cand = buffered
                    auto_notes.append(f"Auto stop placed below swing support {round_like(sup, e)}")
                    break
            else:
                auto_notes.append("Auto stop placed at 1.5x ATR(14) below entry")
            s = round_like(cand, e)
        else:
            cand = e + 1.5 * atr
            for res in ctx["resistances"]:
                buffered = res + 0.25 * atr
                if 0.7 * atr <= (buffered - e) <= 3.2 * atr:
                    cand = buffered
                    auto_notes.append(f"Auto stop placed above swing resistance {round_like(res, e)}")
                    break
            else:
                auto_notes.append("Auto stop placed at 1.5x ATR(14) above entry")
            s = round_like(cand, e)
    else:
        s = float(stop)

    risk = abs(e - s)
    if target is None:
        t = round_like(e + default_rr * risk if side == "long" else e - default_rr * risk, e)
        auto_notes.append(f"Auto target set at {default_rr}R")
    else:
        t = float(target)

    validate_plan(side, e, s, t)
    risk = abs(e - s)
    reward = abs(t - e)
    rr = reward / risk
    sl_atr = risk / atr if atr > 0 else 0.0

    warnings = []
    if sl_atr < 0.6:
        warnings.append(
            f"Stop distance is only {sl_atr:.2f}x ATR(14) — high risk of getting wicked out by normal noise."
        )
    elif sl_atr > 4.5:
        warnings.append(
            f"Stop distance is wide ({sl_atr:.2f}x ATR(14)) — requires smaller position size and longer holding time."
        )
    if rr < 1.0:
        warnings.append(
            f"Reward:Risk is {rr:.2f}R (< 1.0R), requiring > {100.0 / (1.0 + rr):.1f}% win rate just to break even."
        )

    return {
        "side": side,
        "entry": e,
        "stop": s,
        "target": t,
        "risk_per_unit": round_like(risk, e),
        "risk_pct": round((risk / e) * 100.0, 3),
        "reward_per_unit": round_like(reward, e),
        "reward_pct": round((reward / e) * 100.0, 3),
        "reward_risk": round(rr, 3),
        "stop_in_atr": round(sl_atr, 2),
        "auto_notes": auto_notes,
        "warnings": warnings,
    }


def simulate_single_path(ratios, side, entry, stop, target):
    """Step bar-by-bar through `(ro, rh, rl, rc)` ratios.

    Conservative rule: if a bar's range touches BOTH stop and target,
    stop is checked first and wins (-1.0R).
    """
    risk = abs(entry - stop)
    price = float(entry)
    if side == "long":
        for _ro, rh, rl, rc in ratios:
            h = price * rh
            l = price * rl
            c = price * rc
            if l <= stop:
                return ("stop", -1.0, stop)
            if h >= target:
                return ("target", (target - entry) / risk, target)
            price = c
        return ("neither", (price - entry) / risk, price)
    else:
        for _ro, rh, rl, rc in ratios:
            h = price * rh
            l = price * rl
            c = price * rc
            if h >= stop:
                return ("stop", -1.0, stop)
            if l <= target:
                return ("target", (entry - target) / risk, target)
            price = c
        return ("neither", (entry - price) / risk, price)


def build_ratio_pool(bars):
    """Build time-of-day bucketed intrabar ratios `(o/pc, h/pc, l/pc, c/pc)`."""
    if len(bars) < 20:
        raise ValueError("Not enough bars to build Monte Carlo ratio pool")
    diffs = [bars[i]["ts"] - bars[i - 1]["ts"] for i in range(1, len(bars)) if bars[i]["ts"] > bars[i - 1]["ts"]]
    med_step = statistics.median(diffs) if diffs else 300
    buckets_per_day = max(1, int(round(86400 / med_step)))

    buckets = {}
    all_ratios = []
    for i in range(1, len(bars)):
        dt_sec = bars[i]["ts"] - bars[i - 1]["ts"]
        # Exclude overnight / weekend gaps so intraday bars don't inherit overnight jumps
        if dt_sec > med_step * 2.5:
            continue
        pc = bars[i - 1]["close"]
        if pc <= 0:
            continue
        b = bars[i]
        ratio = (b["open"] / pc, b["high"] / pc, b["low"] / pc, b["close"] / pc)
        slot = (b["ts"] // int(med_step)) % buckets_per_day
        buckets.setdefault(slot, []).append(ratio)
        all_ratios.append(ratio)

    if not all_ratios:
        # Fallback if every bar was spaced irregularly
        for i in range(1, len(bars)):
            pc = bars[i - 1]["close"]
            b = bars[i]
            all_ratios.append((b["open"] / pc, b["high"] / pc, b["low"] / pc, b["close"] / pc))

    start_slot = ((bars[-1]["ts"] // int(med_step)) + 1) % buckets_per_day
    return buckets, all_ratios, buckets_per_day, start_slot


def verdict_text(resolved_wr, breakeven_wr, rr, neither_pct, expected_r):
    diff = resolved_wr - breakeven_wr
    if abs(diff) < 5.0:
        base = "Close to a coin flip (接近丟銅板)" if abs(rr - 1.0) < 0.1 else "Close to break-even (接近損益兩平)"
    elif 5.0 <= diff < 15.0:
        base = "Leans toward target (偏向止盈)"
    elif diff >= 15.0:
        base = "Strongly toward target (明顯偏向止盈)"
    elif -15.0 < diff <= -5.0:
        base = "Leans toward stop (偏向止損)"
    else:
        base = "Strongly toward stop (明顯偏向止損)"

    notes = []
    if neither_pct >= 40.0:
        notes.append(f"{neither_pct:.1f}% of replays hit neither within horizon (建議延長觀察週期或縮小目標)")
    if expected_r > 0.05 and diff < 0:
        notes.append("Unresolved paths drift favorably, lifting Expected R positive.")
    elif expected_r < -0.05 and diff > 0:
        notes.append("Unresolved paths drift adversely, pulling Expected R negative.")
    return base, notes


def run_monte_carlo(
    bars,
    side,
    entry,
    stop,
    target,
    horizon_bars=36,
    replays=10000,
    seed=19,
    window=2,
    pool_cache=None,
):
    validate_plan(side, entry, stop, target)
    if pool_cache is None:
        pool_cache = build_ratio_pool(bars)
    buckets, all_ratios, buckets_per_day, start_slot = pool_cache

    # Pre-merge window pools per step k for fast 10,000x simulation
    step_pools = []
    for k in range(horizon_bars):
        slot = (start_slot + k) % buckets_per_day
        merged = []
        for w in range(-window, window + 1):
            merged.extend(buckets.get((slot + w) % buckets_per_day, ()))
        step_pools.append(merged if len(merged) >= 15 else all_ratios)

    rng = random.Random(seed)
    tp_cnt = 0
    sl_cnt = 0
    neither_cnt = 0
    green_cnt = 0
    r_vals = []
    end_prices = []

    for _ in range(replays):
        path = [pool[rng.randrange(len(pool))] for pool in step_pools]
        outcome, r_val, end_p = simulate_single_path(path, side, entry, stop, target)
        r_vals.append(r_val)
        end_prices.append(end_p)
        if outcome == "target":
            tp_cnt += 1
            green_cnt += 1
        elif outcome == "stop":
            sl_cnt += 1
        else:
            neither_cnt += 1
            if r_val > 0:
                green_cnt += 1

    end_prices.sort()
    rr = abs(target - entry) / abs(entry - stop)
    breakeven_wr = 100.0 / (1.0 + rr)
    resolved = tp_cnt + sl_cnt
    resolved_wr = (tp_cnt / resolved * 100.0) if resolved > 0 else 0.0
    tp_pct = round(tp_cnt / replays * 100.0, 2)
    sl_pct = round(sl_cnt / replays * 100.0, 2)
    neither_pct = round(100.0 - tp_pct - sl_pct, 2)
    exp_r = sum(r_vals) / replays

    v_line, v_notes = verdict_text(resolved_wr, breakeven_wr, rr, neither_pct, exp_r)

    def pct_at(p):
        idx = min(len(end_prices) - 1, max(0, int(round(p * (len(end_prices) - 1)))))
        return round_like(end_prices[idx], entry)

    return {
        "replays": replays,
        "seed": seed,
        "horizon_bars": horizon_bars,
        "target_first_pct": tp_pct,
        "stop_first_pct": sl_pct,
        "neither_pct": neither_pct,
        "profitable_at_end_pct": round(green_cnt / replays * 100.0, 2),
        "resolved_winrate_pct": round(resolved_wr, 2),
        "breakeven_winrate_pct": round(breakeven_wr, 2),
        "expected_r": round(exp_r, 3),
        "end_price_percentiles": {
            "p05": pct_at(0.05),
            "p25": pct_at(0.25),
            "p50": pct_at(0.50),
            "p75": pct_at(0.75),
            "p95": pct_at(0.95),
        },
        "verdict": v_line,
        "verdict_notes": v_notes,
    }


def run_historical_setup_backtest(bars, ctx, side, entry, stop, target, horizon_bars=36):
    """Replay the same ATR-scaled SL/TP rule on real past bars with matching regime."""
    validate_plan(side, entry, stop, target)
    s_ema20 = ctx["_series"]["ema20"]
    s_ema50 = ctx["_series"]["ema50"]
    s_rsi = ctx["_series"]["rsi14"]
    s_atr = ctx["_series"]["atr14"]

    cur_above_ema50 = bars[-1]["close"] >= s_ema50[-1]
    cur_above_ema20 = bars[-1]["close"] >= s_ema20[-1]
    cur_rsi = s_rsi[-1]
    cur_atr = max(s_atr[-1], entry * 0.001)

    risk_in_atr = abs(entry - stop) / cur_atr
    reward_in_atr = abs(target - entry) / cur_atr

    start_idx = min(50, max(15, len(bars) // 6))
    end_idx = len(bars) - horizon_bars - 1
    cooldown = max(4, horizon_bars // 3)

    def scan(rsi_tol, strict_ema20):
        indices = []
        i = start_idx
        while i < end_idx:
            above50 = bars[i]["close"] >= s_ema50[i]
            above20 = bars[i]["close"] >= s_ema20[i]
            if above50 == cur_above_ema50 and (not strict_ema20 or above20 == cur_above_ema20):
                if abs(s_rsi[i] - cur_rsi) <= rsi_tol:
                    indices.append(i)
                    i += cooldown
                    continue
            i += 1
        return indices

    matches = scan(rsi_tol=8.0, strict_ema20=True)
    rule_desc = f"Same EMA20/EMA50 alignment + RSI within ±8 of {cur_rsi:.1f}"
    if len(matches) < 12:
        matches = scan(rsi_tol=14.0, strict_ema20=False)
        rule_desc = f"Same EMA50 trend + RSI within ±14 of {cur_rsi:.1f}"

    tp_hits = 0
    sl_hits = 0
    neither = 0
    r_sum = 0.0

    for idx in matches:
        e_hist = bars[idx]["close"]
        atr_hist = max(s_atr[idx], e_hist * 0.001)
        r_dist = risk_in_atr * atr_hist
        t_dist = reward_in_atr * atr_hist
        if side == "long":
            s_hist = e_hist - r_dist
            t_hist = e_hist + t_dist
        else:
            s_hist = e_hist + r_dist
            t_hist = e_hist - t_dist

        # Evaluate chronologically on real subsequent bars
        outcome = "neither"
        r_val = 0.0
        for j in range(idx + 1, idx + 1 + horizon_bars):
            b = bars[j]
            if side == "long":
                if b["low"] <= s_hist:
                    outcome = "stop"
                    r_val = -1.0
                    break
                if b["high"] >= t_hist:
                    outcome = "target"
                    r_val = t_dist / r_dist
                    break
            else:
                if b["high"] >= s_hist:
                    outcome = "stop"
                    r_val = -1.0
                    break
                if b["low"] <= t_hist:
                    outcome = "target"
                    r_val = t_dist / r_dist
                    break
        if outcome == "neither":
            end_c = bars[idx + horizon_bars]["close"]
            r_val = ((end_c - e_hist) if side == "long" else (e_hist - end_c)) / r_dist
            neither += 1
        elif outcome == "target":
            tp_hits += 1
        else:
            sl_hits += 1
        r_sum += r_val

    fires = len(matches)
    resolved = tp_hits + sl_hits
    return {
        "rule": rule_desc,
        "fires": fires,
        "tp_hits": tp_hits,
        "sl_hits": sl_hits,
        "neither": neither,
        "resolved_winrate_pct": round(tp_hits / resolved * 100.0, 2) if resolved > 0 else 0.0,
        "avg_r": round(r_sum / fires, 3) if fires > 0 else 0.0,
    }


def optimize_sl_tp_grid(bars, side, entry, base_stop, horizon_bars=36, replays=2500, seed=19, pool_cache=None):
    """Test nearby SL widths x TP R-multiples and sort by Expected R."""
    if pool_cache is None:
        pool_cache = build_ratio_pool(bars)
    base_risk = abs(entry - base_stop)
    results = []
    for sl_mult in (0.75, 1.0, 1.25, 1.5):
        risk = base_risk * sl_mult
        s = round_like(entry - risk if side == "long" else entry + risk, entry)
        if (side == "long" and s >= entry) or (side == "short" and s <= entry) or s <= 0:
            continue
        for rr in (1.0, 1.5, 2.0, 2.5, 3.0):
            t = round_like(entry + rr * risk if side == "long" else entry - rr * risk, entry)
            if t <= 0:
                continue
            mc = run_monte_carlo(
                bars,
                side=side,
                entry=entry,
                stop=s,
                target=t,
                horizon_bars=horizon_bars,
                replays=replays,
                seed=seed,
                pool_cache=pool_cache,
            )
            results.append(
                {
                    "sl_scale": f"{sl_mult:.2f}x",
                    "stop": s,
                    "target": t,
                    "rr": rr,
                    "target_first_pct": mc["target_first_pct"],
                    "stop_first_pct": mc["stop_first_pct"],
                    "neither_pct": mc["neither_pct"],
                    "resolved_winrate_pct": mc["resolved_winrate_pct"],
                    "breakeven_winrate_pct": mc["breakeven_winrate_pct"],
                    "expected_r": mc["expected_r"],
                }
            )
    results.sort(key=lambda x: x["expected_r"], reverse=True)
    return results


def format_report(symbol, source, interval, bars, ctx, plan, mc, hist, top_grid):
    t_first = dt.datetime.fromtimestamp(bars[0]["ts"], dt.timezone.utc).strftime("%Y-%m-%d")
    t_last = dt.datetime.fromtimestamp(bars[-1]["ts"], dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"=== Chart Time Machine: {symbol} ({plan['side'].upper()}) ===",
        f"Source: {source} | Interval: {interval} | Pool: {len(bars)} bars ({t_first} -> {t_last})",
        "",
        "[1] Live Market & Structure",
        f"  Live Price : {round_like(ctx['live_price'], plan['entry'])}  (Recent High: {round_like(ctx['recent_high'], plan['entry'])}, Low: {round_like(ctx['recent_low'], plan['entry'])})",
        f"  EMAs       : EMA20={round_like(ctx['ema20'], plan['entry'])} | EMA50={round_like(ctx['ema50'], plan['entry'])} | EMA200={round_like(ctx['ema200'], plan['entry'])}",
        f"  Momentum   : RSI(14)={ctx['rsi14']:.1f} | ATR(14)={round_like(ctx['atr14'], plan['entry'])} ({ctx['atr_pct']:.2f}%) | VWAP={round_like(ctx['vwap_recent'], plan['entry'])}",
        f"  Supports   : {ctx['supports'][:3] or 'None nearby'}",
        f"  Resistances: {ctx['resistances'][:3] or 'None nearby'}",
        "",
        "[2] Trade Setup & Risk Geometry",
        f"  Entry      : {plan['entry']}  |  Stop-Loss: {plan['stop']} (-{plan['risk_pct']}%, {plan['stop_in_atr']}x ATR)",
        f"  Target     : {plan['target']} (+{plan['reward_pct']}%)  |  Reward:Risk = {plan['reward_risk']}R (Breakeven WR = {mc['breakeven_winrate_pct']}%)",
    ]
    for n in plan["auto_notes"]:
        lines.append(f"  * Note: {n}")
    for w in plan["warnings"]:
        lines.append(f"  ! Warning: {w}")

    p = mc["end_price_percentiles"]
    lines.extend(
        [
            "",
            f"[3] 10,000x Time Machine Replay (Horizon = {mc['horizon_bars']} bars, Seed = {mc['seed']})",
            f"  Target First : {mc['target_first_pct']}%",
            f"  Stop First   : {mc['stop_first_pct']}%",
            f"  Neither      : {mc['neither_pct']}%   (Profitable at horizon: {mc['profitable_at_end_pct']}%)",
            f"  Resolved WR  : {mc['resolved_winrate_pct']}%  vs  Breakeven Needed: {mc['breakeven_winrate_pct']}%",
            f"  Expected R   : {mc['expected_r']:+.3f}R",
            f"  Horizon Price: 5%={p['p05']} | Median={p['p50']} | 95%={p['p95']}",
            f"  Verdict      : {mc['verdict']}",
        ]
    )
    for vn in mc["verdict_notes"]:
        lines.append(f"                 ({vn})")

    lines.extend(
        [
            "",
            "[4] Real Historical Similar-Setup Backtest",
            f"  Filter       : {hist['rule']}",
            f"  Past Fires   : {hist['fires']}  ->  TP: {hist['tp_hits']} | SL: {hist['sl_hits']} | Neither: {hist['neither']}",
            f"  Real WinRate : {hist['resolved_winrate_pct']}%  |  Real Avg R: {hist['avg_r']:+.3f}R",
        ]
    )

    if top_grid:
        lines.extend(["", "[5] Top Alternative SL/TP Combinations (Ranked by Expected R)"])
        for row in top_grid[:4]:
            lines.append(
                f"  SL {row['stop']} ({row['sl_scale']}) | TP {row['target']} ({row['rr']}R) -> "
                f"TP {row['target_first_pct']}% / SL {row['stop_first_pct']}% | ExpR: {row['expected_r']:+.3f}R"
            )
    return "\n".join(lines)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Live Fetch + 10,000x Time Machine + Setup Backtester")
    ap.add_argument("--symbol", required=True, help="e.g. BTC/USDT, ETH-USDT, TSLA, 2330.TW, NQ=F")
    ap.add_argument("--market", default="auto", choices=["auto", "crypto", "yahoo"])
    ap.add_argument("--side", default="long", choices=["long", "short"])
    ap.add_argument("--interval", default="5m", choices=["1m", "5m", "15m", "30m", "1h", "4h", "1d"])
    ap.add_argument("--entry", type=float, default=None, help="Entry price (defaults to live price)")
    ap.add_argument("--stop", type=float, default=None, help="Stop-loss price (auto-proposed if omitted)")
    ap.add_argument("--target", type=float, default=None, help="Take-profit price (auto-proposed if omitted)")
    ap.add_argument("--rr", type=float, default=2.0, help="Default R multiple when --target omitted")
    ap.add_argument("--horizon-bars", type=int, default=48, help="Forward bars to simulate (default 48 = 4h on 5m)")
    ap.add_argument("--replays", type=int, default=10000, help="Monte Carlo replays (default 10000)")
    ap.add_argument("--seed", type=int, default=19, help="Random seed (default 19)")
    ap.add_argument("--no-optimize", action="store_true", help="Skip SL/TP sensitivity grid")
    ap.add_argument("--json", action="store_true", help="Output structured JSON")
    args = ap.parse_args()

    bars, live_price, source = fetch_bars(args.symbol, market=args.market, interval=args.interval)
    ctx = compute_indicators(bars, live_price=live_price)
    plan = build_or_complete_plan(
        ctx, side=args.side, entry=args.entry, stop=args.stop, target=args.target, default_rr=args.rr
    )
    pool_cache = build_ratio_pool(bars)
    mc = run_monte_carlo(
        bars,
        side=plan["side"],
        entry=plan["entry"],
        stop=plan["stop"],
        target=plan["target"],
        horizon_bars=args.horizon_bars,
        replays=args.replays,
        seed=args.seed,
        pool_cache=pool_cache,
    )
    hist = run_historical_setup_backtest(
        bars,
        ctx,
        side=plan["side"],
        entry=plan["entry"],
        stop=plan["stop"],
        target=plan["target"],
        horizon_bars=args.horizon_bars,
    )
    grid = (
        []
        if args.no_optimize
        else optimize_sl_tp_grid(
            bars,
            side=plan["side"],
            entry=plan["entry"],
            base_stop=plan["stop"],
            horizon_bars=args.horizon_bars,
            replays=2500,
            seed=args.seed,
            pool_cache=pool_cache,
        )
    )

    if args.json:
        out_ctx = {k: v for k, v in ctx.items() if not k.startswith("_")}
        print(
            json.dumps(
                {
                    "symbol": args.symbol,
                    "source": source,
                    "interval": args.interval,
                    "bars_count": len(bars),
                    "context": out_ctx,
                    "plan": plan,
                    "monte_carlo": mc,
                    "historical_backtest": hist,
                    "optimizer_top5": grid[:5],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(format_report(args.symbol, source, args.interval, bars, ctx, plan, mc, hist, grid))


if __name__ == "__main__":
    main()
