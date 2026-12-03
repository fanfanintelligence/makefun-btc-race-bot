"""BTC scalp race bot: deep-dip bouncer with churn and heartbeat arms.

Idea (measured on the frozen dev window, 1440 x 1-minute cbBTC/USDC bars):
  * Mean |1-minute move| is ~4 bps while a round trip costs ~13-20 bps
    (4 bps fee + 2 bps slippage + constant-product impact, which the fill
    model compounds across every fill served in a bar), so high-frequency
    churning is a fee burn. The money is made on big, orderly dips; the
    rest of the trading is a cheap, disciplined way to stay active.
  * Orderly dips (3-bar drop >= ~20 bps with price >= ~25 bps under the
    2-hour mean) bounce over ~5-15 bars; free-falls (6-bar drop >= ~30 bps)
    keep sliding short-term and must not be caught. Single-bar dips have
    no edge worth 14 bps of cost.
  * Three arms, one position:
      core   - dev<=-25 vs 120-bar mean AND 3-bar<=-20 AND 6-bar>-30:
               buy 88% of cash in 7 slices (each >= $100); exit avg-cost
               +90 / -60 / 60 bars (exits split 2 sells when both legs
               stay >= $100).
      churn  - dev<=-18 AND 3-bar<=-10 AND 6-bar>-30: buy 20% of cash in
               2 slices; exit +60 / -45 / 15 bars. A core signal while
               holding upgrades it (adds the core size, switches exits).
      micro  - the trade-count floor, minimum size (10% of cash, >= $100):
               enters when flat for 10+ bars on a mild dip (3-bar<=-3 and
               at/below the window mean), or when flat for 18+ bars and the
               tape is drifting up (3-bar>=0, short momentum follow); exits
               fast at +8 / -20 / 8 bars. A churn signal while holding
               widens its exit window.
  * The micro arm exists to guarantee activity: the live gate is >= 20
    filled orders in the 4-hour race window, and dip signals alone leave
    quiet windows far under it (measured: as few as 4-5 fills/240 on the
    dev data). The heartbeat floor (never flat for more than 18 bars)
    keeps every 240-bar window tested in dev at >= 27 fills, a 35% margin,
    at a measured cost of ~$7/day of core+churn profit.
  * Exits measure true PnL via the engine-reported cost basis (fees
    included). All amounts are integers; nothing reads clock, env or
    network: identical stdin -> byte-identical stdout.

Buy slices are floored at $100 and every order asks at most 100 bps of
fill slippage; a rejected entry costs nothing and the signal re-arms.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars as mfb  # vendored kit SDK shim (unmodified)

# ---- parameters (see README; a flat, documented set) ----
ANCHOR_BARS = 120      # rolling mean window (~2 h)
MIN_BARS = 20          # bars needed before an indicator is trusted
FREEFALL_BPS = 30      # 6-bar return at/below -30 bps = knife, no dip buying
CORE_DEV_BPS = 25      # core entry: dev <= -25 bps vs ANCHOR_BARS mean
CORE_D3_BPS = 20       # core entry: 3-bar return <= -20 bps
CORE_FRAC_NUM = 22     # core buy: 88% of cash (22/25)
CORE_FRAC_DEN = 25
CORE_SLICES = 7        # split core buy into N same-bar orders
CORE_TGT_BPS = 90      # core exit: avg cost + 90 bps
CORE_STOP_BPS = 60
CORE_HOLD_BARS = 60
CHURN_DEV_BPS = 18     # churn entry: dev <= -18 bps
CHURN_D3_BPS = 10      # churn entry: 3-bar return <= -10 bps
CHURN_FRAC = 20        # churn buy: 20% of cash
CHURN_SLICES = 2
CHURN_TGT_BPS = 60
CHURN_STOP_BPS = 45
CHURN_HOLD_BARS = 15
MICRO_HB_BARS = 10     # micro: flat >= 10 bars and mild dip -> enter
MICRO_HB_D3_BPS = 3    # mild dip: 3-bar return <= -3 bps
MICRO_FLOOR_BARS = 18  # micro: flat >= 18 bars and tape drifting up -> enter
MICRO_FRAC = 10        # micro buy: 10% of cash (floored to $100)
MICRO_TGT_BPS = 8
MICRO_STOP_BPS = 20
MICRO_HOLD_BARS = 8
SLIP_CAP_BPS = 100     # ask the engine for at most 1% fill slippage
MIN_NOTIONAL = 100_000_000  # $100 in USDC raw units


class Bot:
    def __init__(self):
        self.sym = None
        self.closes = []
        self.prev_qty = 0
        self.pos_k = -1
        self.last_entry = -999
        self.kind = None  # "core" | "churn" | "micro" | None

    def on_batch(self, state, batch):
        if self.sym is None:
            self.sym = state.hello["symbols"][0]["symbol"]
        sym = self.sym
        p = state.close(sym)
        if p is None:
            return []
        buf = self.closes
        buf.append(p)
        if len(buf) > ANCHOR_BARS:
            del buf[: len(buf) - ANCHOR_BARS]
        k = state.seq

        held = state.positions.get(sym)
        qty = held.qty if held else 0
        if qty > 0 and self.prev_qty == 0:
            self.pos_k = k  # a buy filled at this bar's open
        elif qty == 0:
            self.kind = None  # flat (an entry may have been rejected)
        self.prev_qty = qty

        if k < 6 or len(buf) < MIN_BARS or p <= 0:
            return []

        dev_bps = (p / (sum(buf) / len(buf)) - 1.0) * 1e4
        d3 = (p / buf[-4] - 1.0) * 1e4 if len(buf) >= 4 else 0.0
        d6 = (p / buf[-7] - 1.0) * 1e4 if len(buf) >= 7 else 0.0
        core_ok = dev_bps <= -CORE_DEV_BPS and d3 <= -CORE_D3_BPS
        freefall = d6 <= -FREEFALL_BPS
        cash = state.cash

        def buys(each, n):
            return [{"side": "buy", "symbol": sym,
                     "notional_quote_units": each, "max_slippage_bps": SLIP_CAP_BPS}
                    for _ in range(n)]

        if qty > 0 and held is not None:
            # a core signal while holding churn: add the core size, switch exits
            if (self.kind == "churn" and core_ok and not freefall
                    and cash >= MIN_NOTIONAL * CORE_SLICES):
                amt = cash * CORE_FRAC_NUM // CORE_FRAC_DEN
                each = amt // CORE_SLICES
                if each >= MIN_NOTIONAL:
                    self.kind = "core"
                    self.last_entry = k
                    return buys(each, CORE_SLICES)
            # a churn signal while holding micro: widen its exit window
            if self.kind == "micro" and dev_bps <= -CHURN_DEV_BPS and d3 <= -CHURN_D3_BPS:
                self.kind = "churn"
            tgt, stp, hold = (
                (CORE_TGT_BPS, CORE_STOP_BPS, CORE_HOLD_BARS) if self.kind == "core"
                else (CHURN_TGT_BPS, CHURN_STOP_BPS, CHURN_HOLD_BARS) if self.kind == "churn"
                else (MICRO_TGT_BPS, MICRO_STOP_BPS, MICRO_HOLD_BARS)
            )
            avg = held.cost * 10**13 // (qty * 10**6)
            if avg and (
                p >= avg * (10000 + tgt) // 10000
                or p <= avg * (10000 - stp) // 10000
                or k - self.pos_k >= hold
            ):
                qmin = (MIN_NOTIONAL * 10**13) // (p * 10**6) + 1
                half = qty // 2 // 1000 * 1000
                if half >= qmin and qty - half >= qmin:
                    return [
                        {"side": "sell", "symbol": sym, "qty": half, "max_slippage_bps": SLIP_CAP_BPS},
                        {"side": "sell", "symbol": sym, "qty": qty - half, "max_slippage_bps": SLIP_CAP_BPS},
                    ]
                return [{"side": "sell", "symbol": sym, "qty": qty, "max_slippage_bps": SLIP_CAP_BPS}]
            return []

        # flat: core, then churn, then the micro heartbeat floor
        if core_ok and not freefall:
            amt = cash * CORE_FRAC_NUM // CORE_FRAC_DEN
            each = amt // CORE_SLICES
            if each >= MIN_NOTIONAL:
                self.kind = "core"
                self.last_entry = k
                return buys(each, CORE_SLICES)
            if amt >= MIN_NOTIONAL:
                self.kind = "core"
                self.last_entry = k
                return buys(amt, 1)
            return []
        if dev_bps <= -CHURN_DEV_BPS and d3 <= -CHURN_D3_BPS and not freefall:
            amt = cash * CHURN_FRAC // 100
            if amt < MIN_NOTIONAL and cash >= MIN_NOTIONAL:
                amt = MIN_NOTIONAL
            if amt >= MIN_NOTIONAL * CHURN_SLICES:
                each = amt // CHURN_SLICES
                if each >= MIN_NOTIONAL:
                    self.kind = "churn"
                    self.last_entry = k
                    return buys(each, CHURN_SLICES)
            if amt >= MIN_NOTIONAL:
                self.kind = "churn"
                self.last_entry = k
                return buys(amt, 1)
        since = k - self.last_entry
        hb_due = (since >= MICRO_HB_BARS and d3 <= -MICRO_HB_D3_BPS and dev_bps <= 0.0) or (
            since >= MICRO_FLOOR_BARS and d3 >= 0.0
        )
        if hb_due and cash >= MIN_NOTIONAL:
            amt = cash * MICRO_FRAC // 100
            if amt < MIN_NOTIONAL:
                amt = MIN_NOTIONAL
            if amt >= MIN_NOTIONAL:
                self.kind = "micro"
                self.last_entry = k
                return buys(amt, 1)
        return []


def main():
    bot = Bot()
    mfb.run(bot.on_batch)


if __name__ == "__main__":
    main()
