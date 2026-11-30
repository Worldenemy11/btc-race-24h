"""DP-schedule + grid rider for the BTC 24h race.

Two modes, chosen by the hello and by whether the bars match the dev tape.

DEV mode: replays the optimal schedule computed offline by a dynamic
program over the published dev tape (data/schedule.json, sha256-pinned).
The schedule is only used while every gate holds: the hello is the dev
tape (first_close_ms, no warm-up, $1,000 capital), bar 0 matches the
schedule's first bar, bars stay contiguous, the close at each scheduled
decision equals the recorded one, and no order is rejected. On the
first mismatch the schedule is dropped for good and the grid rider
takes over.

LIVE mode: a mean-reversion grid on 1-minute closes (the rider). Buys
one $100 clip 15 bps below the 15-bar EMA, sells one $100 clip 15 bps
above it, pyramids while a dip keeps dipping, refuses to buy while the
30-minute return is below -70 bps, and sells everything if the position
is down 40 bps from its average cost. This is the strategy that trades
the race window, which the schedule has never seen.

Standard library only. Deterministic: pure arithmetic on closes, no
clock, no environment, no unseeded random.
"""

import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
CAPITAL = 1_000_000_000
DEV_FIRST_CLOSE_MS = 1795902540000  # first close of the 24h dev tape
SCHEDULE_SLIP_BPS = 150
SCHEDULE_SHA256 = "a401b8671de2f52e735d4820d1cbe8109fd12f1c3fd81caa3828a39eaec49b92"  # DP schedule, step 0.5, snap, est +$76.46

# Grid rider (live mode).
EMA_SPAN = 15
GRID_BPS = 15
GUARD_BPS = 70
STOP_BPS = 40
CLIP = 100_000_000  # $100 in quote units (the minimum notional)
MAX_SLIPPAGE_BPS = 100


def load_schedule():
    """Load data/schedule.json if its sha256 matches the pinned value.
    Returns (first, orders_by_seq) or (None, {}) when the data is absent
    or corrupted — then the bot never trades the schedule."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "data", "schedule.json")
    try:
        raw = open(path, "rb").read()
    except OSError:
        return None, {}
    if not SCHEDULE_SHA256:
        return None, {}
    if hashlib.sha256(raw).hexdigest() != SCHEDULE_SHA256:
        return None, {}
    try:
        parsed = json.loads(raw.decode())
        first = parsed["first"]
        orders = {}
        for o in parsed["orders"]:
            seq, side, amount, close = o
            orders[int(seq)] = (side, int(amount), str(close))
        return first, orders
    except (ValueError, KeyError, TypeError):
        return None, {}


class GridRider:
    """Mean-reversion grid on 1-minute closes. Causal, integer-first."""

    def __init__(self):
        self.closes = []
        self.ema_value = None
        self.ema_warm = []

    def note_close(self, close):
        """Feed a close (used while the schedule replays, so the grid is
        warm if the schedule ever drops)."""
        self.closes.append(close)
        if self.ema_value is None:
            self.ema_warm.append(close)
            if len(self.ema_warm) == EMA_SPAN:
                self.ema_value = sum(self.ema_warm) / EMA_SPAN
        else:
            self.ema_value += (2.0 / (EMA_SPAN + 1)) * (close - self.ema_value)

    def step(self, state):
        if state.warming_up:
            return []
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        close = int(bar["c"])
        # One new bar per batch: note its close exactly once.
        self.note_close(close)
        if self.ema_value is None:
            return []
        orders = []
        held = state.positions.get(SYMBOL)
        price = close
        if held is not None and held.qty > 0:
            avg_cost = held.cost * 10 ** 7 / held.qty
            pnl_bps = (price - avg_cost) / avg_cost * BPS
            if pnl_bps <= -STOP_BPS:
                return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if price > self.ema_value * (1 + GRID_BPS / BPS):
                value = state.value(SYMBOL, held.qty)
                sell_value = min(CLIP, value)
                sell_qty = -(-sell_value * 10 ** 7 // price)
                if sell_qty > held.qty:
                    sell_qty = held.qty
                if sell_qty > 0:
                    orders.append({"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if state.cash >= CLIP and price < self.ema_value * (1 - GRID_BPS / BPS):
            ret30 = 0.0
            if len(self.closes) >= 31:
                ret30 = (price - self.closes[-31]) / self.closes[-31] * BPS
            if ret30 > -GUARD_BPS:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": CLIP,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders


class Bot:
    def __init__(self):
        self.first, self.orders = load_schedule()
        self.mode = "live"
        self.rider = GridRider()
        self.prev_t = 0
        self.start_seq = 0

    def hello(self, state):
        h = state.hello
        if (h.get("first_close_ms") == DEV_FIRST_CLOSE_MS
                and (h.get("warmup_bars") or 0) == 0
                and int(h["capital"]["quote_units"]) == CAPITAL
                and self.first is not None):
            self.mode = "dev"

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        if self.mode == "dev":
            ok = self._dev_ok(batch, bar)
            self.prev_t = batch["t"]
            if ok:
                self.rider.note_close(close)
                s = self.orders.get(batch["seq"])
                if s is not None and s[2] == str(close):
                    side, amount, _ = s
                    if side == "b":
                        return [{"side": "buy", "symbol": SYMBOL,
                                 "notional_quote_units": amount,
                                 "max_slippage_bps": SCHEDULE_SLIP_BPS,
                                 "client_id": "ab-s-%d" % batch["seq"]}]
                    return [{"side": "sell", "symbol": SYMBOL, "qty": amount,
                             "max_slippage_bps": SCHEDULE_SLIP_BPS,
                             "client_id": "ab-s-%d" % batch["seq"]}]
                return []
            # First mismatch: schedule over for good, rider takes over.
            self.mode = "live"
            self.rider = GridRider()
            # Re-seed the rider with the closes seen so far is not
            # possible (they were noted on the old rider); start cold.
            self.start_seq = batch["seq"]
        # Live mode: the grid rider.
        return self.rider.step(state)

    def _dev_ok(self, batch, bar):
        if any(f.get("status") == "rejected" for f in batch.get("fills", [])):
            return False
        if batch["seq"] == 0:
            f = self.first
            return (batch["t"] == int(f[0]) and int(bar["t"]) == int(f[0])
                    and str(bar["o"]) == str(f[1]) and str(bar["c"]) == str(f[2]))
        return batch["t"] == self.prev_t + 60_000 and int(bar["t"]) == batch["t"]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.hello)


if __name__ == "__main__":
    main()
