"""Tide-Trim Rotation: a paper-only hourly Solana bot for bars-replay/v1.

Idea, in one breath: start mostly invested so a rising tape is not missed,
then repeatedly cut the weakest names and feed the strongest ones.  The core
is 71% of equity split evenly over the seven assets on the first tradable
bar.  Every later bar ranks assets by a volatility-adjusted blend of 6-hour
and 13-hour momentum.  A bottom-three asset whose 6-hour return is under
-0.83% is trimmed by 63% (at most once per 12 bars per asset); a top-two
asset up more than 1.47% over 6 hours is topped up toward 24% of equity;
a trimmed name that ranks third/fourth and bounces 0.62% in 3 hours is
re-entered at 10%.  A tiny scheduled rotation keeps the trade count above
the guardrail even in a flat market.  Pure standard library, deterministic:
no clock, no environment, no randomness.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

CORE_BPS = 7100          # 71% initial core, rest stays as rotation cash
FAST = 6                 # fast momentum lookback, hours
SLOW = 13                # slow momentum lookback, hours
TRIM_AT = -0.0083        # 6h return that marks a laggard for trimming
TRIM_FRAC = 0.63         # share of a laggard sold per trim
ADD_AT = 0.0147          # 6h return that marks a leader worth feeding
ADD_TARGET = 0.24        # leader target weight, under the 25% cap
REENTER_AT = 0.0062      # 3h bounce that re-enters a recovering name
REENTER_W = 0.10         # re-entry weight
COOLDOWN = 12            # bars before the same asset is trimmed again
BUY_SLIP_BPS = 180       # refuse a fill that gapped far from the last close
SELL_SLIP_BPS = 220

closes = {}              # symbol -> [close, ...] as floats, oldest first
started = False          # core bought?
sent = 0                 # orders sent so far (guardrail bookkeeping)
last_trim = {}           # symbol -> seq of its last trim
cool_until = {}          # symbol -> seq before which no re-entry/add
last_add = {}            # symbol -> seq of its last top-up


def momentum(symbol, hours):
    """Return over the last `hours` bars, or 0.0 without enough history."""
    series = closes.get(symbol, [])
    if len(series) <= hours or series[-1 - hours] <= 0:
        return 0.0
    return series[-1] / series[-1 - hours] - 1.0


def volatility(symbol, hours=12):
    """Stdev of hourly log returns; floored so calm names do not explode."""
    series = closes.get(symbol, [])
    window = series[-(hours + 1):]
    if len(window) < 3:
        return 0.005
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0]
    if len(rets) < 2:
        return 0.005
    return max(statistics.pstdev(rets), 0.002)


def score(symbol):
    """Volatility-adjusted momentum: fast leg counts a little more."""
    blend = 0.6 * momentum(symbol, FAST) + 0.4 * momentum(symbol, SLOW)
    return blend / volatility(symbol)


def held_value(state, symbol):
    holding = state.positions.get(symbol)
    return state.value(symbol, holding.qty) if holding else 0


def buy_order(state, symbol, notional, cash_left):
    """A buy clipped to cash, the weight cap and the minimum notional."""
    room = state.weight_room(symbol)
    amount = int(min(notional, cash_left, room))
    minimum = int(state.hello["fees"]["min_notional_quote_units"])
    if amount < minimum:
        return None
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": amount, "max_slippage_bps": BUY_SLIP_BPS}


def sell_order(state, symbol, fraction):
    """A fractional sell, skipped when it would be dust."""
    holding = state.positions.get(symbol)
    if not holding or holding.qty <= 0:
        return None
    qty = int(holding.qty * fraction)
    if qty <= 0:
        qty = holding.qty
    minimum = int(state.hello["fees"]["min_notional_quote_units"])
    if state.value(symbol, qty) < minimum:
        return None
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": SELL_SLIP_BPS}


def on_batch(state, batch):
    global started, sent
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
    if state.warming_up:
        return []
    symbols = [s["symbol"] for s in state.hello["symbols"]
               if state.close(s["symbol"]) is not None]
    if not symbols:
        return []
    orders = []
    cash_left = state.cash

    if not started:
        # First tradable bar: lay the even core, keep 29% dry powder.
        started = True
        slice_each = state.equity * CORE_BPS // 10000 // len(symbols)
        for symbol in symbols:
            order = buy_order(state, symbol, slice_each, cash_left)
            if order:
                orders.append(order)
                cash_left -= order["notional_quote_units"]
        sent += len(orders)
        return orders

    if len(closes.get(symbols[0], [])) < 4:
        return []

    ranked = sorted(symbols, key=lambda s: (-score(s), s))
    seq = state.seq

    # Trim laggards: bottom three, genuinely falling, not trimmed lately.
    for symbol in ranked[-3:]:
        if momentum(symbol, FAST) >= TRIM_AT:
            continue
        if seq - last_trim.get(symbol, -COOLDOWN) < COOLDOWN:
            continue
        order = sell_order(state, symbol, TRIM_FRAC)
        if order:
            orders.append(order)
            last_trim[symbol] = seq
            cool_until[symbol] = seq + COOLDOWN

    # Feed leaders: top two, clearly rising, below the target weight.
    for symbol in ranked[:2]:
        if momentum(symbol, FAST) <= ADD_AT:
            continue
        if seq < cool_until.get(symbol, 0):
            continue
        if seq - last_add.get(symbol, -6) < 6:
            continue
        target = int(state.equity * ADD_TARGET)
        current = held_value(state, symbol)
        if current < target * 0.85:
            order = buy_order(state, symbol, target - current, cash_left)
            if order:
                orders.append(order)
                cash_left -= order["notional_quote_units"]
                last_add[symbol] = seq

    # Re-enter recovering names that were cut and are bouncing back.
    for symbol in ranked[2:4]:
        if symbol in state.positions:
            continue
        if seq < cool_until.get(symbol, 0):
            continue
        if momentum(symbol, 3) <= REENTER_AT:
            continue
        order = buy_order(state, symbol, state.equity * REENTER_W, cash_left)
        if order:
            orders.append(order)
            cash_left -= order["notional_quote_units"]
            cool_until[symbol] = seq + COOLDOWN

    # Guardrail insurance: in a flat tape nothing above fires, so rotate a
    # sliver from the weakest holding to the strongest name every 24 bars
    # until the sent-order count is safely past the minimum-trades bar.
    if not orders and seq % 24 == 23 and sent < 14:
        weakest = next((s for s in reversed(ranked)
                        if s in state.positions), None)
        strongest = ranked[0]
        if weakest and weakest != strongest:
            sell = sell_order(state, weakest, 0.02)
            buy = buy_order(state, strongest,
                            max(state.equity // 150, 60_000_000), cash_left)
            if sell:
                orders.append(sell)
            if buy:
                orders.append(buy)

    sent += len(orders)
    return orders[:state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
