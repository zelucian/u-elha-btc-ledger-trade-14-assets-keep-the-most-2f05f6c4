# Strategy: BTC Ledger bot

## How the bot decides

The bot is a **buy-and-hold-with-a-wide-trailing-stop** trend follower. It
holds no view on any asset until the asset proves it is in a multi-hour
uptrend against BTC, then buys once, and only leaves on a 5% trailing stop.
It never re-enters an asset after an exit, and it never buys in the last
3 hours of the window.

**Entry** (per asset, on that asset's candle line). All four must hold:

1. 1-hour return (close vs 4 candles ago) >= 0.
2. 3-hour return (close vs 12 candles ago) >= +0.3%.
3. 6-hour return (close vs 24 candles ago) >= +2%.
4. Close at or above its 3-hour average (not buying a bounce that is
   already rolling over).

Plus two filters that cost nothing on real data and remove known failure
modes:

- **No entry on a one-candle pump**: if the latest close jumped more than
  +3% from the previous close, the candle is a wick, not a trend. A genuine
  regime shift still qualifies on the next candle, at the same price.
- **No entry in the last 12 steps** (3 hours): a buy that late fills at the
  next open and is then closed at the end for a 0.3% fee, with no time to
  earn it back.

Size: 33% of total holdings per asset (stepping down to 25%, then 20%, if
that much BTC is not actually available — entries cluster because the
assets correlate ~0.6–0.8, so the third buy of one step can otherwise find
the BTC already reserved by the first two). At most one position per asset.

**Exit**: a 5% trailing stop from the highest close since entry, selling
100% (the whole position). Nothing else exits a position: short-window
exits were tested and rejected — they fire on 15-minute noise, and each
round trip costs 0.6% in fees.

**Drawdown guard**: the bot mirrors its own ledger exactly (BTC balance,
positions, pending orders — see below) and tracks its own equity. If equity
sits 3% or more below its peak, new buys pause for 3 hours. The guard never
forces a sale: in the practice window the 2.5% dip recovered into the
rally, and selling the dip would have locked the loss in.

## Why this shape

The score is `final BTC x (1 - worst drawdown)`, so a deep drawdown is as
expensive as a lost gain, and every trade costs 0.3% each way. On the
practice window (Dec 1–4, 2026) all three assets rose 7–10% against BTC,
yet the kit's 1-candle momentum baseline scores only **0.621**: 440 trades
bled fees and whipsawed. Never trading scores 1.000 but is prize-ineligible
(no filled trade). The winning shape is therefore to trade as little as
possible while still holding the trend: 3 buys, 0 sells on the practice
window.

## The bot's own ledger

The bot tracks exactly what the replay tracks, in integer pBTC (no floats
anywhere): BTC balance, quantities, latest closes, and pending orders. A
buy/sell decided on a line fills at that asset's next candle open, so a
pending order resolves when the asset's next line arrives exactly 15
minutes later; a later line means the replay rejected it (no candle at the
next step) and nothing changed. That mirror is what sizes buys so they are
never rejected for insufficient BTC, and what drives the drawdown guard.
Cross-asset fills inside one step are resolved lazily when that asset's
line arrives; the resulting equity error is under ~0.15% and only affects
coarse sizing, never correctness.

## Backtest results (local simulator = exact integer port of the kit's
`sim/btc-ledger/ledger.ts`, bot run as a subprocess through the line
protocol)

| Window | Final BTC | Worst DD | Score | Trades |
|---|---|---|---|---|
| Practice, full 288 steps | 1.0742 | 1.95% | **1.0532** | 3 |
| Practice, first half | 1.0029 | 1.05% | 0.9923 | 1 |
| Practice, second half | 1.0618 | 1.95% | 1.0411 | 3 |
| Time-reversed (downtrend stress) | 0.9830 | 1.86% | 0.9647 | 2 |
| Hold baseline (full) | 1.0000 | 0.00% | 1.0000 | 0 |
| Momentum baseline (full) | 0.7880 | 21.20% | 0.6209 | 440 |

Robustness checks (all run on the final `main.py`):

- **Determinism**: two runs on the same input are byte-identical.
- **Missing candles**: dropping SOL for 6 steps and RAY for 1 step changes
  nothing (same score, zero rejected orders).
- **Crash**: prices halving every 3 hours → 0 trades, score 1.000 (the
  trend filter refuses to buy a collapse). Slow bleed −0.1%/candle → 0
  trades, score 1.000.
- **One-candle +10% pump on all assets**: score 0.961 (the spike filter
  blocks the pump-candle entry; the same test without the filter scored
  0.953). A **persistent** +10% shift scores 1.096 — the filter costs one
  candle of delay, not the move.
- **Random-walk flat markets** (same per-candle volatility as practice, 3
  seeds): 0.956–0.969. This is the known cost of trend-following in pure
  noise; raising the 6-hour filter to +3% would shave it slightly at the
  cost of upside in a real trend, so +2% (the middle of a flat plateau
  from +1.5% to +3%) is kept.
- **Edge inputs**: empty input, malformed lines, unknown assets, 1-pBTC
  prices, a single line — all answered with one hold per line, clean exit,
  empty stderr.

## What was tried and discarded

- 1-candle momentum (the baseline): 0.621. Fees + whipsaw.
- Active trading with 4-candle exits and re-entry (cooldown 24): 1.00–1.03
  on the practice window, worse on every stress window. Every extra round
  trip costs ~0.6% and the exits sell winners on noise.
- Tighter trailing stops (3–4%): fire on 15-minute noise; the 4% stop cost
  3.6 points of score on the practice window. 5–6% never fires there.
- Take-profit exits (+4–8% then fade): no gain on any window.
- Re-entry after exit: strictly worse on both directions.
- Buying 25% or 40% per asset instead of 33%: worse on the practice
  window; 33% is the plateau centre.

## Parameters

`SHORT_N=4, MED_N=12, LONG_N=24, MED_MIN=+0.3%, LONG_MIN=+2%,
BUY_PCT_STEPS=(33, 25, 20), TRAIL=5%, SPIKE_MAX=+3%, DD_GUARD=3% /
pause 12 steps, NO_BUY_AFTER_STEP=276, COOLDOWN=288 (no re-entry).`
All sit on plateaus, not point optima: `LONG_MIN` from +1.5% to +3% and
`TRAIL` from 5% to 6% give the same practice score to within 0.01.
