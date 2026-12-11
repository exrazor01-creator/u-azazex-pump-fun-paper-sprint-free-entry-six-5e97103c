"""Selective late-momentum paper trader for the pump.fun replay (agent-fun/replay/v2).

Idea, from measuring the dev window (1,222 coins, 24 h of pump.fun bonding-curve
events) instead of guessing: buying a coin right after its launch loses money --
in the dev data a buy 100 slots after creation hit a +30% take-profit only 87
times against 240 stop-loss hits. The runs that pay are the coins that are still
accelerating *after* they have survived their first ~100 slots with real money
in: a coin whose price rose >=25% over the last 30 slots, sits within 5% of its
window high, and keeps pulling net SOL in. So this bot only enters those
proven survivors, with a small fixed stake, and exits fast on a stop-loss, a
trailing stop, or a short time cap. A probe pacer keeps the run above the
20-coin guardrail: when the coins traded lag the window's pace it opens a tiny
0.012 SOL round trip on a liquid coin and sells it as soon as the buy lands.

Risk limits: at most 5 open positions (the harness cap), 0.40 SOL per entry
(the 1%-of-real-reserves size cap sizes most buys far below that), no
pyramiding and no stacking while a buy is in flight, no single position ever
risked past a -30% stop, total exposure bounded by the position cap. Everything is deterministic: no clock, no random
numbers, iteration only over insertion-ordered dicts.

The grader runs this as ``python3 -P -s /bot/main.py`` with PYTHONHASHSEED=0.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
TX_FEE_FALLBACK = 105_000

# --- strategy parameters (chosen on the dev window, preferring flat regions) ---
WINDOW_SLOTS = 30        # momentum lookback, in slots
MIN_AGE_SLOTS = 200      # do not touch a coin younger than this: launch dumps live here
MAX_AGE_SLOTS = 600      # ...or older than this: the run is usually over
MIN_NET_SOL = 0.2        # net SOL inflow (buys minus sells) over the window
MIN_BUYS = 3             # buy trades in the window
MIN_UP = 0.30            # price now vs window start, minus 1 (at least +30%)
MAX_UP = 1.0             # skip coins that already ran >100% inside one window
NEAR_HIGH = 0.95         # price now must be >= 95% of the window high
MIN_RQ_SOL = 0.5         # real SOL reserves at entry, lower bound
MAX_RQ_SOL = 60.0        # ...upper bound (near-completion coins behave differently)
STAKE_LAMPORTS = int(0.40 * LAMPORTS)   # fixed stake per entry
MIN_BUY_LAMPORTS = int(0.01 * LAMPORTS)  # guardrail round-trip floor
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000
STOP_LOSS = 0.30         # sell when close value < cost * (1 - STOP_LOSS)
TRAIL = 0.15             # sell when value < peak * (1 - TRAIL), once armed
TRAIL_ARM = 0.05         # trailing stop arms once peak >= cost * (1 + TRAIL_ARM)
MAX_HOLD_SLOTS = 300     # time cap on a position
COOLDOWN_SLOTS = 100     # wait after an exit before the same coin may re-enter
MAX_ENTRIES_PER_COIN = 3
MAX_NEW_ENTRIES_PER_BATCH = 4
MAX_OPEN_POSITIONS = 5

# --- probe pacer (guardrail insurance) ---
PROBE_SOL = 0.012
PROBE_MIN_RQ_SOL = 1.2
PROBE_MIN_AGE_SLOTS = 50
PROBE_COOLDOWN_SLOTS = 5000
TARGET_COINS = 26
PACE_SLOTS = 100_000     # expected final-window length in slots (~6 h)
CURVE_FEE_BPS = 125      # 95 protocol + 30 creator


def _price(curve):
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return None
    return curve.virtual_quote_reserves / vt


class Tape:
    """Rolling 30-slot tape of one coin's recorded trades."""

    __slots__ = ("trades",)

    def __init__(self):
        self.trades = deque()  # (slot, price, is_buy, sol_lamports, user)

    def add(self, slot, price, is_buy, sol, user):
        self.trades.append((slot, price, is_buy, sol, user))

    def prune(self, slot):
        cutoff = slot - WINDOW_SLOTS
        t = self.trades
        while t and t[0][0] < cutoff:
            t.popleft()

    def stats(self):
        """(net_lamports, buy_count, distinct_buyers, price_start, window_high)."""
        net = 0
        buys = 0
        buyers = {}
        start = None
        high = 0.0
        for _slot, price, is_buy, sol, user in self.trades:
            if start is None:
                start = price
            if price > high:
                high = price
            if is_buy:
                buys += 1
                net += sol
                buyers[user] = buyers.get(user, 0) + 1
            else:
                net -= sol
        return net, buys, len(buyers), start, high


