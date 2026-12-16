"""Core-satellite momentum bot for agent-fun/bars-replay/v1.

Over a 72-hour forward window with no shorts and a 25% per-symbol weight
cap, beating buy-and-hold is mostly about *exposure timing* plus a modest
tilt toward whichever coins are actually trending. This bot therefore

  * starts equal-weight in every symbol (12% each, 84% invested on this
    7-symbol universe) on the first bar, because waiting for a signal
    while buy-and-hold is fully invested loses too much in a rising tape,
    and the seven fills nearly satisfy the 8-trade minimum on their own;
  * scores every symbol on volatility-normalised momentum over 6/12/24
    hours plus an EMA trend term, penalising one-hour spikes and prices
    stretched far above their slow EMA, with scores smoothed across bars
    so hourly rank flips do not become trades;
  * sets total exposure from the market regime (median 12h momentum
    z-score and breadth, EMA-smoothed): 100% in an uptrend, 85% neutral,
    55% in a downtrend, 30% in a broad slide, ramping exposure back up
    at most 30 points per epoch so a bear-market rally cannot refill the
    book in one step;
  * sizes positions core-satellite style: every name keeps a core weight
    like buy-and-hold, momentum tilts weight toward leaders (capped at
    24%) and away from laggards, and only a dead score is cut to zero;
  * rebalances only on 12-bar epochs past an 8%-of-equity band, and lets
    winners run (trims only oversized positions), because a round trip
    here costs roughly 20 bps of fees, 10 bps of modelled slippage and
    10-20 bps of pool impact at full size;
  * exits hourly on a catastrophic volatility-scaled stop, a trailing
    drawdown in a negative regime, or a dead score in a downtrend;
  * cuts exposure hard if portfolio drawdown passes 10%, and flattens
    past 16% (the guardrail is 25%), re-entering only after a pause;
  * guarantees the 8-trade minimum with small rotation trades late in
    the window if fills have somehow stayed scarce.

Deterministic: no clock, no environment, no randomness; all iteration is
over sorted symbol names. Standard library only; the wire protocol is the
vendored kit shim in vendor/makefun_bars.py.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Blind first-bar basket: low-beta anchors (WETH/SOL/JITOSOL) plus two
# higher-beta names, 62% invested in total. Unknown symbols get a small
# default weight so the bot still works on a different universe.
INITIAL_WEIGHT = 0.12  # every symbol, 84% invested on a 7-symbol universe

MAX_WEIGHT = 0.24          # stay a point under the 25% cap
REBALANCE_BAND = 0.08     # ignore target drift smaller than 4.5% of equity
BUY_SLICE = 0.16           # max buy per symbol per bar (pool-impact control)
BUY_SLIPPAGE_BPS = 90
SELL_SLIPPAGE_BPS = 120
COOLDOWN_BARS = 8          # min bars between trades in one symbol
EXIT_COOLDOWN_BARS = 8     # min bars before re-buying a stopped-out symbol
MIN_TRADE_FRACTION = 0.004 # ignore dust orders below 0.4% of equity
EPOCH_BARS = 12            # rebalance only every 12th bar (seq % 12 == 6)


def _ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Strategy:
    def __init__(self):
        self.closes = {}        # symbol -> [close prices, oldest first]
        self.last_bar_t = {}    # symbol -> t of last recorded bar
        self.last_trade_seq = {}  # symbol -> seq of last order sent
        self.no_buy_until = {}  # symbol -> seq before which buys are banned
        self.peak_price = {}    # symbol -> highest close since position opened
        self.filled = 0         # filled orders seen so far
        self.peak_equity = 0
        self.halt_until = -1    # seq before which no buys at all (DD guard)
        self.smooth_score = {}  # symbol -> EMA of raw score (anti-whipsaw)
        self.regime_ema = None  # EMA of the regime reading
        self.prev_exposure = 0.84  # last epoch's target exposure (ramp cap)

    # -- feature extraction -------------------------------------------------
    def features(self, symbol):
        closes = self.closes.get(symbol, [])
        if len(closes) < 2:
            return None
        price = closes[-1]

        def ret(hours):
            if len(closes) > hours:
                return price / closes[-1 - hours] - 1.0
            return price / closes[0] - 1.0

        log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        vol = max(_stdev(log_rets[-18:]), 0.005)  # hourly vol, floored (early estimates are noise)
        ema_fast = _ema(closes, 6)
        ema_slow = _ema(closes, 18)
        trend = ema_fast / ema_slow - 1.0
        stretch = price / ema_slow - 1.0

        def z(hours):
            span = min(hours, len(closes) - 1)
            return ret(hours) / (vol * math.sqrt(max(span, 6)))
        z6, z12, z24 = z(6), z(12), z(24)
        score = 0.45 * math.tanh(z6) + 0.35 * math.tanh(z12) + 0.20 * math.tanh(z24)
        score += 0.6 * math.tanh(trend / (2.0 * vol))
        # Anti-chase penalties: a vertical last hour, or a price stretched
        # far above its slow EMA, usually mean-reverts on this timeframe.
        last_ret = closes[-1] / closes[-2] - 1.0
        if last_ret > 3.0 * vol:
            score -= 0.35
        if stretch > 4.0 * vol:
            score -= min(0.5, (stretch - 4.0 * vol) / (4.0 * vol))
        return {
            "price": price,
            "vol": vol,
            "ret12": ret(12),
            "z12": z12,
            "score": score,
        }

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if self.last_bar_t.get(symbol) == bar["t"]:
                continue
            self.last_bar_t[symbol] = bar["t"]
            scale = state.symbols[symbol]["price_scale"]
            self.closes.setdefault(symbol, []).append(int(bar["c"]) / 10 ** scale)
        for fill in batch["fills"]:
            if fill["status"] == "filled":
                self.filled += 1
        if state.warming_up:
            return []

        seq = state.seq - state.warmup_bars  # scored-bar index
        equity = state.equity
        if equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        symbols = sorted(state.symbols)
        feats = {s: self.features(s) for s in symbols}
        held = {s: state.positions[s] for s in symbols if s in state.positions}

        # Track peaks for trailing exits; forget symbols we no longer hold.
        for symbol in list(self.peak_price):
            if symbol not in held:
                del self.peak_price[symbol]
        for symbol in held:
            price = feats[symbol]["price"] if feats[symbol] else None
            if price:
                self.peak_price[symbol] = max(self.peak_price.get(symbol, price), price)

        orders = []
        max_orders = state.hello["caps"]["max_orders_per_bar"]
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        min_trade = max(min_notional * 2, int(equity * MIN_TRADE_FRACTION))

        def send(order):
            if len(orders) >= max_orders:
                return False
            orders.append(order)
            self.last_trade_seq[order["symbol"]] = seq
            return True

        # --- drawdown guard: flatten hard, pause, then allow re-entry ----
        if drawdown > 0.16 and held:
            for symbol in sorted(held):
                send({"side": "sell", "symbol": symbol, "qty": held[symbol].qty,
                      "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.no_buy_until[symbol] = seq + EXIT_COOLDOWN_BARS
            self.halt_until = seq + 8
            self.peak_equity = equity  # reset so re-entry is not strangled
            return orders

        # --- first bar: blind basket --------------------------------------
        if seq == 0 and not held:
            cash_left = state.cash
            for symbol in symbols:
                weight = INITIAL_WEIGHT
                amount = min(int(equity * weight), cash_left,
                             int(state.weight_room(symbol) * 0.99))
                if amount >= min_trade:
                    if send({"side": "buy", "symbol": symbol,
                             "notional_quote_units": amount,
                             "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                        cash_left -= amount
            return orders
        if seq < 4:
            return []  # let a few hourly bars of history accumulate

        # --- regime and target exposure ------------------------------------
        scored = [s for s in symbols if feats[s]]
        if not scored:
            return []
        # Smooth scores across bars: hourly momentum ranks flip constantly,
        # and trading every flip pays the round-trip cost for noise.
        for s in scored:
            prev = self.smooth_score.get(s, feats[s]["score"])
            feats[s]["score"] = 0.45 * feats[s]["score"] + 0.55 * prev
            self.smooth_score[s] = feats[s]["score"]
        median_z12 = _median([feats[s]["z12"] for s in scored])
        breadth = sum(1 for s in scored if feats[s]["ret12"] > 0) / len(scored)
        raw_regime = median_z12 + (breadth - 0.5)
        if self.regime_ema is None:
            self.regime_ema = raw_regime
        else:
            self.regime_ema = 0.3 * raw_regime + 0.7 * self.regime_ema
        regime = self.regime_ema
        if regime > 0.20:
            exposure = 1.00
        elif regime > -0.20:
            exposure = 0.85
        elif regime > -0.60:
            exposure = 0.55
        else:
            exposure = 0.30
        if drawdown > 0.10:
            exposure = min(exposure, 0.25)
        # Ramp exposure up slowly (a one-epoch regime bounce is often a
        # bear-market rally); cutting exposure is never ramp-limited.
        exposure = min(exposure, self.prev_exposure + 0.30)
        if seq % EPOCH_BARS == 6 % EPOCH_BARS:
            self.prev_exposure = exposure

        ranked = sorted(scored, key=lambda s: (-feats[s]["score"], s))
        # Core-satellite: every name keeps a core weight (like buy-and-hold,
        # which is the bar to beat), momentum tilts weight toward leaders
        # and away from laggards, and only a truly dead score is cut to 0.
        picks = [s for s in ranked if feats[s]["score"] > -0.70]
        if not picks:
            picks = ranked[:3]
            exposure = min(exposure, 0.30)
        raw = {s: math.exp(0.55 * feats[s]["score"]) / feats[s]["vol"] ** 0.3
               for s in picks}
        target = {s: 0.0 for s in symbols}
        remaining, pool = exposure, list(picks)
        while pool and remaining > 1e-9:
            total_raw = sum(raw[s] for s in pool)
            capped = []
            for s in pool:
                w = remaining * raw[s] / total_raw
                if w >= MAX_WEIGHT:
                    target[s] = MAX_WEIGHT
                    remaining -= MAX_WEIGHT
                    capped.append(s)
            if not capped:
                for s in pool:
                    target[s] = remaining * raw[s] / total_raw
                break
            pool = [s for s in pool if s not in capped]

        # --- exits: stops, trailing drawdown, dead momentum ----------------
        exited = set()
        for symbol in sorted(held):
            f = feats[symbol]
            if not f:
                continue
            value = state.value(symbol, held[symbol].qty)
            pnl = value / held[symbol].cost - 1.0 if held[symbol].cost else 0.0
            peak = self.peak_price.get(symbol, f["price"])
            trail = 1.0 - f["price"] / peak if peak else 0.0
            stop = pnl < -max(0.055, 6.0 * f["vol"])
            trail_exit = regime < 0 and trail > max(0.050, 5.5 * f["vol"]) and pnl < 0
            dead = seq >= 18 and f["score"] < -0.90 and regime < -0.20
            if stop or trail_exit or dead:
                if send({"side": "sell", "symbol": symbol, "qty": held[symbol].qty,
                         "max_slippage_bps": SELL_SLIPPAGE_BPS}):
                    exited.add(symbol)
                    self.no_buy_until[symbol] = seq + EXIT_COOLDOWN_BARS
                    target[symbol] = 0.0

        # --- rebalance toward targets (sells first; they do not fund buys) -
        # Only on 6-bar epochs: between epochs, stops above still protect
        # positions, but target drift is not worth a round trip of costs.
        if seq % EPOCH_BARS != 6 % EPOCH_BARS:
            return orders
        for symbol in symbols:
            if symbol in exited or symbol not in held:
                continue
            current = state.value(symbol, held[symbol].qty) / equity
            drift = target[symbol] - current
            # Let winners run: trim only a position that grew oversized,
            # or one whose target went to zero.
            if drift < -REBALANCE_BAND and (current > 0.20 or target[symbol] == 0.0):
                if seq - self.last_trade_seq.get(symbol, -99) < COOLDOWN_BARS and drift > -0.12:
                    continue
                fraction = min(1.0, -drift / current) if current > 0 else 1.0
                qty = int(held[symbol].qty * fraction)
                if qty > 0 and state.value(symbol, qty) >= min_trade:
                    send({"side": "sell", "symbol": symbol, "qty": qty,
                          "max_slippage_bps": SELL_SLIPPAGE_BPS})

        if seq > self.halt_until:
            cash_left = state.cash
            buy_candidates = []
            for symbol in picks:
                if symbol in exited or seq < self.no_buy_until.get(symbol, -1):
                    continue
                current = (state.value(symbol, held[symbol].qty) / equity
                           if symbol in held else 0.0)
                drift = target[symbol] - current
                if drift > REBALANCE_BAND:
                    if (seq - self.last_trade_seq.get(symbol, -99) < COOLDOWN_BARS
                            and drift < 0.12):
                        continue
                    buy_candidates.append((drift, symbol))
            for drift, symbol in sorted(buy_candidates, reverse=True):
                amount = min(int(equity * drift), int(equity * BUY_SLICE),
                             cash_left, int(state.weight_room(symbol) * 0.99))
                if amount >= min_trade:
                    if send({"side": "buy", "symbol": symbol,
                             "notional_quote_units": amount,
                             "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                        cash_left -= amount

        # --- guarantee the 8-trade minimum ----------------------------------
        if seq >= 36 and self.filled + len(orders) < 10 and seq % 3 == 0:
            probe = int(equity * 0.006)
            best = ranked[0]
            if best not in held and state.cash >= probe >= min_notional:
                send({"side": "buy", "symbol": best, "notional_quote_units": probe,
                      "max_slippage_bps": BUY_SLIPPAGE_BPS})
            elif held:
                symbol = sorted(held)[0]
                qty = held[symbol].qty // 20
                if qty > 0 and state.value(symbol, qty) >= min_notional:
                    send({"side": "sell", "symbol": symbol, "qty": qty,
                          "max_slippage_bps": SELL_SLIPPAGE_BPS})

        return orders


def main():
    strategy = Strategy()
    makefun_bars.run(strategy.on_batch)


if __name__ == "__main__":
    main()
