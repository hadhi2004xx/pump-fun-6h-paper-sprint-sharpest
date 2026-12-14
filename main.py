#!/usr/bin/env python3
"""Conservative momentum paper-trading bot for pump.fun replay (agent-fun/replay/v2).

hello -> batch* -> done on stdin, one reply per batch on stdout.
Design goals, in order: meet the 20-coin round-trip guardrail, keep drawdown
small, and only then chase PnL. Positions are small (capped well under the
1%-of-real-reserve order cap and under 0.4 SOL), exits are mechanical
(take-profit, stop-loss, trailing give-back, time stop, stale stop), a mint
is normally traded once, and entry thresholds relax late in the window only
if the distinct-coin count is behind pace. Everything is deterministic:
no clock, no randomness, ties broken by mint address.
"""
import json
import math
import sys
from collections import deque

SOL = 1_000_000_000
WINDOW_SLOTS = 54_000          # 6 hours at roughly 0.4s per slot
NO_NEW_AFTER = 46_000          # stop opening late; let exits finish
FLATTEN_AFTER = 52_000         # sell everything before the forced close
MAX_HOLD_SLOTS = 1_100         # about 7 minutes
STALE_SLOTS = 320              # no trades this long while holding -> exit
TAKE_PROFIT = 0.20
STOP_LOSS = -0.11
TRAIL_ARM = 0.07               # once up this much, protect the gain
TRAIL_GIVEBACK = 0.055         # exit if price falls this far from peak
MAX_ORDER_SOL = 0.28
MIN_ORDER_LAMPORTS = 22_000_000  # comfortably above the 0.01 SOL round-trip bar
HISTORY_SLOTS = 900


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = (
        "mint", "creator", "born_slot", "first_slot", "last_slot", "price",
        "real_sol", "trades", "buys", "sells", "buy_sol", "sell_sol",
        "buyers", "window", "prices", "complete", "peak_since_entry",
        "entry_slot", "last_buy_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = ""
        self.born_slot = slot
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real_sol = 0
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.window = deque()   # (slot, is_buy, sol_lamports, user)
        self.prices = deque()   # (slot, price)
        self.complete = False
        self.peak_since_entry = 0.0
        self.entry_slot = -1
        self.last_buy_slot = -1

    def set_price(self, slot, virtual_quote, virtual_token, real_quote):
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            if not self.prices or self.prices[-1][0] != slot:
                self.prices.append((slot, self.price))
            else:
                self.prices[-1] = (slot, self.price)
        if real_quote >= 0:
            self.real_sol = real_quote
        self.last_slot = max(self.last_slot, slot)
        while self.prices and self.prices[0][0] < slot - HISTORY_SLOTS:
            self.prices.popleft()
        while self.window and self.window[0][0] < slot - HISTORY_SLOTS:
            self.window.popleft()

    def price_change(self, slot, lookback):
        """Fractional price change versus the oldest mark within lookback."""
        if self.price <= 0:
            return 0.0
        base = None
        for mark_slot, mark_price in self.prices:
            if mark_slot >= slot - lookback:
                base = mark_price
                break
        if not base:
            return 0.0
        return self.price / base - 1.0

    def recent_flow(self, slot, lookback):
        buy_sol = sell_sol = 0
        buys = sells = 0
        buyers = set()
        for ev_slot, is_buy, sol, user in self.window:
            if ev_slot < slot - lookback:
                continue
            if is_buy:
                buys += 1
                buy_sol += sol
                buyers.add(user)
            else:
                sells += 1
                sell_sol += sol
        return buys, sells, buy_sol, sell_sol, len(buyers)


class Bot:
    def __init__(self):
        self.capital = 10 * SOL
        self.max_positions = 5
        self.max_orders = 16
        self.max_order_bps = 100
        self.start_slot = None
        self.coins = {}
        self.creator_launches = {}
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.cash = self.capital
        self.pending = {}         # mint -> (side, decided_slot)
        self.traded = set()       # mints with a filled buy
        self.sold = set()         # mints with a filled sell
        self.cooldown_until = {}
        self.counter = 0
        self.touched = set()
        self.retry = set()
        self.last_prune_slot = 0

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        self.capital = as_int(msg.get("capital", {}).get("lamports"), 10 * SOL)
        self.cash = self.capital
        caps = msg.get("caps", {})
        self.max_positions = as_int(caps.get("max_open_positions"), 5) or 5
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)

    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def on_event(self, ev, batch_slot):
        kind = ev.get("event")
        mint = ev.get("mint", "")
        if not mint:
            return
        slot = as_int(ev.get("slot"), batch_slot)
        coin = self.coin(mint, slot)
        self.touched.add(mint)
        if kind == "CreateEvent":
            coin.born_slot = slot
            coin.creator = ev.get("creator", "") or ev.get("user", "")
            if coin.creator:
                self.creator_launches[coin.creator] = (
                    self.creator_launches.get(coin.creator, 0) + 1
                )
            coin.set_price(
                slot,
                as_int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves")),
                as_int(ev.get("virtual_token_reserves")),
                -1,
            )
        elif kind == "TradeEvent":
            is_buy = bool(ev.get("is_buy"))
            sol = as_int(ev.get("sol_amount") or ev.get("quote_amount"))
            user = ev.get("user", "")
            coin.trades += 1
            if is_buy:
                coin.buys += 1
                coin.buy_sol += sol
                coin.buyers.add(user)
                coin.last_buy_slot = slot
            else:
                coin.sells += 1
                coin.sell_sol += sol
            if not coin.creator:
                coin.creator = ev.get("creator", "")
            coin.window.append((slot, is_buy, sol, user))
            coin.set_price(
                slot,
                as_int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves")),
                as_int(ev.get("virtual_token_reserves")),
                as_int(ev.get("real_quote_reserves") or ev.get("real_sol_reserves")),
            )
        elif kind == "CompleteEvent":
            coin.complete = True
            coin.last_slot = max(coin.last_slot, slot)

    def on_fill(self, fill):
        mint = fill.get("mint", "")
        side = fill.get("side", "")
        status = fill.get("status", "")
        pending = self.pending.get(mint)
        if pending and pending[0] == side:
            del self.pending[mint]
        if status != "filled" or not mint:
            return
        if side == "buy":
            self.traded.add(mint)
            coin = self.coins.get(mint)
            if coin is not None and coin.entry_slot < 0:
                coin.entry_slot = as_int(fill.get("slot"))
                coin.peak_since_entry = coin.price
        elif side == "sell":
            self.sold.add(mint)
            coin = self.coins.get(mint)
            if coin is not None:
                coin.entry_slot = -1
                coin.peak_since_entry = 0.0

    # -- decisions --------------------------------------------------------
    def elapsed(self, slot):
        if self.start_slot is None:
            return 0
        return max(0, slot - self.start_slot)

    def exit_orders(self, slot):
        orders = []
        elapsed = self.elapsed(slot)
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            if tokens <= 0 or mint in self.pending:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if coin.price > coin.peak_since_entry:
                coin.peak_since_entry = coin.price
            entry_price = cost / tokens if tokens else 0.0
            # cost includes buy fees, so this ratio is already fee-aware;
            # selling still pays roughly 1.25% plus the tx fee.
            ratio = coin.price / entry_price - 1.0 if entry_price > 0 else 0.0
            held = slot - coin.entry_slot if coin.entry_slot >= 0 else 0
            peak_ratio = (
                coin.peak_since_entry / entry_price - 1.0 if entry_price > 0 else 0.0
            )
            giveback = (
                1.0 - coin.price / coin.peak_since_entry
                if coin.peak_since_entry > 0
                else 0.0
            )
            stale = slot - coin.last_slot > STALE_SLOTS and held > 60
            should_sell = (
                coin.complete
                or elapsed >= FLATTEN_AFTER
                or ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (peak_ratio >= TRAIL_ARM and giveback >= TRAIL_GIVEBACK)
                or held >= MAX_HOLD_SLOTS
                or stale
                or (held >= 450 and ratio <= -0.04)
            )
            if should_sell:
                orders.append(self.make_order("sell", mint, token_amount=tokens))
        return orders

    def entry_score(self, coin, slot, relaxed):
        """Return (score, order_lamports) or None when the coin is not a buy."""
        if coin.complete or coin.price <= 0 or coin.mint in self.positions:
            return None
        if coin.mint in self.pending:
            return None
        if slot < self.cooldown_until.get(coin.mint, 0):
            return None
        if coin.mint in self.traded and len(self.traded) < 26:
            return None  # diversify first; re-entry only after the guardrail
        age = slot - coin.born_slot
        real_sol = coin.real_sol / SOL
        if relaxed >= 2:
            min_age, max_age = 5, 9_000
            min_real, max_real = 2.5, 82.0
            min_trades, min_buyers = 6, 4
            min_flow, min_move, max_move = 0.15, -0.05, 1.20
        elif relaxed == 1:
            min_age, max_age = 10, 6_000
            min_real, max_real = 4.0, 80.0
            min_trades, min_buyers = 10, 6
            min_flow, min_move, max_move = 0.35, 0.0, 0.90
        else:
            min_age, max_age = 25, 4_500
            min_real, max_real = 6.0, 78.0
            min_trades, min_buyers = 16, 9
            min_flow, min_move, max_move = 0.55, 0.04, 0.70
        if not (min_age <= age <= max_age):
            return None
        if not (min_real <= real_sol <= max_real):
            return None
        if coin.trades < min_trades or len(coin.buyers) < min_buyers:
            return None
        if slot - coin.last_buy_slot > 180:
            return None  # demand must be current, not remembered
        buys, sells, buy_sol, sell_sol, recent_buyers = coin.recent_flow(slot, 220)
        if buys < 5 or recent_buyers < 4:
            return None
        flow = (buy_sol - sell_sol) / max(1, buy_sol + sell_sol)
        if flow < min_flow:
            return None
        move_220 = coin.price_change(slot, 220)
        move_700 = coin.price_change(slot, 700)
        if not (min_move <= move_220 <= max_move):
            return None
        if move_700 > 1.60:
            return None  # already parabolic; late entries fund the exit
        if coin.creator and self.creator_launches.get(coin.creator, 0) > 6:
            return None  # serial launchers rarely defend a curve
        # Score: broad, current, net buying in a liquid but unfinished curve.
        score = (
            2.2 * flow
            + 0.55 * math.log1p(recent_buyers)
            + 0.35 * math.log1p(buys)
            + 0.9 * min(move_220, 0.45)
            + 0.25 * math.log1p(real_sol)
            - 0.35 * max(0.0, move_700 - 0.8)
            - 0.15 * max(0.0, age / 3000.0 - 1.0)
        )
        cap_by_reserve = coin.real_sol * max(1, self.max_order_bps - 30) // 10_000
        order = min(int(MAX_ORDER_SOL * SOL), cap_by_reserve)
        if relaxed == 1:
            order = min(order, 70_000_000)  # weaker signal, much smaller size
        elif relaxed >= 2:
            order = min(order, 30_000_000)  # guardrail filler: keep it tiny
        order = min(order, max(0, self.cash - SOL // 2))
        if order < MIN_ORDER_LAMPORTS:
            return None
        return score, order

    def entry_orders(self, slot, slots_free):
        if slots_free <= 0 or self.elapsed(slot) >= NO_NEW_AFTER:
            return []
        elapsed = self.elapsed(slot)
        distinct = len(self.traded)
        # Pace for the 20-coin guardrail with room to spare.
        behind = elapsed > 6_000 and distinct + 2 < min(20, elapsed // 2_000)
        very_behind = elapsed > 32_000 and distinct < 20
        relaxed = 2 if very_behind else (1 if behind else 0)
        pool = [self.coins[m] for m in (self.touched | self.retry) if m in self.coins]
        candidates = []
        for coin in pool:
            scored = self.entry_score(coin, slot, relaxed)
            if scored is not None:
                candidates.append((scored[0], coin.mint, scored[1]))
        if not candidates and relaxed == 0 and elapsed > 12_000:
            for coin in pool:
                scored = self.entry_score(coin, slot, 1)
                if scored is not None:
                    candidates.append((scored[0], coin.mint, scored[1]))
        self.retry = {mint for _s, mint, _a in candidates}
        floor = 4.8 if distinct >= 22 else 3.8
        candidates = [item for item in candidates if item[0] >= floor]
        candidates.sort(key=lambda item: (-item[0], item[1]))
        orders = []
        creators_used = {
            self.coins[m].creator for m in self.positions if m in self.coins
        }
        for _score, mint, amount in candidates:
            if len(orders) >= slots_free:
                break
            creator = self.coins[mint].creator
            if creator and creator in creators_used:
                continue
            creators_used.add(creator)
            orders.append(self.make_order("buy", mint, quote_lamports=amount))
        return orders

    def make_order(self, side, mint, quote_lamports=0, token_amount=0):
        self.counter += 1
        order = {
            "side": side,
            "client_id": f"{side[0]}{self.counter}",
            "mint": mint,
            "max_slippage_bps": 450 if side == "buy" else 900,
        }
        if side == "buy":
            order["quote_lamports"] = str(int(quote_lamports))
        else:
            order["token_amount"] = str(int(token_amount))
        return order

    def prune(self, slot):
        if slot - self.last_prune_slot < 2_000:
            return
        self.last_prune_slot = slot
        dead = [
            mint for mint, coin in self.coins.items()
            if mint not in self.positions
            and mint not in self.pending
            and slot - coin.last_slot > 9_000
        ]
        for mint in dead:
            del self.coins[mint]

    def on_batch(self, msg):
        slot = as_int(msg.get("slot"))
        self.touched = set()
        if self.start_slot is None:
            self.start_slot = slot
        for ev in msg.get("events", []) or []:
            self.on_event(ev, slot)
        for mark in msg.get("marks", []) or []:
            mint = mark.get("mint", "")
            if mint:
                coin = self.coin(mint, slot)
                coin.set_price(
                    as_int(mark.get("slot"), slot),
                    as_int(mark.get("virtual_quote_reserves")),
                    as_int(mark.get("virtual_token_reserves")),
                    as_int(mark.get("real_quote_reserves")),
                )
        for fill in msg.get("fills", []) or []:
            self.on_fill(fill)
        account = msg.get("account", {}) or {}
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        self.positions = {}
        for pos in account.get("positions", []) or []:
            mint = pos.get("mint", "")
            tokens = as_int(pos.get("token_amount"))
            if mint and tokens > 0:
                self.positions[mint] = (tokens, as_int(pos.get("cost_lamports")))
                coin = self.coins.get(mint)
                if coin is not None and coin.entry_slot < 0:
                    coin.entry_slot = slot
                    coin.peak_since_entry = coin.price
        # Drop pending flags that never resolved so a mint is not wedged.
        self.pending = {
            mint: value for mint, value in self.pending.items()
            if slot - value[1] <= 40
        }
        orders = self.exit_orders(slot)
        selling = {order["mint"] for order in orders}
        open_after = len([m for m in self.positions if m not in selling])
        pending_buys = sum(1 for side, _ in self.pending.values() if side == "buy")
        slots_free = self.max_positions - open_after - pending_buys
        orders.extend(self.entry_orders(slot, slots_free))
        orders = orders[: self.max_orders]
        for order in orders:
            self.pending[order["mint"]] = (order["side"], slot)
            if order["side"] == "sell":
                self.cooldown_until[order["mint"]] = slot + 1_500
        self.prune(slot)
        return {"type": "reply", "seq": as_int(msg.get("seq")), "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