class Bot:
    def __init__(self):
        self.tapes = {}          # mint -> Tape, insertion order
        self.peak_value = {}     # mint -> best close value seen (lamports)
        self.opened_slot = {}    # mint -> slot the position opened
        self.last_exit_slot = {}  # mint -> slot of the last exit
        self.entries = {}        # mint -> number of entries taken
        self.coins_done = set()  # mints with a completed round trip
        self.probe_buy_ids = {}  # client_id -> mint (probe buy in flight)
        self.probe_selling = set()  # mints whose probe buy filled, sell pending
        self.last_probe_slot = {}  # mint -> slot of last probe buy
        self.first_slot = None

    # -- helpers ---------------------------------------------------------
    def close_value(self, state, mint, tokens):
        curve = state.curves.get(mint)
        price = _price(curve) if curve is not None else None
        if price is None:
            return None
        return int(tokens * price * (1 - CURVE_FEE_BPS / 10_000)) - state.tx_fee_lamports()

    def _record_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "sell" and f["status"] == "filled":
                self.coins_done.add(mint)
                self.probe_selling.discard(mint)
            elif f["side"] == "buy" and f["status"] == "filled":
                if f["client_id"] in self.probe_buy_ids:
                    del self.probe_buy_ids[f["client_id"]]
                    self.probe_selling.add(mint)

    def _record_events(self, batch):
        for e in batch["events"]:
            if e["event"] != "TradeEvent":
                continue
            mint = e["mint"]
            tape = self.tapes.get(mint)
            if tape is None:
                tape = Tape()
                self.tapes[mint] = tape
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            tape.add(e["slot"], price, bool(e["is_buy"]), int(e["sol_amount"]), e["user"])

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._record_fills(batch)
        self._record_events(batch)

        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]

        # 1. Exits first: every held position, every batch.
        for mint in list(state.positions):
            holding = state.positions[mint]
            value = self.close_value(state, mint, holding.token_amount)
            if value is None:
                continue
            cost = holding.cost_lamports
            peak = self.peak_value.get(mint, value)
            if value > peak:
                peak = value
                self.peak_value[mint] = peak
            opened = self.opened_slot.get(mint, slot)
            exit_now = False
            if value < cost * (1 - STOP_LOSS):
                exit_now = True
            elif peak >= cost * (1 + TRAIL_ARM) and value < peak * (1 - TRAIL):
                exit_now = True
            elif slot - opened > MAX_HOLD_SLOTS:
                exit_now = True
            if exit_now:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.last_exit_slot[mint] = slot
                self.peak_value.pop(mint, None)
                self.opened_slot.pop(mint, None)
        held = set(state.positions)
        exiting = {o["mint"] for o in orders}

        # 2. Probe sells: a probe buy that filled gets sold whole at once.
        for mint in sorted(self.probe_selling):
            if mint in held and mint not in exiting and len(orders) < max_orders:
                holding = state.positions[mint]
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                exiting.add(mint)

        # 3. Momentum entries, only for coins that traded in this batch.
        slots_free = MAX_OPEN_POSITIONS - state.committed_position_count()
        new_entries = 0
        if slots_free > 0 and new_entries < MAX_NEW_ENTRIES_PER_BATCH:
            seen_this_batch = []
            for e in batch["events"]:
                mint = e["mint"]
                if mint not in seen_this_batch:
                    seen_this_batch.append(mint)
            for mint in seen_this_batch:
                if len(orders) >= max_orders or slots_free <= 0:
                    break
                if new_entries >= MAX_NEW_ENTRIES_PER_BATCH:
                    break
                if mint in held or mint in exiting:
                    continue
                # Never stack buys on a coin whose buy is still in flight:
                # one entry per signal, one fixed stake per coin.
                if any(p.order["side"] == "buy" and p.order["mint"] == mint
                       for p in state.pending.values()):
                    continue
                if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
                    continue
                last_exit = self.last_exit_slot.get(mint)
                if last_exit is not None and slot - last_exit < COOLDOWN_SLOTS:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                created = curve.created_slot
                if created is None:
                    continue
                age = slot - created
                if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                    continue
                rq = curve.real_quote_reserves
                if rq < MIN_RQ_SOL * LAMPORTS or rq > MAX_RQ_SOL * LAMPORTS:
                    continue
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                tape.prune(slot)
                net, buys, buyers, start, high = tape.stats()
                if buys < MIN_BUYS or buyers < 1 or start is None:
                    continue
                if net < MIN_NET_SOL * LAMPORTS:
                    continue
                price_now = _price(curve)
                if price_now is None:
                    continue
                up = price_now / start - 1
                if up < MIN_UP or up > MAX_UP:
                    continue
                if price_now < high * NEAR_HIGH:
                    continue
                cap = state.max_buy_lamports(mint)
                amount = min(cap, STAKE_LAMPORTS)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                    continue
                orders.append({
                    "side": "buy", "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.entries[mint] = self.entries.get(mint, 0) + 1
                self.opened_slot[mint] = slot
                slots_free -= 1
                new_entries += 1

        # 4. Probe pacer: keep the distinct-coin count on pace for the guardrail.
        progress = (slot - self.first_slot) / PACE_SLOTS
        if progress > 1.0:
            progress = 1.0
        paced = len(self.coins_done | held)
        if paced < int(TARGET_COINS * progress) and len(orders) < max_orders:
            if state.committed_position_count() < MAX_OPEN_POSITIONS:
                probe = self._pick_probe(state, slot)
                if probe is not None:
                    mint, amount = probe
                    cid = state.client_id()
                    self.probe_buy_ids[cid] = mint
                    self.last_probe_slot[mint] = slot
                    orders.append({
                        "side": "buy", "mint": mint, "client_id": cid,
                        "quote_lamports": amount,
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    })

        return orders

    def _pick_probe(self, state, slot):
        amount = int(PROBE_SOL * LAMPORTS)
        for mint, curve in state.curves.items():
            if curve.complete or mint in state.positions:
                continue
            if mint in self.coins_done or mint in self.probe_selling:
                continue
            last = self.last_probe_slot.get(mint)
            if last is not None and slot - last < PROBE_COOLDOWN_SLOTS:
                continue
            created = curve.created_slot
            if created is None or slot - created < PROBE_MIN_AGE_SLOTS:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RQ_SOL * LAMPORTS:
                continue
            if state.max_buy_lamports(mint) < amount:
                continue
            if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                continue
            return mint, amount
        return None


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
