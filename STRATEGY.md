# Strategy: slow-trend following with a rising-EMA filter

## The market in one paragraph

The bot trades ETH, SOL and RAY quoted in BTC on 15-minute candles. The score
is `final BTC x (1 - worst drawdown)`, so a trade is only worth taking if its
expected gain beats both the 0.3% fee (0.6% round trip) **and** the drawdown it
can cause. Two facts from the practice window (1–4 Dec 2026, 288 steps) drive
every choice below:

1. **15-minute returns mean-revert** (lag-1 autocorrelation -0.13 to -0.16 for
   ETH/SOL). Following each candle's direction — the momentum baseline's rule —
   buys tops and sells dips: 440 trades, 0.62 score, 21% drawdown.
2. **Multi-hour trends persist.** After a +1% move over 4 hours, the next 4
   hours averaged +2.1% (ETH) and +2.2% (SOL). And the window's whole gain came
   in one late surge: all three assets were flat-to-down for the first 216
   steps, then rose 5–7% in the last 48 steps.

So the bot ignores 15-minute noise, waits for a genuine multi-hour trend, rides
it, and gets out when the trend itself turns — while a portfolio guard caps the
damage if the final window trends down instead.

## Rules

**State.** The bot keeps an exact mirror of the replay ledger: BTC balance,
per-asset quantities, pending orders, latest closes. A decision fills at the
open of the asset's *next* candle, only when that candle closes exactly one
step later; otherwise the order was rejected. The mirror lets the bot know its
true total holdings `E` (BTC + positions at latest closes) and its true equity
peak at every decision. Balances are exact integers; floats are used only
inside the signal EMAs.

**Entry (per asset, 33% of E).** All of these must hold:

- at least 32 closes seen (EMAs need history);
- fast EMA (8 candles = 2h) above slow EMA (32 candles = 8h), close above slow EMA;
- the slow EMA itself rising at least 0.3% over the last 8 candles
  (`SLOPE_MIN = 0.003`, `SLOPE_LEN = 8`). This is the key filter: in the flat
  first half of the practice window the slow EMAs were flat, so the bot stayed
  out and avoided the whipsaw that cost the naive trend follower ~2%;
- not in the last 8 steps, not inside the post-guard cooldown, flat in this
  asset, and affordable (spend <= BTC balance minus pending buy spends).

33% per asset means three simultaneous entries invest ~99% of holdings.

**Exit (sell 100% of the position).** Any of these:

- trend loss: fast EMA under slow EMA (or close under slow EMA) **and** the
  slow EMA falling. Requiring the slow EMA to fall is what keeps the bot in
  through normal pullbacks — a plain EMA cross exits on noise;
- trailing stop: close more than 5% below the best close since entry (a
  backstop; it never fired on the practice window);
- portfolio guard (below).

**Portfolio drawdown guard.** If total holdings fall 3% below their peak while
holding, sell every position and pause new entries for 12 steps. The guard is
edge-triggered: on firing, the reference peak resets to current equity, so a
flat portfolio sitting below an old peak cannot keep the guard firing forever.
(An earlier level-triggered version of this guard locked the bot out of the
entire second half of the practice window — the single most expensive bug in
development.)

## What the numbers say (practice window, exact integer replay)

| Entry | Score | Final BTC | Worst DD | Trades |
|---|---|---|---|---|
| This bot | **1.0417** | 1.0623 | 1.95% | 7 |
| Momentum baseline | 0.6209 | 0.7880 | 21.20% | 440 |
| Hold (no trades) | 1.0000 | 1.0000 | 0.00% | 0 |
| Buy-and-hold 33% each | 1.0544 | 1.0809 | 2.45% | 3 |

The bot beats the momentum baseline by +0.42 and hold by +0.04. It trails
buy-and-hold by 0.013 on this window because the rally was back-loaded (the
surge started at step ~216; the bot entered at 231–232, once the trend was
confirmed) — the price of refusing to buy tops in a flat market.

## Robustness (why this should survive the unseen final window)

- **Flat first half (steps 0–143):** bot 0.9897 vs buy-and-hold 0.9750 — the
  bot wins by staying out of chop.
- **Rally second half (steps 144–287):** bot 1.0439 vs buy-and-hold 1.0534 —
  gives up ~1% by entering late, keeps the rest.
- **Reversed window (downtrend stress test, assets −7% to −9%):** bot 0.9611
  vs buy-and-hold 0.8233 — the guard + trend exits save ~14 points.
- **Parameter plateau:** the score stays 1.036–1.042 across FAST 8/12,
  SLOW 24/32, SLOPE_MIN 0.0025–0.003, BUY_PCT 33–50, GUARD_DD 0.02–0.03. No
  sharp peak was chased; the shipped parameters sit in the middle of that
  plateau, not on a spike.

## What was tried and rejected

- **Per-candle momentum (baseline rule):** 0.62 — whipsaw + fees.
- **Plain EMA cross without the slope filter:** 0.88–0.91 — 40–55 trades,
  chopped up in the flat first half.
- **Tight trailing stop (1.5%):** 0.94 — stopped out of the trend on noise.
- **Level-triggered drawdown guard:** locked the bot out after the first 2%
  dip; never re-entered.
- **Breakout entries (new N-candle high):** no gain over the slope filter.
- **Pyramiding (add 20% once up 1.5%):** worse on practice (1.03 vs 1.04)
  and worse on the downtrend test — dropped.
- **Take-profit exits:** never fired; left off (0 = disabled).

## Risks

- The final window (11–14 Dec) is unseen. If it trends steadily down from the
  first candle, the bot will take 1–2 small losing entries before the exits and
  guard stop it out; the reversed-window test says the cost is ~2–4%, not 10%.
- If the final window rallies from step 0 with no pullback, the bot enters
  after ~32 steps of warmup + slope confirmation and captures most of it, but
  not the first ~1–2%.
- If the final window is flat all 3 days, the bot trades little or nothing
  (score ≈ 0.99–1.00) — by design; there is no edge to chase in chop.
