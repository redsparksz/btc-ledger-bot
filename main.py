# BTC Ledger bot: multi-hour trend following with a rising-slow-EMA filter,
# trend exits, a trailing-stop backstop and a portfolio drawdown guard.
# Python 3.13, standard library only, single file.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle line in on stdin, one JSON
# decision out on stdout, in lockstep, until stdin closes. Prices are integer
# strings in pBTC per whole unit. Decisions: {"action":"hold"} |
# {"action":"buy","pct":N} | {"action":"sell","pct":N}, N whole 20..100.
#
# What the bot tracks (an exact mirror of the replay ledger, so every decision
# is made with the true balances, not guesses):
#   - BTC balance, per-asset quantities, pending orders (a decision fills at the
#     open of the asset's NEXT candle, only when that candle closes exactly
#     t+15min; otherwise the order was rejected and nothing changed).
#   - Latest close per asset, so total holdings E = BTC + sum(qty * latest close).
#   - Equity peak, for the portfolio drawdown guard.
#
# Strategy (see STRATEGY.md for the full reasoning):
#   - Per asset, fast/slow EMAs of the close (2h / 8h). A trend is up when the
#     fast EMA sits above the slow EMA and the close sits above the slow EMA.
#   - The uptrend must be real: the slow EMA itself has to be rising
#     (SLOPE_MIN over SLOPE_LEN). This is the filter that keeps the bot out of
#     flat, whipsaw markets, where 15-minute returns mean-revert and every
#     cross costs 0.6% in round-trip fees.
#   - Exit on trend loss: fast EMA under slow EMA (or close under slow EMA)
#     AND the slow EMA falling. Requiring the slow EMA to fall keeps the bot
#     in through normal pullbacks and only exits on a genuine reversal.
#   - Trailing stop (wide, a backstop only): sell if the close falls TRAIL
#     below the best close since entry.
#   - Portfolio drawdown guard: if total holdings fall GUARD_DD below their peak
#     while holding, sell everything and pause new entries for COOLDOWN steps.
#     Edge-triggered (the reference peak resets on firing) so a flat portfolio
#     below an old peak cannot lock the bot out forever.
#   - No new entries in the last NO_BUY_LAST steps (an order decided on the last
#     step never fills; a fill one step before the end is one candle of exposure
#     for two fees). No trades before WARMUP closes per asset (EMAs need history).
#
# Deterministic: no randomness, no time, no network, no floats in any balance
# math (balances are exact integers; floats only inside the signal EMAs, which
# are pure functions of the input candles).

import json
import sys

STEP_MS = 15 * 60_000
ASSETS = ("ETH", "SOL", "RAY")
PBTC = 10 ** 12
START_PBTC = PBTC
FEE_BPS = 30

# --- Tunable parameters (defaults chosen on the practice window; the score
# surface is flat around them, see STRATEGY.md) ---
FAST = 8           # fast EMA length, in 15-min candles (2h)
SLOW = 32          # slow EMA length, in 15-min candles (8h)
WARMUP = 32        # closes needed per asset before any trade
BUY_PCT = 33       # % of total holdings spent per entry (33 x 3 assets ~= fully invested)
TRAIL = 0.05       # trailing stop backstop: sell if close falls this far below entry peak
EXIT_CONFIRM = 0.0 # close must sit this far below the slow EMA to exit
TAKE_PROFIT = 0.0  # 0 = off; else sell all once gain since entry exceeds this
GUARD_DD = 0.03    # portfolio drawdown that triggers sell-all + cooldown
COOLDOWN = 12      # steps with no new entries after the guard fires
NO_BUY_LAST = 8    # steps before the end with no new entries
SLOPE_LEN = 8      # candles over which the slow EMA's slope is measured
SLOPE_MIN = 0.003  # slow EMA must rise at least this much over SLOPE_LEN to enter
EXIT_SLOPE = 1     # 1 = trend exit also needs the slow EMA to be falling
# -----------------------------------------------------------------------------

PARAMS = dict(FAST=FAST, SLOW=SLOW, WARMUP=WARMUP, BUY_PCT=BUY_PCT,
              TRAIL=TRAIL, EXIT_CONFIRM=EXIT_CONFIRM, TAKE_PROFIT=TAKE_PROFIT,
              GUARD_DD=GUARD_DD, COOLDOWN=COOLDOWN, NO_BUY_LAST=NO_BUY_LAST,
              SLOPE_LEN=SLOPE_LEN, SLOPE_MIN=SLOPE_MIN, EXIT_SLOPE=EXIT_SLOPE)

HOLD = '{"action":"hold"}'


def _value(qty, price):
    return (qty * price) // PBTC


def _after_fee(x):
    return (x * (10000 - FEE_BPS)) // 10000


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "ema_slow_hist", "qty",
                 "pending", "peak", "entry_price", "entry_step")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_slow_hist = []
        self.qty = 0
        self.pending = None  # (side, t_decided, amount) amount: spend pBTC or qty
        self.peak = 0        # best close since entry (pBTC per unit)
        self.entry_price = 0
        self.entry_step = -1


