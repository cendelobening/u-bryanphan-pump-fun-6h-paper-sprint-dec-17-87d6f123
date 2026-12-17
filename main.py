"""Selective momentum bot for the pump.fun 6h paper sprint.

Wire protocol (agent-fun/replay/v2), implemented here from scratch:
the harness sends one JSON line `hello`, then one `batch` per slot
window carrying events/marks/fills/account, and expects exactly one
reply line per batch: {"type":"reply","seq":<seq>,"orders":[...]}.
A buy order carries quote_lamports, a sell carries token_amount; both
carry a unique client_id and max_slippage_bps. A final `done` line
ends the run with no reply.

Strategy in one paragraph: most bonding curves die and round-trip
fees are ~2.5%, so we only buy coins that have already proven
sustained net buy pressure and reserve growth over several hundred
slots, are not yet vertical, and have enough real reserve that the
1%-of-reserve order cap still allows a meaningful ticket. Ticket
size follows conviction tiers, shrinks when account equity draws
down, and stays at 80% of the size cap so a reserve dip during the
2-slot latency does not get the order refused. Exits are a hard
stop, a partial take-profit into strength, a trailing stop once a
winner has run, a momentum-break exit, and a time stop that frees
one of the five position slots for the next candidate. We never
re-buy a mint, which also builds the distinct-coin round trips the
guardrail asks for; if the distinct count falls behind pace, entry
thresholds loosen with small size and dead positions rotate sooner.

Deterministic: no clock, no randomness, every iteration that can
affect orders is explicitly sorted.
"""

import json
import sys

SOL = 1_000_000_000
WINDOW_SLOTS = 54_000          # ~6h at 0.4s/slot
MIN_ROUND_TRIP = 10_000_000    # 0.01 SOL guardrail ticket
TARGET_DISTINCT = 26           # aim past the 20-coin guardrail
FLOW_KEEP_SLOTS = 900
MAX_EXPOSURE = int(2.0 * SOL)  # of 10 SOL paper capital


