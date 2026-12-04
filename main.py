#!/usr/bin/env python3
"""BTC Ledger bot (agent-fun/btc-ledger/v1): trade ETH, SOL and RAY against BTC
on 15-minute candles, scored on final BTC times (1 - worst drawdown).

Protocol: read one JSON candle line per asset on stdin, write exactly one
decision line on stdout per line read, then exit at end of input. Prices are
decimal integer strings in pBTC per whole unit; volume is always "0".

Strategy (see STRATEGY.md for the full reasoning and backtest numbers):
buy-and-hold-with-a-wide-trailing-stop. Enter a position only when the asset
is in a confirmed multi-hour uptrend (1h return >= 0, 3h return >= +0.3%,
6h return >= +2%, close at or above its 3h average), 33% of total holdings
per asset, at most one position per asset per window and never in the last
3 hours. It never enters on a candle whose own close jumped more than 3%
(a one-candle pump, not a trend). Exit only on a 5% trailing stop from the highest close since entry.
No re-entry after an exit: in 15-minute crypto-vs-BTC data the 0.3% fee per
trade makes every extra round trip cost more than the noise it tries to
catch (the 1-candle momentum baseline scores 0.62 on the practice window,
against 1.00 for never trading). A portfolio-drawdown guard pauses new buys
for 3 hours if the bot's own equity falls 3% below its peak.

The bot mirrors its own ledger exactly (integer pBTC math, no floats): BTC
balance, positions, pending orders (a buy/sell decided on a line fills at
that asset's next candle open, so a pending order resolves when the asset's
next line arrives exactly 15 minutes later; a later line means the order was
rejected and nothing changed). That mirror is what sizes buys so they are
never rejected for insufficient BTC, and what drives the drawdown guard.

Deterministic: pure function of the candles seen so far. No randomness, no
clock, no network, no file or environment reads. Standard library only.
"""

import json
import sys

STEP_MS = 15 * 60_000            # 900_000 ms between candle closes
PBTC_PER_BTC = 10 ** 12          # 1 BTC = 1,000,000,000,000 pBTC
QTY_PER_UNIT = 10 ** 12          # quantities are counted in 10^-12 units
FEE_NUM = 9_970                  # after-fee multiplier: x * 9970 // 10000
UNIVERSE = ("ETH", "SOL", "RAY")

# --- Strategy parameters (tuned on the practice window, then checked on its
# two halves and on the time-reversed window as a downtrend stress test;
# every value sits on a plateau, not a point optimum) -----------------------
SHORT_N = 4                      # 1-hour return window (candles)
MED_N = 12                       # 3-hour return window (candles)
LONG_N = 24                      # 6-hour return window (candles)
MED_MIN_NUM = 3                  # 3h return >= +0.3%  (x*1000 >= x_n*1003)
MED_MIN_DEN = 1_000
LONG_MIN_NUM = 2                 # 6h return >= +2%    (x*100 >= x_n*102)
LONG_MIN_DEN = 100
BUY_PCT_STEPS = (33, 25, 20)       # step down when the full size does not
# fit the BTC actually available: entries cluster (the assets correlate
# ~0.6-0.8), so the third buy of one step can otherwise find the BTC
# already reserved by the first two. Any of these sizes is a legal trade
# (>= 20% of holdings); a smaller filled buy beats a skipped one.
MAX_POSITIONS = 3                # at most one position per asset
TRAIL_NUM = 5                    # trailing stop: 5% below the peak close
TRAIL_DEN = 100                  #   since entry (close*100 < peak*95)
SPIKE_NUM = 3                    # never enter on a candle whose own
SPIKE_DEN = 100                  #   close-to-close jump exceeds +3%: a
# one-candle pump that reverts the next candle would otherwise trigger an
# entry and then a stop-out (a synthetic +10% one-candle pump cost 4.7% in
# stress testing; with this filter the same pump costs nothing, while a
# genuine regime shift still enters one candle later at the same price).
COOLDOWN_STEPS = 288             # no re-entry after an exit (whole window)
DD_GUARD_BPS = 300               # pause new buys if equity is 3% off peak
PAUSE_STEPS = 12                 # ... for 12 steps (3 hours)
NO_BUY_AFTER_STEP = 276          # no new buys in the last 12 steps (3h)

HOLD = {"action": "hold"}


def after_fee(x):
    return (x * FEE_NUM) // 10_000


def value(qty, price):
    """pBTC that qty units are worth at price pBTC per whole unit."""
    return (qty * price) // QTY_PER_UNIT


