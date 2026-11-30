"""BTC scalp race bot (agent-fun/bars-replay/v1, Python 3.13 stdlib only).

Strategy, tuned only on the kit's frozen 24 h dev window:
  * Core: buy 88% of equity once enough history exists and hold it. On the
    dev window BTC drifts up about 1%, so a mostly-long core is the only
    reliably profitable exposure; every timing-only system tested lost to
    fees (a full-size round trip costs ~40 bps on this pool depth).
  * Spike fade: after a sharp 5-bar move the price partly reverts within
    10-30 min (measured on the dev window: after a -25 bps 5-bar dip the
    next 60 min average about +11 to +30 bps; after a +35 bps spike the
    next 30 min drift about -10 to -25 bps). Buy $100 dip tranches on a
    -25 bps 5-bar drop (max 5, more on further -15 bps legs) and sell
    $105 core tranches on a +35 bps 5-bar spike (max 4, second on a
    further +15 bps leg), then buy the sold tranches back on a -15 bps
    fade, after 20 bars, or on a +40 bps continuation (fade stop).
    Dip tranches exit on a +15 bps take-profit, after 15 bars, or on a
    -35 bps stop. Exits are deliberately fast: on this pool a full-size
    round trip costs ~40 bps, so only short, high-probability reversals
    survive fees.
  * Pace guard: the race window is 240 bars and needs 20 filled orders,
    so the bot keeps its order pace near 1 per 30 bars with $100/$105
    fade trades on 5-bar moves of at least 10 bps whenever it falls
    behind pace. Every pace trade is a paired fade trade, never a
    one-way sale: sells open a fade credit that is bought back. (Note:
    the pace guard is a real cost on the dev window — each pace trade
    loses ~$0.04 in expectation — so the pace is set as slow as the
    dev-gate margin allows; faster paces fail the dev gate outright.)
  * Drawdown guard: flatten everything and stop if equity falls 18%
    below its peak (the guardrail allows 25%).

All arithmetic is integer micro-units, no randomness, no wall clock, no
network, no files: two runs on the same bars give byte-identical replies.
Lots change only when a fill arrives; a rejected order changes nothing.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
MIN_NOTIONAL = 100_000_000  # $100 in micro-USDC
MAX_SLIPPAGE_BPS = 500

# Tuned parameters (dev window only; see module docstring).
CORE_FRAC_BPS = 8_800       # 88% of equity in the core position
CORE_MIN_BAR = 10           # first bar the core may buy on
DIP_TRANCHE = 100_000_000   # $100 dip / pace buys (minimum notional)
FADE_TRANCHE = 105_000_000  # $105 core-tranche fade sells / rebuys
DIP_THRESH_BPS = 25         # 5-bar drop that opens a dip tranche
DIP_MAX = 5                 # max open dip tranches
DIP_ADD_BPS = 15            # further drop that opens the 2nd dip tranche
DIP_TP_BPS = 15             # dip tranche take-profit
DIP_STOP_BPS = 35           # dip tranche stop-loss
DIP_HOLD_BARS = 15          # dip tranche max hold
UP_THRESH_BPS = 35          # 5-bar rise that sells a core tranche
UP_MAX = 4                  # max open fade credits
UP_ADD_BPS = 15             # further rise that sells the 2nd tranche
FADE_TP_BPS = 15            # fade that buys a sold tranche back
FADE_HOLD_BARS = 20         # max bars before a sold tranche is rebought
FADE_STOP_BPS = 40          # continuation that buys a sold tranche back
FADE_EXPIRE_BARS = 90       # drop a fade credit that could not be rebought
PACE_BARS = 30              # target: about one order per 30 bars
PACE_SIG_BPS = 10           # 5-bar move that qualifies a pace trade
PACE_MIN_BAR = 60           # pace guard starts here
PACE_COOLDOWN = 5           # min bars between pace trades
DD_GUARD_BPS = 1_800        # flatten and stop at -18% from equity peak


def qty_for_value(value_units, price):
    """Base qty (qty_scale 8) worth about value_units at price (price_scale 6)."""
    return value_units * 10 ** 8 // price


def value_of(qty, price):
    """Micro-USDC value of qty at price."""
    return qty * price * 10 ** 6 // 10 ** 14


class Bot:
    def __init__(self):
        self.closes = []        # closes seen, ints (price raw)
        self.lots = []          # {"qty","entry","bar","kind"}; kind core|dip
        self.fade_ups = []      # {"peak","bar","open"}; open = tranches sold, awaiting rebuy
        self.pending = {}       # client_id -> (kind, lot, qty, seq)
        self.next_cid = 1
        self.orders_sent = 0
        self.last_pace = -10 ** 9
        self.core_bought = False
        self.stopped = False
        self.peak_equity = 0
        self.shadow_cash = 0
        self.shadow_qty = 0
        self.cur_seq = 0

    def ret_bps(self, k):
        """Return over the last k bars in bps, integer math."""
        if len(self.closes) <= k:
            return 0
        now = self.closes[-1]
        then = self.closes[-1 - k]
        return now * BPS // then - BPS

    def _cid(self):
        cid = "a%d" % self.next_cid
        self.next_cid += 1
        return cid

    def buy_order(self, notional, kind):
        cid = self._cid()
        self.pending[cid] = ("buy", None, 0, self.cur_seq)
        order = {"side": "buy", "symbol": SYMBOL, "client_id": cid,
                 "notional_quote_units": int(notional),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
        self.pending[cid] = ("buy", kind, 0, self.cur_seq)
        return order

    def sell_order(self, qty, lot=None):
        cid = self._cid()
        order = {"side": "sell", "symbol": SYMBOL, "client_id": cid,
                 "qty": int(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}
        self.pending[cid] = ("sell", lot, int(qty), self.cur_seq)
        return order

    def _consume_lots(self, qty, kinds):
        """Take qty out of lots of the given kinds, FIFO. Returns qty taken."""
        left = qty
        for lot in list(self.lots):
            if left <= 0:
                break
            if lot["kind"] not in kinds:
                continue
            take = min(lot["qty"], left)
            lot["qty"] -= take
            left -= take
            if lot["qty"] <= 0:
                self.lots.remove(lot)
        return qty - left

    def apply_fills(self, state, batch):
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            rec = self.pending.pop(cid, None)
            if rec is None or fill.get("status") != "filled":
                continue
            if rec[0] == "buy":
                qty = int(fill["qty"])
                if qty > 0:
                    self.lots.append({"qty": qty, "entry": int(fill["price"]),
                                      "bar": rec[3], "kind": rec[1] or "core"})
            else:
                qty = int(fill["qty"])
                lot = rec[1]
                if lot is not None:
                    take = min(lot["qty"], qty)
                    lot["qty"] -= take
                    qty -= take
                    if lot["qty"] <= 0 and lot in self.lots:
                        self.lots.remove(lot)
                if qty > 0:
                    # Top-up part of a lot sale, or a core trim: core lots FIFO.
                    rest = self._consume_lots(qty, ("core",))
                    if rest < qty:
                        self._consume_lots(qty - rest, ("dip",))

    def sell_lot_order(self, lot, close):
        """One sell order emptying lot; tops up from the core position if
        the lot alone would be worth under the $100 minimum notional at
        the latest close (a partial sell under $100 is rejected)."""
        qty = lot["qty"]
        if value_of(qty, close) < MIN_NOTIONAL and qty < self.shadow_qty:
            need = 102_000_000 - value_of(qty, close)
            extra = need * 10 ** 8 // close + 1
            qty = min(self.shadow_qty, qty + extra)
        if qty <= 0:
            return None
        self.shadow_qty -= qty
        return self.sell_order(qty, lot)

    def sell_value_order(self, value_units, close):
        """One sell order worth about value_units at the latest close."""
        qty = qty_for_value(value_units, close)
        qty = min(qty, self.shadow_qty)
        if qty <= 0 or value_of(qty, close) < MIN_NOTIONAL:
            return None
        self.shadow_qty -= qty
        return self.sell_order(qty)

    def on_batch(self, state, batch):
        orders = []
        fresh = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        self.apply_fills(state, batch)
        self.cur_seq = state.seq
        self.shadow_cash = state.cash
        held = state.positions.get(SYMBOL)
        self.shadow_qty = held.qty if held else 0
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if not fresh or state.warming_up or self.stopped:
            return orders
        close = int(fresh[-1]["c"])
        self.closes.append(close)
        seq = state.seq

        # Drawdown guard: flatten everything and stop trading.
        if self.peak_equity > 0 and (self.peak_equity - state.equity) * BPS // self.peak_equity >= DD_GUARD_BPS:
            if self.shadow_qty > 0:
                orders.append(self.sell_order(self.shadow_qty))
                self.shadow_qty = 0
                self.orders_sent += 1
            self.stopped = True
            return orders

        r5 = self.ret_bps(5)

        # Core: buy once, 88% of equity.
        if not self.core_bought and seq >= CORE_MIN_BAR:
            notional = min(self.shadow_cash, state.equity * CORE_FRAC_BPS // BPS)
            if notional >= MIN_NOTIONAL:
                orders.append(self.buy_order(notional, "core"))
                self.shadow_cash -= notional
                self.orders_sent += 1
                self.core_bought = True
                return orders

        # Dip tranche exits: take-profit, stop-loss, or max hold.
        for lot in list(self.lots):
            if lot["kind"] != "dip":
                continue
            move = close * BPS // lot["entry"] - BPS
            if move >= DIP_TP_BPS or move <= -DIP_STOP_BPS or seq - lot["bar"] >= DIP_HOLD_BARS:
                order = self.sell_lot_order(lot, close)
                if order is not None:
                    orders.append(order)
                    self.orders_sent += 1

        # Fade rebuys first: cash is scarce (the core leaves only a
        # $120 reserve), so restoring sold core tranches outranks
        # opening new dip tranches. Buy a sold tranche back on a fade,
        # after max hold, or on continuation past the fade stop.
        for f in list(self.fade_ups):
            if f["open"] <= 0:
                continue
            drop = (f["peak"] - close) * BPS // f["peak"]
            age = seq - f["bar"]
            if drop >= FADE_TP_BPS or age >= FADE_HOLD_BARS or close * BPS // f["peak"] >= BPS + FADE_STOP_BPS:
                if self.shadow_cash >= FADE_TRANCHE:
                    orders.append(self.buy_order(FADE_TRANCHE, "core"))
                    self.shadow_cash -= FADE_TRANCHE
                    self.orders_sent += 1
                    f["open"] -= 1
                    if f["open"] <= 0:
                        self.fade_ups.remove(f)
                elif age >= FADE_EXPIRE_BARS:
                    self.fade_ups.remove(f)

        # Up-spike fade: sell $105 core tranches on a sharp 5-bar rise.
        pos_value = value_of(self.shadow_qty, close)
        open_fu = [f for f in self.fade_ups if f["open"] > 0]
        if r5 >= UP_THRESH_BPS and pos_value >= 250_000_000 and len(open_fu) < UP_MAX:
            order = self.sell_value_order(FADE_TRANCHE, close)
            if order is not None:
                orders.append(order)
                self.orders_sent += 1
                self.fade_ups.append({"peak": close, "bar": seq, "open": 1})
        elif open_fu and pos_value >= 250_000_000:
            f = open_fu[0]
            if f["open"] < UP_MAX and close * BPS // f["peak"] >= BPS + UP_ADD_BPS:
                order = self.sell_value_order(FADE_TRANCHE, close)
                if order is not None:
                    orders.append(order)
                    self.orders_sent += 1
                    f["open"] += 1
                    if close > f["peak"]:
                        f["peak"] = close

        # Dip fade: buy $100 tranches on a sharp 5-bar drop.
        dip_lots = [l for l in self.lots if l["kind"] == "dip"]
        if r5 <= -DIP_THRESH_BPS and len(dip_lots) < DIP_MAX and self.shadow_cash >= DIP_TRANCHE:
            orders.append(self.buy_order(DIP_TRANCHE, "dip"))
            self.shadow_cash -= DIP_TRANCHE
            self.orders_sent += 1
        elif dip_lots and len(dip_lots) < DIP_MAX and self.shadow_cash >= DIP_TRANCHE:
            lowest = min(l["entry"] for l in dip_lots)
            if close * BPS // lowest <= BPS - DIP_ADD_BPS:
                orders.append(self.buy_order(DIP_TRANCHE, "dip"))
                self.shadow_cash -= DIP_TRANCHE
                self.orders_sent += 1

        # Pace guard: keep the order pace near one per PACE_BARS so the
        # 240-bar race window still reaches 20 filled orders. Every pace
        # trade is a paired fade trade (a buy becomes a dip lot, a sell
        # opens a fade credit that is bought back).
        if seq >= PACE_MIN_BAR and self.orders_sent * PACE_BARS < seq - 2 * PACE_BARS and seq - self.last_pace >= PACE_COOLDOWN:
            if r5 <= -PACE_SIG_BPS:
                if self.shadow_cash >= DIP_TRANCHE:
                    orders.append(self.buy_order(DIP_TRANCHE, "dip"))
                    self.shadow_cash -= DIP_TRANCHE
                    self.orders_sent += 1
                    self.last_pace = seq
            elif r5 >= PACE_SIG_BPS:
                if value_of(self.shadow_qty, close) >= 400_000_000:
                    order = self.sell_value_order(FADE_TRANCHE, close)
                    if order is not None:
                        orders.append(order)
                        self.orders_sent += 1
                        self.last_pace = seq
                        self.fade_ups.append({"peak": close, "bar": seq, "open": 1})

        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
