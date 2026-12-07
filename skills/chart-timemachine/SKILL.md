---
name: chart-timemachine
description: "Alias: 分析施. Use when the user calls '分析施', sends a trading chart screenshot, asks to check live quotes, evaluate entry/stop-loss/take-profit (進場位/止損/止盈), or run 10,000x Monte Carlo K-bar simulation (K棒走勢模擬) and historical setup backtests across crypto, US stocks, Taiwan stocks, or futures (long or short)."
---

# 分析施 — Chart Time Machine (`chart-timemachine`)

Live multi-market chart & trade-plan evaluator combining:
1. **Screenshot & Level Extraction** (symbol, timeframe, long/short direction, proposed entry / SL / TP, drawn S/R lines)
2. **Real-Time Market & Structure Fetch** (OKX public v5 API for 24/7 crypto; Yahoo Finance chart API for US stocks, Taiwan stocks, futures, ETFs, FX)
3. **10,000x Time Machine Monte Carlo Replay** (time-of-day aware bootstrap from historical bars, conservative stop-first intrabar rule, supporting **both Long and Short**)
4. **Historical Similar-Setup Backtest** (chronological replay on real past bars matching current EMA alignment + RSI regime)
5. **SL / TP Sensitivity Grid** (ranks nearby SL widths × TP R-multiples by Expected R)

Zero external pip dependencies (pure Python 3 standard library).

---

## Workflow

### Step 1: Extract Context from Screenshot or Prompt
When the user uploads or pastes a chart screenshot:
1. Inspect the image carefully to read:
   - **Symbol / Pair** (e.g. `BTC/USDT`, `ETHUSDT`, `TSLA`, `NVDA`, `2330` / `2330.TW`, `NQ=F`, `GC=F`)
   - **Timeframe** (`1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`)
   - **Direction (`--side`)**: `long` or `short` (infer from order overlay/annotations, or run both if ambiguous and ask)
   - **Proposed Levels** (if visible or stated): `--entry`, `--stop`, `--target`. Leave omitted if the user wants automatic structural/ATR levels proposed.
2. Choose a sensible `--horizon-bars` matching the chart timeframe:
   - `5m` day trade: `36` to `60` bars (3–5 hours; for US stocks if entering mid-session, match bars remaining until `15:55` ET)
   - `15m` intraday/swing: `32` to `48` bars (8–12 hours)
   - `1h` swing: `24` to `72` bars (1–3 days)

### Step 2: Run `analyze_setup.py`
Invoke `scripts/analyze_setup.py` inside this skill's directory (`python3` on macOS/Linux, `python` on Windows):

```bash
# macOS / Linux (evaluate explicit entry / stop / target, Long or Short)
python3 ~/.gemini/skills/chart-timemachine/scripts/analyze_setup.py \
  --symbol BTC/USDT \
  --side short \
  --interval 5m \
  --entry 60200 --stop 60650 --target 59300 \
  --horizon-bars 48

# Windows PowerShell (auto-propose structural + ATR stop & 2R target from live price)
python "$HOME\.gemini\skills\chart-timemachine\scripts\analyze_setup.py" --symbol 2330 --side long --interval 5m --horizon-bars 48
```

> **Note for US Stock Day Trades (`09:30–16:00` ET, Long Only):**
> When the setup is specifically a US stock Opening-Range Breakout (ORB) long day trade, you may also run `/home/antigravity/.gemini/skills/trader-timemachine/timemachine.py` alongside `analyze_setup.py` to cross-check exact NYSE session ORB statistics.

### Step 3: Report Honestly & Actionably
Present a clear, structured summary covering:
1. **即時行情與結構對齊**：現價、EMA20/50/200 多空排列、RSI(14)、ATR(14) 波動度、最近支撐與壓力位，對照截圖上的關鍵位置。
2. **進場 / 止損 / 止盈健檢**：
   - 風險距離是幾倍 `ATR(14)`？（低於 `0.6x ATR` 務必提醒極易被正常洗盤掃損）
   - 風報比（`R:R`）與損益兩平所需勝率 $\frac{1}{1 + R}$。
3. **10,000 次 Time Machine 模擬結果**（註明 `seed`）：
   - **先碰止盈機率** vs **先碰止損機率** vs **到期未觸發機率**
   - **已決勝率（Resolved Win Rate）** 對比 **損益兩平門檻**，以及 **期望值（Expected R）**
   - 誠實給出判定：若接近丟銅板或期望值為負，直接明講，絕不美化數字。
4. **歷史相似型態真實回測**：過去樣本中真實觸發次數、實際命中止盈／止損次數與真實平均 R（若模擬與真實歷史結論分歧，一併點出）。
5. **優化建議**：根據 `[5] Top Alternative SL/TP Combinations` 與關鍵支撐壓力位，給出微調後的進場方式（如等回踩掛單 vs 現價）與更佳的止損／分段止盈價位。

---

## Guardrails & Disclaimers
- **Conservative intrabar rule**: Any simulated or historical bar touching both stop and target counts as **Stop First (`-1R`)**.
- **Simulation != Prediction**: Built from recent historical bars; earnings, macro releases, news spikes, or exchange wicks can exceed past volatility.
- **Stop-loss != Guaranteed fill**: Fast markets or gaps can slip past the stop price.
- **Free public feeds**: OKX public API is real-time for crypto; Yahoo Finance may lag slightly on certain equity/futures venues—always verify against your broker/exchange screen before placing an order. Not financial advice.