class Bot:
    """One bot run: candle history, own-ledger mirror, and the decisions."""

    def __init__(self):
        self.btc = PBTC_PER_BTC
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}                    # asset -> latest close (int pBTC)
        self.pending = {}                   # asset -> (side, amount, t)
        self.closes = {a: [] for a in UNIVERSE}
        self.entry_close = {}               # asset -> close at entry
        self.peak_close = {}                # asset -> highest close held
        self.cooldown_until = {a: -1 for a in UNIVERSE}
        self.equity_peak = PBTC_PER_BTC
        self.paused_until = -1
        self.t0 = None                      # close time of the first line

    # -- own-ledger mirror -------------------------------------------------
    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def pending_buy_spend(self):
        return sum(amt for (side, amt, _t) in self.pending.values()
                   if side == "buy")

    def resolve_pending(self, asset, t, open_):
        """Apply (or cancel) the order decided on this asset's previous line.

        It filled at this candle's open when this line is exactly one step
        after the decision line; a later line means the replay rejected it
        (no candle at the next step) and nothing changed.
        """
        pend = self.pending.pop(asset, None)
        if pend is None:
            return
        side, amount, decided_t = pend
        if t != decided_t + STEP_MS:
            return
        if side == "buy":
            q = (after_fee(amount) * QTY_PER_UNIT) // open_
            if q > 0:
                self.btc -= amount
                self.qty[asset] += q
        else:  # sell
            gross = value(amount, open_)
            self.btc += after_fee(gross)
            self.qty[asset] -= amount

    # -- signals (all integer math; a return r >= x% is close*den >= old*num)
    def _up(self, hist, n, num, den):
        """True when close / close[n candles ago] - 1 >= num/den."""
        if len(hist) <= n:
            return False
        return hist[-1] * den >= hist[-1 - n] * (den + num)

    def _entry_signal(self, asset):
        h = self.closes[asset]
        if len(h) <= LONG_N:
            return False
        # No entry on a one-candle pump: a jump of more than 3% in a single
        # close is a wick, not a trend; a genuine shift still qualifies on
        # the next candle, at the same price.
        if len(h) >= 2 and h[-1] * SPIKE_DEN > h[-2] * (SPIKE_DEN + SPIKE_NUM):
            return False
        if not self._up(h, SHORT_N, 0, 1):            # 1h return >= 0
            return False
        if not self._up(h, MED_N, MED_MIN_NUM, MED_MIN_DEN):
            return False
        if not self._up(h, LONG_N, LONG_MIN_NUM, LONG_MIN_DEN):
            return False
        # Close at or above its 3-hour average: not buying a dead-cat bounce
        # that is already rolling over.
        if h[-1] * MED_N < sum(h[-MED_N:]):
            return False
        return True

    def _exit_signal(self, asset):
        """Trailing stop only: sell when the close is 5% below the highest
        close since entry. Short-window exits were tested and rejected: they
        fire on 15-minute noise and their fees cost more than they save."""
        peak = self.peak_close.get(asset)
        if peak is None:
            return False
        c = self.closes[asset][-1]
        return c * TRAIL_DEN < peak * (TRAIL_DEN - TRAIL_NUM)

    # -- one line ----------------------------------------------------------
    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_, close = c.get("open"), c.get("close")
        if not isinstance(asset, str) or asset not in UNIVERSE:
            return HOLD
        if type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii()
                and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:  # a U64 has at most 20 digits
            return HOLD
        o, k = int(open_), int(close)
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS

        self.resolve_pending(asset, t, o)
        self.latest[asset] = k
        self.closes[asset].append(k)
        held = self.qty[asset] > 0
        if held and k > self.peak_close.get(asset, 0):
            self.peak_close[asset] = k

        # Portfolio-drawdown guard: pause new buys while equity sits 3% or
        # more below its peak. It never forces a sale: in the practice
        # window the 2.5% dip recovered into the rally, and selling the dip
        # would have locked the loss in.
        e = self.equity()
        if e > self.equity_peak:
            self.equity_peak = e
        if (self.equity_peak - e) * 10_000 // self.equity_peak >= DD_GUARD_BPS:
            self.paused_until = step + PAUSE_STEPS

        if held:
            if self._exit_signal(asset):
                return self._sell(asset, step, t)
            return HOLD
        if step >= NO_BUY_AFTER_STEP or step < self.paused_until:
            return HOLD
        if step < self.cooldown_until[asset]:
            return HOLD
        if not self._entry_signal(asset):
            return HOLD
        npos = sum(1 for a in UNIVERSE if self.qty[a] > 0)
        if npos >= MAX_POSITIONS:
            return HOLD
        # Largest size that fits the BTC actually available (balance less
        # the spends of buys still waiting to fill). The replay rejects a
        # buy above that, so size down instead of skipping the entry.
        available = self.btc - self.pending_buy_spend()
        for pct in BUY_PCT_STEPS:
            spend = e * pct // 100
            if 0 < spend <= available:
                break
        else:
            return HOLD
        self.pending[asset] = ("buy", spend, t)
        self.entry_close[asset] = k
        self.peak_close[asset] = k
        return {"action": "buy", "pct": pct}

    def _sell(self, asset, step, t):
        e = self.equity()
        want = e  # pct 100: the whole position (a sell above what is held
        # sells the whole position, so this always closes it)
        q = (want * QTY_PER_UNIT) // self.latest[asset]
        if q <= 0:
            return HOLD
        q = min(q, self.qty[asset])
        self.pending[asset] = ("sell", q, t)
        self.cooldown_until[asset] = step + COOLDOWN_STEPS
        return {"action": "sell", "pct": 100}


def main():
    """Answer every line on stdin with one decision line on stdout, flushed
    at once, until end of input. Nothing else is ever written."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
