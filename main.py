"""Volatility-targeted Donchian trend bot for bars-replay/v1 (hourly Solana).

Idea in one line: own the names that are breaking toward the top of their
30-hour range inside an intact 10h-over-30h uptrend, size them by inverse
volatility, let the three majors (SOL / WETH / JITOSOL) set total exposure,
and trail every holding with a volatility-scaled stop.

Design choices, and why:
  * A 72-hour final window is short, so the bot cannot sit in cash waiting
    for a perfect signal -- buy-and-hold is the bar to beat.  With little
    history it starts near equal weight across the priced universe and lets
    the first rotations tilt it; with warm-up bars the first allocation is
    already trend-tilted.
  * Scoring mixes three horizons (9h and 27h returns, 10h/30h SMA trend)
    with a Donchian range-position term, a small pullback bonus for an
    uptrend name that just dipped over 4h (buy the dip inside the trend,
    not the vertical spike), and a downside-semivolatility penalty.
  * Rotation every 5 bars into at most 5 positive-score names, weights by
    inverse 27h realised volatility capped at 22% each.  Exposure is set by
    how many majors are in an uptrend: 97 / 88 / 68 / 45 percent.  In a
    broad decline the cash cushion is the edge over buy-and-hold; in a
    broad advance near-full investment lets the tilt compound.
  * Between rotations a trailing stop guards each holding: exit if price
    falls more than max(5.5%, 3x hourly vol) from its peak close since
    entry, then cool that symbol down for 4 bars before it can re-enter.
  * Cost discipline: a 1.8%-of-equity dead-band, orders shrunk when the
    modelled pool impact exceeds ~70bps, sells always issued a bar before
    the buys they fund (sell proceeds cannot fund same-batch buys).

Deterministic: pure standard library, no clock, randomness, network or
environment reads.  Identical input produces identical orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -----------------------------------------------------
ROTATE_EVERY = 5          # bars between scheduled rotations
MAX_NAMES = 5             # most symbols held at once
NAME_CAP = 0.22           # per-symbol target weight cap (harness cap: 25%)
DEAD_BAND = 0.018         # ignore target gaps under 1.8% of equity
IMPACT_BUDGET_BPS = 70    # shrink orders whose modelled impact exceeds this
SLIPPAGE_BPS = 600        # generous bound; impact is managed by sizing
MAJORS = ("SOL", "WETH", "JITOSOL")
EXPOSURE_BY_MAJORS = {3: 0.97, 2: 0.88, 1: 0.68, 0: 0.45}
STOP_FLOOR = 0.055        # trailing stop: at least 5.5% below peak close
STOP_VOL_MULT = 3.0       # ... or 3x hourly volatility, whichever is wider
COOLDOWN_BARS = 4         # bars a stopped-out symbol sits out
MIN_HOLD_BARS = 3         # stop only arms after this many bars held

# --- mutable run state ------------------------------------------------------
closes = {}        # symbol -> list of close prices (floats, latest carried)
highs = {}         # symbol -> list of bar highs aligned with closes
lows = {}          # symbol -> list of bar lows aligned with closes
peak_close = {}    # symbol -> highest close since the position was opened
opened_seq = {}    # symbol -> seq the position was first seen
cooldown_until = {}  # symbol -> first seq it may be bought again
target = None      # active target weights {symbol: fraction of equity}
target_seq = -10 ** 9
next_rotate = None
filled_trades = 0
forced_done = False


def _series(symbol):
    return closes.get(symbol) or []


def _ret(symbol, bars):
    """Return over the last `bars` closes, or None without enough history."""
    s = _series(symbol)
    if len(s) <= bars or s[-1 - bars] <= 0:
        return None
    return s[-1] / s[-1 - bars] - 1.0


def _sma(symbol, bars):
    s = _series(symbol)
    if len(s) < bars:
        return None
    return sum(s[-bars:]) / bars


def _hourly_vol(symbol, bars=27):
    """Realised stdev of hourly log returns; floored so weights stay sane."""
    s = _series(symbol)
    if len(s) < 6:
        return 0.01
    window = s[-(bars + 1):]
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i - 1] > 0 and window[i] > 0]
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def _downside_vol(symbol, bars=27):
    """Semideviation of hourly returns: only the losing hours count."""
    s = _series(symbol)
    if len(s) < 6:
        return 0.005
    window = s[-(bars + 1):]
    rets = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window))
            if window[i - 1] > 0]
    if len(rets) < 4:
        return 0.005
    return math.sqrt(sum(min(r, 0.0) ** 2 for r in rets) / len(rets))


def _range_position(symbol, bars=30):
    """Where the close sits inside the trailing Donchian channel, 0..1."""
    s = _series(symbol)
    if len(s) < 8:
        return 0.5
    hi = max(highs[symbol][-bars:])
    lo = min(lows[symbol][-bars:])
    if hi <= lo:
        return 0.5
    return min(1.0, max(0.0, (s[-1] - lo) / (hi - lo)))


def _score(symbol):
    """Composite trend score; None until there is minimal history."""
    if len(_series(symbol)) < 10:
        return None
    fast = _sma(symbol, 10)
    slow = _sma(symbol, min(30, len(_series(symbol))))
    trend = fast / slow - 1.0 if fast and slow else 0.0
    mom9 = _ret(symbol, 9) or 0.0
    mom27 = _ret(symbol, 27)
    if mom27 is None:
        mom27 = _ret(symbol, len(_series(symbol)) - 1) or 0.0
    dip4 = _ret(symbol, 4) or 0.0
    # Pullback bonus: reward a shallow dip only while the trend is intact.
    pullback = min(max(-dip4, 0.0), 0.03) * 0.6 if trend > 0 else 0.0
    return (1.6 * trend
            + 0.9 * mom9
            + 0.55 * mom27
            + 0.04 * (_range_position(symbol) - 0.5)
            + pullback
            - 1.5 * _downside_vol(symbol))


def _majors_in_uptrend(state):
    count = 0
    seen = 0
    for symbol in MAJORS:
        if state.close(symbol) is None:
            continue
        seen += 1
        fast = _sma(symbol, 10)
        slow = _sma(symbol, min(30, len(_series(symbol)))) if len(_series(symbol)) >= 10 else None
        if fast and slow:
            if fast > slow:
                count += 1
        elif (_ret(symbol, 9) or 0.0) > 0:
            count += 1
    if seen == 0:
        return 2  # no information: assume a middling regime
    # Scale partial information onto the 0..3 table.
    return round(count * 3 / seen)


def _compute_target(state, seq):
    """Target weights {symbol: fraction of equity} for this rotation."""
    priced = [s["symbol"] for s in state.hello["symbols"]
              if state.close(s["symbol"]) is not None]
    if not priced:
        return {}
    scored = []
    for symbol in priced:
        if seq < cooldown_until.get(symbol, -1):
            continue
        value = _score(symbol)
        if value is not None:
            scored.append((value, symbol))
    if not scored:
        # Cold start: near equal weight so an opening rally is not missed.
        weight = min(0.97 / len(priced), NAME_CAP)
        return {symbol: weight for symbol in priced}
    # Incumbency hysteresis: a held name gets a small score bonus so a
    # challenger must be clearly better, not just noise-better, to force a
    # round trip through fees, slippage and pool impact.
    scored = [(value + (0.004 if symbol in state.positions else 0.0), symbol)
              for value, symbol in scored]
    scored.sort(key=lambda item: (-item[0], item[1]))
    exposure = EXPOSURE_BY_MAJORS[_majors_in_uptrend(state)]
    chosen = [(value, symbol) for value, symbol in scored if value > 0][:MAX_NAMES]
    if not chosen:
        # Nothing trends up: keep a defensive toe-hold in the least-bad
        # major (or least-bad name) and park the rest in cash.
        defensive = [item for item in scored if item[1] in MAJORS] or scored
        return {defensive[0][1]: 0.12}
    # Inverse-volatility weights, then cap each name and leave the
    # clipped remainder in cash rather than forcing it into other names.
    inv = {symbol: 1.0 / _hourly_vol(symbol) for _, symbol in chosen}
    total = sum(inv.values())
    return {symbol: min(exposure * inv[symbol] / total, NAME_CAP)
            for _, symbol in chosen}


def _shrink_for_impact(state, symbol, amount):
    """Scale an order down so modelled pool impact stays near budget."""
    impact = state.impact_bps(symbol, amount)
    if impact and impact > IMPACT_BUDGET_BPS:
        amount = amount * IMPACT_BUDGET_BPS // impact
    return amount


def _execute_toward_target(state, seq, ignore_dead_band=False):
    """Orders moving the book toward `target`; sells first, buys next bar."""
    equity = state.equity
    if equity <= 0 or target is None:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    band = 0 if ignore_dead_band else int(equity * DEAD_BAND)

    sells = []
    for symbol, holding in sorted(state.positions.items()):
        value = state.value(symbol, holding.qty)
        want = int(equity * target.get(symbol, 0.0))
        excess = value - want
        if excess > band and value > 0:
            qty = holding.qty if want <= 0 else holding.qty * excess // value
            if qty > 0:
                sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                              "max_slippage_bps": SLIPPAGE_BPS})
    if sells:
        return sells[:state.hello["caps"]["max_orders_per_bar"]]

    buys = []
    cash = state.cash
    # Largest deficit first so a cash shortfall clips the smallest gaps.
    gaps = []
    for symbol, weight in target.items():
        if seq < cooldown_until.get(symbol, -1):
            continue
        if state.close(symbol) is None:
            continue
        held = state.positions.get(symbol)
        value = state.value(symbol, held.qty) if held else 0
        gap = int(equity * weight) - value
        if gap > band:
            gaps.append((gap, symbol))
    gaps.sort(key=lambda item: (-item[0], item[1]))
    open_slots = state.hello["caps"]["max_open_positions"] - len(state.positions)
    for gap, symbol in gaps:
        if len(buys) >= state.hello["caps"]["max_orders_per_bar"]:
            break
        if symbol not in state.positions and open_slots <= 0:
            continue
        amount = min(gap, cash, state.weight_room(symbol))
        amount = _shrink_for_impact(state, symbol, amount)
        if amount < min_notional or amount <= 0:
            continue
        buys.append({"side": "buy", "symbol": symbol,
                     "notional_quote_units": amount,
                     "max_slippage_bps": SLIPPAGE_BPS})
        cash -= amount
        if symbol not in state.positions:
            open_slots -= 1
    return buys


def _record_bars(state, batch):
    fresh = {bar["symbol"]: bar for bar in batch["bars"]}
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        bar = fresh.get(symbol)
        if bar is not None:
            close = float(int(bar["c"]))
            closes.setdefault(symbol, []).append(close)
            highs.setdefault(symbol, []).append(float(int(bar["h"])))
            lows.setdefault(symbol, []).append(float(int(bar["l"])))
        elif closes.get(symbol):
            # No bar this hour: carry the last print so windows stay aligned.
            closes[symbol].append(closes[symbol][-1])
            highs[symbol].append(highs[symbol][-1])
            lows[symbol].append(lows[symbol][-1])


def _track_positions(state, seq):
    for symbol in list(peak_close):
        if symbol not in state.positions:
            del peak_close[symbol]
            opened_seq.pop(symbol, None)
    for symbol in state.positions:
        series = _series(symbol)
        if not series:
            continue
        if symbol not in peak_close:
            peak_close[symbol] = series[-1]
            opened_seq[symbol] = seq
        elif series[-1] > peak_close[symbol]:
            peak_close[symbol] = series[-1]


def _stop_orders(state, seq):
    """Trailing-stop exits for holdings that broke down from their peak."""
    orders = []
    for symbol, holding in sorted(state.positions.items()):
        series = _series(symbol)
        peak = peak_close.get(symbol)
        if not series or not peak or peak <= 0:
            continue
        if seq - opened_seq.get(symbol, seq) < MIN_HOLD_BARS:
            continue
        drawdown = 1.0 - series[-1] / peak
        threshold = max(STOP_FLOOR, STOP_VOL_MULT * _hourly_vol(symbol))
        if drawdown > threshold:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": holding.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cooldown_until[symbol] = seq + COOLDOWN_BARS
            if target is not None:
                target.pop(symbol, None)
    return orders


def on_batch(state, batch):
    global target, target_seq, next_rotate, filled_trades, forced_done
    seq = batch["seq"]
    for fill in batch["fills"]:
        if fill.get("status") == "filled":
            filled_trades += 1
    _record_bars(state, batch)
    _track_positions(state, seq)
    if state.warming_up:
        return []
    if next_rotate is None:
        next_rotate = seq  # first tradable bar: allocate immediately

    stops = _stop_orders(state, seq)
    if stops:
        # Re-rotate next bar with the stopped names cooling down.
        next_rotate = min(next_rotate, seq + 1)
        return stops[:state.hello["caps"]["max_orders_per_bar"]]

    if seq >= next_rotate:
        target = _compute_target(state, seq)
        target_seq = seq
        next_rotate = seq + ROTATE_EVERY
        return _execute_toward_target(state, seq)

    if target is not None and seq - target_seq <= 2:
        # Finish funding the active target once sell proceeds have landed.
        orders = _execute_toward_target(state, seq)
        if orders:
            return orders

    # Guardrail insurance: if dead-bands suppressed trading and the trade
    # count is still short late in the window, force one rotation with the
    # dead-band off.  (seq counts warm-up too, hence the generous trigger.)
    if not forced_done and seq >= 55 and filled_trades < 10:
        forced_done = True
        target = _compute_target(state, seq)
        target_seq = seq
        next_rotate = seq + ROTATE_EVERY
        return _execute_toward_target(state, seq, ignore_dead_band=True)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
