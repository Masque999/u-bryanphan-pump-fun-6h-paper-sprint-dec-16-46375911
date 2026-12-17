"""Momentum paper-trading bot for the pump.fun 6-hour replay (agent-fun/replay/v2).

The harness speaks first with a hello line (capital, caps, fees, latency in
slots), then sends one batch per slot holding that slot's events, marks,
fills and the account.  Every batch gets exactly one reply line echoing its
seq, carrying the orders decided on that slot.  This file implements that
wire itself and keeps the whole strategy in one place.

Strategy, in plain terms: chasing a pump.fun coin while it is vertical
means buying the top after fees and slippage, so this bot does the
opposite.  It waits for a coin that has already proven demand -- a real
reserve of several SOL and a price that once ran to at least three times
its launch price -- then buys the pullback once the price is at most 70%
of that peak, the fall has stabilised over the last minute or so, and
recent flow is net buying again.  Each buy is sized at the harness cap
(1% of the real reserve) up to a fixed stake.  Winners are left to run
behind a trailing stop; losers are cut on a hard stop, and anything that
stops making new highs is sold so the five position slots keep recycling
into fresh candidates.  That recycling is also what clears the guardrail
of round trips on at least twenty distinct coins.

Everything is deterministic: no clock, no environment, no randomness, and
candidates are ranked by an explicit score with the mint as tie-break, so
the two graded executions produce byte-identical action logs.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 8.0            # real reserve must show real demand first
MAX_REAL_SOL = 70.0           # too close to curve completion: skip
MIN_PRICE_MULT = 1.8          # price vs launch price (virtual 30 SOL start)
MIN_PEAK_MULT = 3.0           # the coin must once have run at least this far
MAX_OF_PEAK = 0.70            # buy the pullback: price at most 70% of peak
MOMENTUM_SLOTS = 180          # look-back for stabilisation (~72 seconds)
MIN_MOMENTUM = -0.05          # no longer falling hard over the window
MIN_TRADES = 40               # trades seen on the coin before buying
MAX_AGE_SLOTS = 9_000         # only young coins (~1 hour) are candidates
STAKE_LAMPORTS = 250_000_000  # 0.25 SOL target stake, capped by the harness
MIN_BUY_LAMPORTS = 40_000_000  # below 0.04 SOL the fees eat the trade

# --- exit rules ----------------------------------------------------------
HARD_STOP = 0.75              # sell if value falls to 75% of cost
TRAIL_ARM = 1.25              # trailing stop arms once up 25%
TRAIL_KEEP = 0.80             # then sell on a fall to 80% of the peak value
STALE_SLOTS = 600             # no new high for ~4 minutes: sell
MAX_HOLD_SLOTS = 4_500        # hard time stop (~30 minutes)
SELL_SLIPPAGE_BPS = 2_500
BUY_SLIPPAGE_BPS = 1_500


class Coin:
    """Latest curve state plus the short price/flow history the rules need."""

    __slots__ = (
        "mint", "created_slot", "first_slot", "virtual_token", "virtual_quote",
        "real_quote", "trades", "complete", "samples", "flow", "buyers",
        "peak_price", "last_trade_slot",
    )

    def __init__(self, mint, slot, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.first_slot = slot
        self.virtual_token = 0
        self.virtual_quote = 0
        self.real_quote = 0
        self.trades = 0
        self.complete = False
        self.samples = deque()   # (slot, price) roughly every 15 slots
        self.flow = deque()      # (slot, signed lamports) recent trades
        self.buyers = set()
        self.peak_price = 0.0
        self.last_trade_slot = slot

    def price(self):
        if self.virtual_token <= 0:
            return 0.0
        return self.virtual_quote / self.virtual_token

    def note_sample(self, slot):
        p = self.price()
        if p <= 0:
            return
        if p > self.peak_price:
            self.peak_price = p
        if not self.samples or slot - self.samples[-1][0] >= 15:
            self.samples.append((slot, p))
        while self.samples and slot - self.samples[0][0] > MOMENTUM_SLOTS * 3:
            self.samples.popleft()

    def momentum(self, slot):
        """Price change over the momentum window, or None if too little data."""
        if not self.samples:
            return None
        now = self.price()
        then = None
        for s, p in self.samples:
            if s <= slot - MOMENTUM_SLOTS:
                then = p
            else:
                break
        if then is None or then <= 0:
            # fall back to the oldest sample if it is at least half a window old
            s0, p0 = self.samples[0]
            if slot - s0 < MOMENTUM_SLOTS // 2 or p0 <= 0:
                return None
            then = p0
        return now / then - 1.0

    def net_flow(self, slot):
        flow = self.flow
        while flow and slot - flow[0][0] > MOMENTUM_SLOTS:
            flow.popleft()
        total = 0
        for _, v in flow:
            total += v
        return total


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}      # mint -> (token_amount, cost_lamports)
        self.pending = {}        # client_id -> order dict
        self.bought = set()      # mints ever bought (one shot each)
        self.sold = set()
        self.entry_slot = {}     # mint -> slot the position was first seen
        self.peak_value = {}     # mint -> best estimated value / cost ratio
        self.peak_slot = {}      # mint -> slot of that best ratio
        self.next_id = 1
        self.slot = -1
        self.batches = 0

    # -- state folding -----------------------------------------------------
    def coin(self, mint, slot, created_slot=None):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot, created_slot)
            self.coins[mint] = c
        return c

    def apply_batch(self, batch):
        self.slot = batch["slot"]
        self.batches += 1
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
                if p["mint"] not in self.entry_slot:
                    self.entry_slot[p["mint"]] = self.slot
                    self.peak_value[p["mint"]] = 1.0
                    self.peak_slot[p["mint"]] = self.slot
        for m in batch["marks"]:
            c = self.coin(m["mint"], m["slot"])
            c.virtual_token = int(m["virtual_token_reserves"])
            c.virtual_quote = int(m["virtual_quote_reserves"])
            c.real_quote = int(m["real_quote_reserves"])
            c.note_sample(self.slot)
        changed = []
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                c = self.coin(mint, e["slot"], created_slot=e["slot"])
                c.virtual_token = int(e["virtual_token_reserves"])
                c.virtual_quote = int(e["virtual_quote_reserves"])
                c.real_quote = int(e.get("real_quote_reserves") or 0)
                c.note_sample(self.slot)
            elif kind == "TradeEvent":
                c = self.coin(mint, e["slot"])
                c.virtual_token = int(e["virtual_token_reserves"])
                c.virtual_quote = int(e["virtual_quote_reserves"])
                c.real_quote = int(e["real_quote_reserves"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                c.flow.append((e["slot"], amount if e.get("is_buy") else -amount))
                if e.get("is_buy") and e.get("user"):
                    if len(c.buyers) < 400:
                        c.buyers.add(e["user"])
                c.note_sample(self.slot)
                changed.append(mint)
            else:  # CompleteEvent and anything else terminal
                c = self.coin(mint, e["slot"])
                c.complete = True
        return changed

    # -- helpers -----------------------------------------------------------
    def committed(self):
        mints = set(self.positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                mints.add(o["mint"])
        return mints

    def free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self.tx_fee
            if o["side"] == "buy":
                free -= int(o["quote_lamports"])
        return free

    def max_buy(self, coin):
        if coin.complete:
            return 0
        return coin.real_quote * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def value_ratio(self, mint):
        """Estimated sale proceeds over cost, price impact included."""
        tokens, cost = self.positions[mint]
        c = self.coins.get(mint)
        if c is None or cost <= 0 or c.virtual_token <= 0:
            return 1.0
        gross = c.virtual_quote * tokens / (c.virtual_token + tokens)
        return gross * 0.9875 / cost  # protocol + creator fees on the way out

    def order(self, side, mint, amount):
        cid = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {
            "side": side,
            "client_id": cid,
            "mint": mint,
            key: str(amount),
            "max_slippage_bps": BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS,
        }

    # -- decisions ---------------------------------------------------------
    def exits(self, orders):
        selling = {o["mint"] for o in self.pending.values() if o["side"] == "sell"}
        for mint in sorted(self.positions):
            if mint in selling or len(orders) >= self.caps["max_orders_per_batch"]:
                continue
            c = self.coins.get(mint)
            if c is not None and c.complete:
                continue  # the harness closes completed curves itself
            ratio = self.value_ratio(mint)
            if ratio > self.peak_value.get(mint, 1.0):
                self.peak_value[mint] = ratio
                self.peak_slot[mint] = self.slot
            held = self.slot - self.entry_slot.get(mint, self.slot)
            peak = self.peak_value.get(mint, 1.0)
            stale = self.slot - self.peak_slot.get(mint, self.slot)
            reason = (
                ratio <= HARD_STOP
                or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_KEEP)
                or (held >= STALE_SLOTS and stale >= STALE_SLOTS and ratio < TRAIL_ARM)
                or held >= MAX_HOLD_SLOTS
            )
            if reason:
                tokens, _ = self.positions[mint]
                orders.append(self.order("sell", mint, tokens))
                self.sold.add(mint)

    def entries(self, changed, orders):
        slots_free = self.caps["max_open_positions"] - len(self.committed())
        # sells decided this batch do not free a slot until they fill
        if slots_free <= 0:
            return
        free = self.free_cash()
        scored = []
        seen = set()
        for mint in changed:
            if mint in seen or mint in self.bought or mint in self.positions:
                continue
            seen.add(mint)
            c = self.coins.get(mint)
            if c is None or c.complete or c.trades < MIN_TRADES:
                continue
            born = c.created_slot if c.created_slot is not None else c.first_slot
            if self.slot - born > MAX_AGE_SLOTS:
                continue
            real_sol = c.real_quote / LAMPORTS
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            launch_price = 30 * LAMPORTS / 1_073_000_000_000_000
            if c.price() < launch_price * MIN_PRICE_MULT:
                continue
            if c.peak_price < launch_price * MIN_PEAK_MULT:
                continue
            if c.price() > c.peak_price * MAX_OF_PEAK:
                continue
            mom = c.momentum(self.slot)
            if mom is None or mom < MIN_MOMENTUM:
                continue
            flow = c.net_flow(self.slot)
            if flow <= 0:
                continue
            if len(c.buyers) < 12:
                continue
            cap = self.max_buy(c)
            amount = min(cap, STAKE_LAMPORTS)
            if amount < MIN_BUY_LAMPORTS:
                continue
            score = mom * min(real_sol, 40.0) + flow / LAMPORTS
            scored.append((-score, mint, amount))
        scored.sort()
        for _, mint, amount in scored:
            if slots_free <= 0 or len(orders) >= self.caps["max_orders_per_batch"]:
                break
            if free < amount + self.tx_fee:
                continue
            orders.append(self.order("buy", mint, amount))
            self.bought.add(mint)
            free -= amount + self.tx_fee
            slots_free -= 1

    def prune(self):
        if self.batches % 2_000 != 0:
            return
        keep = set(self.positions) | self.committed()
        dead = [
            mint for mint, c in self.coins.items()
            if mint not in keep and self.slot - c.last_trade_slot > 20_000
        ]
        for mint in dead:
            del self.coins[mint]

    def on_batch(self, batch):
        changed = self.apply_batch(batch)
        orders = []
        self.exits(orders)
        self.entries(changed, orders)
        for o in orders:
            self.pending[o["client_id"]] = o
        self.prune()
        return orders


def main():
    out = sys.stdout
    bot = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type %r" % (kind,))


if __name__ == "__main__":
    main()