class Bot:
    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.btc = START_PBTC
        self.assets = {a: AssetState() for a in ASSETS}
        self.latest = {a: 0 for a in ASSETS}
        self.equity_peak = START_PBTC
        self.cooldown_until = -1
        self.step = -1
        self.last_t = None

    # -- ledger mirror -----------------------------------------------------
    def _resolve_pending(self, asset, cd):
        """Apply (or reject) the pending order for this asset at this candle's
        open. A fill happens only when this candle closes exactly one step
        after the decision's candle."""
        st = self.assets[asset]
        if st.pending is None:
            return
        side, t_dec, amount = st.pending
        st.pending = None
        if cd["t"] != t_dec + STEP_MS:
            return  # rejected (no candle at the next step): nothing changed
        open_ = int(cd["open"])
        if side == "buy":
            q = (_after_fee(amount) * PBTC) // open_
            if q == 0:
                return  # zero_qty: rejected, takes no BTC
            self.btc -= amount
            fresh = st.qty == 0
            st.qty += q
            if fresh:
                st.entry_price = open_
                st.peak = open_
                st.entry_step = self.step
            elif open_ > st.peak:
                st.peak = open_
        else:
            gross = _value(amount, open_)
            self.btc += _after_fee(gross)
            st.qty -= amount
            if st.qty == 0:
                st.peak = 0
                st.entry_price = 0

    def _equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += _value(st.qty, self.latest[a])
        return e

    def _waiting_buy_spend(self):
        return sum(st.pending[2] for st in self.assets.values()
                   if st.pending is not None and st.pending[0] == "buy")

    # -- signals ------------------------------------------------------------
    def _update_indicators(self, asset, close):
        st = self.assets[asset]
        st.closes.append(close)
        kf = 2.0 / (self.p["FAST"] + 1)
        ks = 2.0 / (self.p["SLOW"] + 1)
        st.ema_fast = close if st.ema_fast is None else close * kf + st.ema_fast * (1 - kf)
        st.ema_slow = close if st.ema_slow is None else close * ks + st.ema_slow * (1 - ks)
        st.ema_slow_hist.append(st.ema_slow)

    def _slow_slope(self, st):
        """Fractional change of the slow EMA over the last SLOPE_LEN candles."""
        h = st.ema_slow_hist
        n = self.p["SLOPE_LEN"]
        if len(h) <= n or h[-1 - n] <= 0:
            return 0.0
        return h[-1] / h[-1 - n] - 1.0

    # -- one line -----------------------------------------------------------
    def decide_line(self, cd):
        asset = cd["asset"]
        t = cd["t"]
        if self.last_t is None or t != self.last_t:
            self.step += 1
            self.last_t = t
        st = self.assets[asset]
        self._resolve_pending(asset, cd)
        open_ = int(cd["open"])
        close = int(cd["close"])
        self.latest[asset] = close
        self._update_indicators(asset, close)
        if st.qty > 0 and close > st.peak:
            st.peak = close

        p = self.p
        # Portfolio guard: update peak, fire on drawdown. Edge-triggered: it
        # fires only while holding, and on firing the reference peak resets to
        # current equity, so a flat portfolio below an old peak cannot keep it
        # firing forever (that locked the bot out of the whole second half of
        # the practice window in an earlier version).
        eq = self._equity()
        if eq > self.equity_peak:
            self.equity_peak = eq
        holding = any(s.qty > 0 or s.pending is not None
                      for s in self.assets.values())
        guard_hit = (holding
                     and eq < self.equity_peak * (1 - p["GUARD_DD"]))

        if guard_hit:
            self.cooldown_until = self.step + p["COOLDOWN"]
            self.equity_peak = eq

        # Exit: guard, trend loss, trailing stop, take profit.
        if st.qty > 0 and st.pending is None:
            trend_down = (st.ema_fast < st.ema_slow
                          or close < st.ema_slow * (1 - p["EXIT_CONFIRM"]))
            if p["EXIT_SLOPE"]:
                trend_down = trend_down and self._slow_slope(st) < 0
            trail_hit = st.peak > 0 and close < st.peak * (1 - p["TRAIL"])
            tp_hit = (p["TAKE_PROFIT"] > 0 and st.entry_price > 0
                      and close >= st.entry_price * (1 + p["TAKE_PROFIT"]))
            if guard_hit or trend_down or trail_hit or tp_hit:
                # Sell the whole position: pct 100 of E always covers it.
                st.pending = ("sell", t, st.qty)
                return '{"action":"sell","pct":100}'

        # Entry: confirmed uptrend with the slow EMA itself rising (no
        # whipsaw entries in a flat market), warmed up, cooled down, not in
        # the final stretch, flat in this asset, and affordable.
        if (st.qty == 0 and st.pending is None
                and len(st.closes) >= p["WARMUP"]
                and self.step <= 287 - p["NO_BUY_LAST"]
                and self.step > self.cooldown_until):
            trend_up = (st.ema_fast > st.ema_slow
                        and close > st.ema_slow
                        and self._slow_slope(st) >= p["SLOPE_MIN"])
            if trend_up:
                spend = (eq * p["BUY_PCT"]) // 100
                if spend > 0 and spend <= self.btc - self._waiting_buy_spend():
                    st.pending = ("buy", t, spend)
                    return '{"action":"buy","pct":%d}' % p["BUY_PCT"]
        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        try:
            cd = json.loads(line)
        except ValueError:
            out.write(HOLD + "\n")
            out.flush()
            continue
        if not isinstance(cd, dict):
            out.write(HOLD + "\n")
            out.flush()
            continue
        try:
            ans = bot.decide_line(cd)
        except Exception:
            ans = HOLD
        out.write(ans + "\n")
        out.flush()


if __name__ == "__main__":
    main()
