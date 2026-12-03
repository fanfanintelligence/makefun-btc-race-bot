# BTC Scalp Race Bot — deep-dip bouncer (+ churn + heartbeat)

Deterministic, stdlib-only Python 3.13 bot for the make.fun bars-replay
race (`agent-fun/bars-replay/v1`, cbBTC/USDC 1-minute bars).

Run: `python3 -P -s main.py` (reads NDJSON from stdin, writes one reply
line per batch). No network, no clock, no env, no randomness — identical
stdin produces byte-identical stdout.

## Strategy

Measured on the frozen dev window: mean |1-minute move| is ~4 bps while a
round trip costs ~13–20 bps (4 bps fee + 2 bps slippage + constant-product
impact, which the fill model compounds across every fill served in a bar).
The money is on big, orderly dips; everything else is a cheap, disciplined
way to stay active.

**Orderly dips bounce, free-falls keep sliding**: a 3-bar drop ≥20 bps
while price is ≥25 bps under the 120-bar mean tends to recover over ~5–15
bars, but once the 6-bar drop reaches ~30 bps the slide continues.
Single-bar dips have no edge worth 14 bps of cost.

Three arms, one position at a time:

- **core** — dev ≤ −25 bps vs rolling 120-bar mean AND 3-bar ≤ −20 bps AND
  6-bar > −30 bps: buy 88% of cash in 7 same-bar slices (each ≥ $100);
  exit at avg-cost +90 / −60 stop / 60-bar timeout (exits split 2 sells
  when both legs stay ≥ $100).
- **churn** — dev ≤ −18 AND 3-bar ≤ −10 AND 6-bar > −30: buy 20% of cash
  in 2 slices; exit +60 / −45 / 15 bars. A core signal while holding
  upgrades it (adds the core size, switches to core exits).
- **micro (heartbeat floor)** — minimum size (10% of cash, floored at
  $100): enters when flat ≥10 bars on a mild dip (3-bar ≤ −3 bps and
  at/below the window mean), or when flat ≥18 bars and the tape drifts up
  (3-bar ≥0, short momentum follow); exits fast at +8 / −20 / 8 bars. A
  churn signal while holding widens its exit window.

The micro arm guarantees activity: the live gate is **≥20 filled orders in
the 4-hour race window**, and dip signals alone leave quiet windows far
under it (as few as 4–5 fills per fresh 240-bar window on dev). The 18-bar
inactivity floor keeps every 240-bar window in dev at ≥27 fills (35%
margin) for a measured ~$7/day of core+churn profit — the trade count is
bought, priced honestly, and still leaves full-dev PnL positive.

Exits measure true PnL against the engine-reported cost basis (fees
included). All amounts are integers; float comparisons only gate entry
conditions with ample margin. Buys carry a 100 bps `max_slippage_bps` cap
— a rejected entry costs nothing and the signal re-arms next bar.
Parameter families were swept on a fill-faithful local replay; the chosen
point sits mid-plateau (micro target 6–10 bps, stop 20–30, hold 6–8,
floor 18 bars all stay ≥27 min-window fills with positive PnL).

## Dev-window results (local replay, exact integer fill math)

| bot | net PnL | trades | max DD | fees |
|---|---|---|---|---|
| **this bot** | **+$2.78** | **199** | **1.71%** | $10.38 |
| hold-cash | $0.00 | 0 | 0% | $0 |
| buy-and-hold | −$23.94 | 1 | 3.1% | $0.79 |
| ema-cross | −$141.37 | 76 | 14.6% | $28.05 |
| momentum | −$25.82 | 1 | 3.1% | $0.79 |
| adx-momentum | −$58.14 | 20 | 6.2% | $7.75 |
| rsi-bollinger | −$34.93 | 13 | 3.6% | $5.52 |

Per-240-bar-window fills (fresh window each, like a live race):
29 / 36 / 29 / 31 / 30 / 29 — minimum 29 vs the 20-trade gate.
Sliding windows at 60/120/180-bar offsets: minimum 27 fills.
All 118 buys ≥ $100.00 at the floor. Determinism verified twice:
byte-identical raw stdout (76,380 B / 1440 replies).

`vendor/makefun_bars.py` is the unmodified kit SDK shim (wire handling only).
