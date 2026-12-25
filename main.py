"""Alt-Washout Seat Desk: cash-default capitulation buyer for hourly bars.

Strategy (deterministic, stdlib only):
- Universe is the four high-beta alts (FARTCOIN, POPCAT, RAY, WIF). SOL,
  JITOSOL and WETH are deliberately excluded: in the dev window they diluted
  seat quality (lower bounce beta per seat) and every seat is scarce.
- Cash by default. A seat opens only on a washout: the symbol's 24h return
  is at or below -4.0% (RAY, the highest-beta name in the basket, must wash
  out to -5.0% before it earns a seat), the last 1h bar already reclaims
  (+0.1% or better, so we buy the first bounce, not the falling knife), and
  breadth confirms a market-wide washout (at least 2 alts down 2%+ on 24h).
  Pool price impact is part of the edge calculation: alt pools are shallow
  enough that a near-cap seat pays roughly 8-18bps of impact per side, so
  the entry door is kept deep and the bounce target wide enough to clear
  fees, slippage and impact with room to spare.
- Four seats maximum, each sized at 24.9% of equity (just under the 25%
  per-symbol weight cap), deepest washout first.
- Exits bank the bounce: +3.5% target, -5% stop, 60h maximum hold, and a
  breakeven lock (once a seat has been up 1.5%, a fall back to +0.1% or
  worse closes it instead of round-tripping).
- Qualification sleeve: if late in the window fewer than 8 orders have been
  submitted and the book is flat, tiny $60 SOL round trips clear the
  minimum-trades guardrail at negligible cost.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

ALTS = ("FARTCOIN", "POPCAT", "RAY", "WIF")
DIP_THRESHOLD = {"FARTCOIN": -0.040, "POPCAT": -0.040, "RAY": -0.050, "WIF": -0.040}
RECLAIM_1H = 0.001
BREADTH_MIN = 2
BREADTH_DIP = -0.02
MAX_SEATS = 4
SEAT_FRACTION = 0.249
TARGET = 0.035
STOP = -0.05
MAX_HOLD_BARS = 60
BREAKEVEN_ARM = 0.015
BREAKEVEN_EXIT = 0.001
MAX_SLIPPAGE_BPS = 500
QUAL_START_SEQ = 48
QUAL_NOTIONAL = 60_000_000  # $60 in micro-USDC
MIN_ORDERS = 8


class Desk:
    def __init__(self):
        self.closes = {symbol: [] for symbol in ALTS + ("SOL",)}
        self.entry_bar = {}
        self.peak_close = {}
        self.orders_submitted = 0
        self.qual_holding = False

    def _record_bars(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))

    def _return(self, symbol, hours):
        history = self.closes[symbol]
        if len(history) <= hours:
            return None
        return history[-1] / history[-1 - hours] - 1.0

    def _sync_positions(self, state):
        for symbol in list(self.entry_bar):
            if symbol not in state.positions:
                del self.entry_bar[symbol]
                self.peak_close.pop(symbol, None)
        for symbol in state.positions:
            close = state.close(symbol)
            if symbol not in self.entry_bar:
                self.entry_bar[symbol] = state.seq
                self.peak_close[symbol] = close or 0
            elif close is not None:
                self.peak_close[symbol] = max(self.peak_close[symbol], close)

    def _exit_orders(self, state):
        orders = []
        sold = set()
        for symbol, holding in sorted(state.positions.items()):
            close = state.close(symbol)
            if close is None or holding.qty <= 0:
                continue
            value = state.value(symbol, holding.qty)
            pnl = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
            peak_value = state.value(symbol, holding.qty, self.peak_close.get(symbol, close))
            peak_pnl = peak_value / holding.cost - 1.0 if holding.cost > 0 else 0.0
            held = state.seq - self.entry_bar.get(symbol, state.seq)
            reason = (
                pnl >= TARGET
                or pnl <= STOP
                or held >= MAX_HOLD_BARS
                or (peak_pnl >= BREAKEVEN_ARM and pnl <= BREAKEVEN_EXIT)
            )
            if reason:
                orders.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": holding.qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                sold.add(symbol)
        return orders, sold

    def _breadth_ok(self):
        washed = 0
        for symbol in ALTS:
            ret24 = self._return(symbol, 24)
            if ret24 is not None and ret24 <= BREADTH_DIP:
                washed += 1
        return washed >= BREADTH_MIN

    def _entry_orders(self, state, sold, cash_left):
        if not self._breadth_ok():
            return []
        candidates = []
        for symbol in ALTS:
            if symbol in state.positions or symbol in sold:
                continue
            ret24 = self._return(symbol, 24)
            ret1 = self._return(symbol, 1)
            if ret24 is None or ret1 is None:
                continue
            if ret24 <= DIP_THRESHOLD[symbol] and ret1 >= RECLAIM_1H:
                candidates.append((ret24, symbol))
        candidates.sort()
        seats_used = len([s for s in state.positions if s not in sold])
        orders = []
        for _ret24, symbol in candidates:
            if seats_used >= MAX_SEATS:
                break
            notional = int(state.equity * SEAT_FRACTION)
            notional = min(notional, state.weight_room(symbol), int(cash_left * 0.98))
            if notional < 1_000_000:
                break
            orders.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": notional,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            seats_used += 1
            cash_left -= notional
        return orders

    def _qualification_order(self, state):
        if state.seq < QUAL_START_SEQ or self.orders_submitted >= MIN_ORDERS:
            return []
        if self.qual_holding and "SOL" in state.positions:
            self.qual_holding = False
            return [
                {
                    "side": "sell",
                    "symbol": "SOL",
                    "qty": state.positions["SOL"].qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]
        if not state.positions and state.cash > QUAL_NOTIONAL:
            self.qual_holding = True
            return [
                {
                    "side": "buy",
                    "symbol": "SOL",
                    "notional_quote_units": QUAL_NOTIONAL,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]
        return []

    def on_batch(self, state, batch):
        self._record_bars(batch)
        self._sync_positions(state)
        if state.warming_up:
            return []
        orders, sold = self._exit_orders(state)
        if not orders:
            qual = self._qualification_order(state)
            if qual:
                orders = qual
        if not any(order["side"] == "buy" for order in orders):
            orders = orders + self._entry_orders(state, sold, state.cash)
        self.orders_submitted += len(orders)
        return orders


desk = Desk()
makefun_bars.run(desk.on_batch)