class Coin:
    __slots__ = (
        "mint", "created", "first_seen", "last_seen", "complete",
        "vq", "vt", "real_q", "peak_real_q", "trades", "flow", "snaps",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = None
        self.first_seen = slot
        self.last_seen = slot
        self.complete = False
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.peak_real_q = 0
        self.trades = 0
        self.flow = []    # (slot, signed_sol_lamports, user) recent trades
        self.snaps = []   # (slot, real_q) reserve snapshots

    def price(self):
        if self.vt <= 0:
            return 0.0
        return self.vq / self.vt


class Bot:
    def __init__(self, hello):
        self.hello = hello
        caps = hello["caps"]
        self.max_positions = int(caps["max_open_positions"])
        self.max_orders = int(caps["max_orders_per_batch"])
        self.order_bps = int(caps["max_order_bps_of_real_reserve"])
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.capital = int(hello["capital"]["lamports"])
        self.cash = self.capital
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.coins = {}
        self.pending = {}         # client_id -> order dict
        self.next_id = 1
        self.first_slot = None
        self.slot = 0
        self.bought = set()       # mints ever bought (filled or pending)
        self.blocked_until = {}   # mint -> slot, after a rejected buy
        self.entry = {}           # mint -> dict(slot, real_q, peak, partial)
        self.buy_slots = []       # slots of recent buy orders (cluster cap)
        self.peak_equity = float(self.capital)
        self.batches = 0

    # ---------- state folding ----------

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply(self, batch):
        self.slot = int(batch["slot"])
        if self.first_slot is None:
            self.first_slot = self.slot
        for f in batch["fills"]:
            order = self.pending.pop(f["client_id"], None)
            if order is not None and f["status"] != "filled" and order["side"] == "buy":
                # A refused buy may be retried later, but not immediately,
                # and it must not count toward distinct round trips yet.
                self.bought.discard(order["mint"])
                self.entry.pop(order["mint"], None)
                self.blocked_until[order["mint"]] = self.slot + 400
        acct = batch["account"]
        self.cash = int(acct["cash_lamports"])
        self.positions = {}
        for p in acct["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for m in batch["marks"]:
            c = self.coin(m["mint"], int(m["slot"]))
            if int(m["slot"]) >= c.last_seen:
                c.vq = int(m["virtual_quote_reserves"])
                c.vt = int(m["virtual_token_reserves"])
                c.real_q = int(m["real_quote_reserves"])
                c.peak_real_q = max(c.peak_real_q, c.real_q)
                c.last_seen = int(m["slot"])
        touched = set()
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            eslot = int(e["slot"])
            c = self.coin(mint, eslot)
            if eslot > c.last_seen:
                c.last_seen = eslot
            touched.add(mint)
            if kind == "CreateEvent":
                c.created = eslot
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real_q = 0
            elif kind == "TradeEvent":
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real_q = int(e["real_quote_reserves"])
                c.peak_real_q = max(c.peak_real_q, c.real_q)
                c.trades += 1
                amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                signed = amount if e.get("is_buy") else -amount
                c.flow.append((eslot, signed, e.get("user", "")))
                if len(c.flow) > 4000:
                    c.flow = c.flow[-2000:]
                if not c.snaps or c.snaps[-1][0] < eslot:
                    c.snaps.append((eslot, c.real_q))
                    if len(c.snaps) > 800:
                        c.snaps = c.snaps[-400:]
                else:
                    c.snaps[-1] = (eslot, c.real_q)
            elif kind == "CompleteEvent":
                c.complete = True
        return touched

    # ---------- helpers ----------

    def elapsed(self):
        if self.first_slot is None:
            return 0
        return max(0, self.slot - self.first_slot)

    def cycle_elapsed(self):
        # If the replay runs past one window, treat it as a fresh cycle
        # rather than sitting in cash forever.
        return self.elapsed() % WINDOW_SLOTS

    def pace_pressure(self):
        """0 = comfortably on pace for distinct coins, 1 = badly behind."""
        frac = self.cycle_elapsed() / WINDOW_SLOTS
        want = TARGET_DISTINCT * min(1.0, frac / 0.60)
        have = len(self.bought)
        if want <= have:
            return 0.0
        return min(1.0, (want - have) / 7.0)

    def equity(self):
        total = float(self.cash)
        for mint in sorted(self.positions):
            tokens, _cost = self.positions[mint]
            c = self.coins.get(mint)
            if c is not None:
                total += tokens * c.price()
        for o in self.pending.values():
            total -= self.tx_fee
            if o["side"] == "buy":
                total -= int(o["quote_lamports"])
        return total

    def risk_scale(self):
        """Shrink tickets as equity draws down; never grow past 1."""
        eq = self.equity()
        self.peak_equity = max(self.peak_equity, eq)
        if self.peak_equity <= 0:
            return 0.4
        dd = 1.0 - eq / self.peak_equity
        if dd <= 0.03:
            return 1.0
        if dd >= 0.15:
            return 0.4
        return 1.0 - (dd - 0.03) * 5.0

    def free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self.tx_fee
            if o["side"] == "buy":
                free -= int(o["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                mints.add(o["mint"])
        return mints

    def max_buy(self, c):
        if c.complete:
            return 0
        return c.real_q * self.order_bps // 10_000

    def flow_stats(self, c, span):
        cutoff = self.slot - span
        buy = sell = n = 0
        buyers = set()
        for slot, signed, user in reversed(c.flow):
            if slot < cutoff:
                break
            n += 1
            if signed >= 0:
                buy += signed
                buyers.add(user)
            else:
                sell -= signed
        return buy, sell, n, len(buyers)

    def reserve_growth(self, c, span):
        """Fractional real-reserve growth over roughly the last `span` slots."""
        if not c.snaps:
            return 0.0
        cutoff = self.slot - span
        base = c.snaps[0][1]
        for slot, rq in reversed(c.snaps):
            if slot <= cutoff:
                base = rq
                break
        if base <= 0:
            return 1.0 if c.real_q > 0 else 0.0
        return c.real_q / base - 1.0

    def prune(self):
        if self.batches % 500 != 0:
            return
        keep = set(self.positions) | self.committed()
        stale = [m for m, c in self.coins.items()
                 if m not in keep and self.slot - c.last_seen > 20_000]
        for m in stale:
            del self.coins[m]
        cutoff = self.slot - FLOW_KEEP_SLOTS
        for c in self.coins.values():
            if c.flow and c.flow[0][0] < cutoff:
                c.flow = [f for f in c.flow if f[0] >= cutoff]
        self.buy_slots = [s for s in self.buy_slots if s >= self.slot - 1_500]

    # ---------- exits ----------

    def exit_orders(self, budget, pressure):
        orders = []
        pending_sells = {o["mint"] for o in self.pending.values() if o["side"] == "sell"}
        flatten = self.cycle_elapsed() > WINDOW_SLOTS - 1_500
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in pending_sells:
                continue
            tokens, cost = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.complete or cost <= 0:
                continue
            meta = self.entry.setdefault(
                mint, {"slot": self.slot, "real_q": c.real_q, "peak": 0.0, "partial": False})
            value = tokens * c.price()
            ratio = value / cost
            meta["peak"] = max(meta["peak"], value)
            peak_ratio = meta["peak"] / cost
            held = self.slot - meta["slot"]
            # Partial take-profit into strength: bank half, let the rest run
            # under a tighter trail. One extra tx fee is ~0.0001 SOL.
            if not meta["partial"] and ratio >= 2.0 and held >= 20:
                meta["partial"] = True
                orders.append(self.make_order("sell", mint, tokens // 2, 2_000))
                continue
            buy, sell, _n, _b = self.flow_stats(c, 150)
            trail = 0.86 if meta["partial"] else 0.80
            time_limit = int(1_200 - 600 * pressure)
            reason = None
            if flatten:
                reason = "flatten"
            elif ratio <= 0.80 and held >= 15:
                reason = "stop"
            elif meta["real_q"] > 0 and c.real_q < 0.60 * meta["real_q"] and held >= 15:
                reason = "reserve-collapse"
            elif peak_ratio >= 1.35 and value <= trail * meta["peak"]:
                reason = "trail"
            elif sell > 2 * buy + SOL // 2 and ratio < 0.92 * peak_ratio and held >= 30:
                reason = "momentum-break"
            elif held > time_limit and ratio < 1.25:
                reason = "time"
            elif held > 3_000 and ratio < 1.60:
                reason = "max-hold"
            elif pressure > 0.5 and held > 600 and ratio < 1.05:
                reason = "rotate-dead"
            if reason is None:
                continue
            orders.append(self.make_order("sell", mint, tokens, 2_500))
            self.entry.pop(mint, None)
        return orders

    # ---------- entries ----------

    def score(self, c, pressure, scale):
        """Return (score, size_lamports) or None if the coin is not buyable now."""
        if c.complete or c.mint in self.bought:
            return None
        if self.blocked_until.get(c.mint, 0) > self.slot:
            return None
        age = self.slot - (c.created if c.created is not None else c.first_seen)
        if age < 25:
            return None  # skip the first chaotic moments
        real_sol = c.real_q / SOL
        cap = self.max_buy(c)
        min_cap = int((0.030 - 0.018 * pressure) * SOL)
        if cap < max(MIN_ROUND_TRIP + SOL // 500, min_cap):
            return None
        if real_sol > 45 + 20 * pressure:
            return None  # already vertical / near completion
        if c.peak_real_q > 0 and c.real_q < (0.78 - 0.10 * pressure) * c.peak_real_q:
            return None  # dumping from its peak
        buy, sell, n, buyers = self.flow_stats(c, 300)
        if n < 8 - int(4 * pressure) or buyers < 4 - int(2 * pressure):
            return None
        if buy < (1.5 - 0.5 * pressure) * sell + (SOL // 2):
            return None
        growth = self.reserve_growth(c, 180)
        if growth < 0.08 - 0.06 * pressure:
            return None
        if growth > 1.6:
            return None  # vertical move; buying the top
        if self.reserve_growth(c, 60) > 0.9:
            return None  # parabolic in the last minute; let it cool
        score = growth * 2.0 + min(2.0, buy / (sell + SOL // 4)) + min(1.0, real_sol / 30.0)
        if score > 3.4:
            tier = 0.35
        elif score > 2.4:
            tier = 0.22
        else:
            tier = 0.13
        if pressure > 0.6:
            tier = min(tier, 0.10)  # late loosening stays small
        # 80% of the cap: reserve can dip during the 2-slot latency and
        # the harness would refuse an order sized to the old cap.
        size = min(int(tier * scale * SOL), int(cap * 0.80))
        if size < MIN_ROUND_TRIP + SOL // 500:
            return None
        return score, size

    def entry_orders(self, touched, budget, free, pressure):
        if budget <= 0:
            return [], free
        if self.cycle_elapsed() > WINDOW_SLOTS - 2_500:
            return [], free  # too late to open a fresh round trip
        committed = self.committed()
        slots_open = self.max_positions - len(committed)
        if slots_open <= 0:
            return [], free
        # Cluster cap: one market-wide pump wave should not fill every
        # slot in the same minute with correlated coins.
        recent_buys = sum(1 for s in self.buy_slots if s >= self.slot - 1_500)
        cluster_room = (10 if pressure > 0.6 else 6) - recent_buys
        if cluster_room <= 0:
            return [], free
        scale = self.risk_scale()
        exposure = sum(cost for _, cost in self.positions.values())
        exposure += sum(int(o["quote_lamports"]) for o in self.pending.values()
                        if o["side"] == "buy")
        candidates = []
        for mint in touched:
            if mint in committed:
                continue
            c = self.coins.get(mint)
            if c is None:
                continue
            got = self.score(c, pressure, scale)
            if got is not None:
                candidates.append((-got[0], mint, got[1]))
        candidates.sort()
        orders = []
        for _neg, mint, size in candidates:
            if len(orders) >= budget or slots_open <= 0 or cluster_room <= 0:
                break
            if exposure + size > MAX_EXPOSURE:
                continue
            if free < size + self.tx_fee:
                continue
            orders.append(self.make_order("buy", mint, size, 1_200))
            self.bought.add(mint)
            self.buy_slots.append(self.slot)
            c = self.coins[mint]
            self.entry[mint] = {"slot": self.slot, "real_q": c.real_q,
                                "peak": 0.0, "partial": False}
            free -= size + self.tx_fee
            exposure += size
            slots_open -= 1
            cluster_room -= 1
        return orders, free

    def make_order(self, side, mint, amount, slippage_bps):
        cid = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        order = {"side": side, "client_id": cid, "mint": mint,
                 key: str(int(amount)), "max_slippage_bps": int(slippage_bps)}
        self.pending[cid] = order
        return order

    def decide(self, batch):
        self.batches += 1
        touched = self.apply(batch)
        self.prune()
        pressure = self.pace_pressure()
        orders = self.exit_orders(self.max_orders, pressure)
        entries, _free = self.entry_orders(
            touched, self.max_orders - len(orders), self.free_cash(), pressure)
        orders.extend(entries)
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
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
