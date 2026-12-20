#!/usr/bin/env python3
"""Hourly Solana paper-trading bot (agent-fun/bars-replay/v1).

Strategy in one paragraph: every bar we update each symbol's close history
(warm-up bars included). Every few bars we refresh target weights from a
risk-adjusted momentum score (6h/12h/24h returns and an EMA trend gap,
divided by recent hourly volatility), keep only the strongest handful of
assets, size them inverse-volatility under the per-symbol weight cap, and
scale total exposure by a market-regime gauge (median 24h return and the
breadth of assets in an uptrend) so the bot is near-fully invested in a
rising tape and mostly in cash in a falling one -- long-only, no leverage,
which is what beating an equal-weight buy-and-hold over a 3-day window
requires. Between refreshes we only execute toward the stored targets
(sell proceeds cannot fund buys in the same reply, so rotations complete
over two bars) and enforce a volatility-aware trailing exit. A no-trade
band keeps turnover, and therefore fees, low. Deterministic: no clock, no
randomness, no network, no environment reads.
"""

import json
import math
import sys

# --- tunables (kept round on purpose: robustness over dev-window fit) ---
REBALANCE_EVERY = 12       # bars between target refreshes (hourly signal is mostly noise)
MAX_HOLDINGS = 6           # strongest names only; selection error is real, stay broad
WEIGHT_CAP = 0.24          # just under the 25% harness cap
NO_TRADE_BAND = 0.05       # ignore target gaps under 5% of equity
MIN_ORDER_USD = 25.0       # well above the $1 minimum notional
BUY_SLIPPAGE_BPS = 500     # refuse a buy if next open gaps >5% from close
SELL_SLIPPAGE_BPS = 900    # exits should almost always fill
COOLDOWN_BARS = 6          # after a trailing exit, sit out this long
MIN_TRADES_TARGET = 10     # guardrail is 8 filled trades; aim a little over


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class SymbolState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "peak", "cooldown_until")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.peak = 0.0
        self.cooldown_until = -1

    def add(self, close):
        self.closes.append(close)
        if len(self.closes) > 240:
            del self.closes[:-240]
        for attr, span in (("ema_fast", 6), ("ema_slow", 24)):
            prev = getattr(self, attr)
            alpha = 2.0 / (span + 1)
            setattr(self, attr, close if prev is None else prev + alpha * (close - prev))
        self.peak = max(self.peak, close)

    def ret(self, bars):
        if len(self.closes) <= bars:
            bars = len(self.closes) - 1
        if bars <= 0:
            return 0.0
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def vol(self, bars=24):
        c = self.closes[-(bars + 1):]
        if len(c) < 4:
            return 0.01
        rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def score(self):
        """Risk-adjusted momentum: multi-horizon return + trend, per unit vol."""
        # Slow momentum only: 6h moves in these assets mean-revert more
        # than they continue, so the short horizon enters as a small
        # dip-buying term inside a 12-24h uptrend, never as the signal.
        mom = -0.15 * self.ret(6) + 0.40 * self.ret(12) + 0.60 * self.ret(24)
        trend = (self.ema_fast / self.ema_slow - 1.0) if self.ema_slow else 0.0
        return (mom + 0.8 * trend) / (self.vol() * math.sqrt(12) + 0.008)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: 10 ** s["price_scale"] for s in hello["symbols"]}
        self.quote_scale = 10 ** hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.state = {s: SymbolState() for s in self.symbols}
        self.targets = {}          # symbol -> target weight of equity
        self.last_refresh = -10 ** 9
        self.tradable_bars = 0
        self.filled_trades = 0
        self.order_seq = 0
        self.started = False       # have we made the opening allocation?

    # ---- signal -------------------------------------------------------
    def refresh_targets(self, seq):
        scored = []
        for sym in self.symbols:
            st = self.state[sym]
            if len(st.closes) >= 4 and seq > st.cooldown_until:
                scored.append((st.score(), sym))
        if not scored:
            return
        scored.sort(reverse=True)

        rets24 = [self.state[s].ret(24) for s in self.symbols if len(self.state[s].closes) >= 4]
        rets12 = [self.state[s].ret(12) for s in self.symbols if len(self.state[s].closes) >= 4]
        breadth = 0.0
        counted = 0
        for sym in self.symbols:
            st = self.state[sym]
            if st.ema_slow and len(st.closes) >= 12:
                counted += 1
                breadth += 1.0 if st.ema_fast > st.ema_slow else 0.0
        breadth = breadth / counted if counted else 0.5
        med24 = median(rets24)
        med_vol = median([self.state[s].vol() for s in self.symbols])

        # Regime gauge: ~55% invested in a flat tape, near-full in a rising
        # one, mostly cash when the median asset is falling hard.
        # 24h median is the anchor; the 12h median lets exposure rebuild
        # sooner after a V-turn instead of waiting a full day to confirm.
        exposure = 0.52 + 0.46 * math.tanh(
            med24 / 0.026 + median(rets12) / 0.035 + (breadth - 0.5) * 1.6
        )
        if med_vol > 0.012:                      # storm tape: trim a little
            exposure *= 0.88
        exposure = clamp(exposure, 0.08, 0.98)

        # Only hold names with a positive score; if none qualify (deep
        # sell-off) keep a toe-hold in the two least-bad, low-vol names so
        # a rebound is not missed entirely and trades keep accruing.
        chosen = [(sc, s) for sc, s in scored if sc > 0][:MAX_HOLDINGS]
        if not chosen:
            chosen = scored[:2]
            exposure = min(exposure, 0.16)
        elif len(chosen) < 4:
            # Fewer strong names than the weight cap needs for full
            # exposure: accept the lower invested share rather than
            # diluting into weak names.
            exposure = min(exposure, WEIGHT_CAP * len(chosen) + 0.04)

        # Inverse-volatility sizing, tilted by score, capped per name.
        raw = {}
        for sc, sym in chosen:
            tilt = 1.0 + clamp(sc, -1.0, 2.0) * 0.25
            raw[sym] = tilt / self.state[sym].vol()
        total = sum(raw.values())
        targets = {}
        for sym, w in raw.items():
            targets[sym] = min(WEIGHT_CAP, exposure * w / total)
        # Redistribute any cap overflow once, to names still under the cap.
        leftover = exposure - sum(targets.values())
        room = {s: WEIGHT_CAP - w for s, w in targets.items() if WEIGHT_CAP - w > 0.005}
        if leftover > 0.01 and room:
            room_total = sum(room.values())
            for sym, r in room.items():
                targets[sym] += min(r, leftover * r / room_total)
        self.targets = targets
        self.last_refresh = seq

    def opening_allocation(self):
        """With almost no history, hold a small majors-only stake (the
        three lowest-beta names, 30% invested) instead of either sitting
        in cash while a rally runs or shadowing buy-and-hold into a
        sell-off; the first signal refresh at bar 12 then takes over."""
        majors = [s for s in ("SOL", "WETH", "JITOSOL") if s in self.state]
        if not majors:
            majors = self.symbols[:3]
        self.targets = {s: 0.30 / len(majors) for s in majors}
        self.last_refresh = -REBALANCE_EVERY  # refresh as soon as data allows

    # ---- execution ----------------------------------------------------
    def decide(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.state:
                self.state[sym].add(int(bar["c"]) / self.scale[sym])
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        if seq < self.warmup:
            return []
        self.tradable_bars += 1

        account = batch["account"]
        cash = int(account["cash_quote_units"]) / self.quote_scale
        equity = int(account["equity_quote_units"]) / self.quote_scale
        if equity <= 0:
            return []
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        qty_scale = {s["symbol"]: 10 ** s["qty_scale"] for s in self.hello["symbols"]}
        held_value = {}
        for sym, qty in positions.items():
            st = self.state[sym]
            price = st.closes[-1] if st.closes else 0.0
            held_value[sym] = qty / qty_scale[sym] * price

        history = max((len(self.state[s].closes) for s in self.symbols), default=0)
        if not self.started:
            self.started = True
            if history < 12:
                self.opening_allocation()
            else:
                self.refresh_targets(seq)
        elif seq - self.last_refresh >= REBALANCE_EVERY and history >= 8:
            self.refresh_targets(seq)

        # Trailing exit, checked every bar: a held name that has fallen
        # far from its peak with a negative score is cut to zero and
        # cooled down, whatever the refresh schedule says.
        for sym in list(held_value):
            st = self.state[sym]
            if not st.closes or st.peak <= 0:
                continue
            drawdown = 1.0 - st.closes[-1] / st.peak
            limit = max(0.06, 4.5 * st.vol())
            if drawdown > limit and st.score() < 0:
                self.targets.pop(sym, None)
                st.cooldown_until = seq + COOLDOWN_BARS
                st.peak = st.closes[-1]

        # Guardrail insurance: if fills are scarce late into the window,
        # narrow the no-trade band so ordinary rebalancing still trades.
        band = NO_TRADE_BAND
        if self.tradable_bars >= 30 and self.filled_trades < MIN_TRADES_TARGET:
            band = 0.012

        orders = []

        def next_id():
            self.order_seq += 1
            return f"o{self.order_seq}"

        # Sells first (their proceeds only become cash next bar).
        for sym in sorted(held_value):
            target_usd = self.targets.get(sym, 0.0) * equity
            excess = held_value[sym] - target_usd
            if excess < max(MIN_ORDER_USD, band * equity):
                continue
            qty = positions[sym]
            if target_usd < MIN_ORDER_USD or excess > 0.85 * held_value[sym]:
                sell_qty = qty
            else:
                sell_qty = int(qty * excess / held_value[sym])
            if sell_qty > 0:
                orders.append({
                    "side": "sell", "client_id": next_id(), "symbol": sym,
                    "qty": str(sell_qty), "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })

        # Buys, strongest target first, limited to cash actually on hand.
        buy_list = []
        for sym, weight in self.targets.items():
            gap = weight * equity - held_value.get(sym, 0.0)
            if gap >= max(MIN_ORDER_USD, band * equity):
                buy_list.append((self.state[sym].score(), sym, gap))
        buy_list.sort(reverse=True)
        spendable = cash * 0.995
        for _sc, sym, gap in buy_list:
            amount = min(gap, spendable)
            if amount < MIN_ORDER_USD:
                continue
            spendable -= amount
            orders.append({
                "side": "buy", "client_id": next_id(), "symbol": sym,
                "notional_quote_units": str(int(amount * self.quote_scale)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
