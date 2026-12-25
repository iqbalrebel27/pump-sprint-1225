#!/usr/bin/env python3
"""Crowd-Gated Dip Absorption + Hammer Adds — pumpfun-replay/v2 paper bot.

NDJSON over stdin/stdout. Deterministic: no random, no clock, no network.
Sorted iteration everywhere; client_id is a plain counter.

Strategy (original parameters):
  * Crowd/flow gate: unique buyers, buy count, short-window net flow,
    top-holder concentration, creator share, recycled-mint flag.
  * Entry only via (a) dip absorption — price well off its peak while
    fresh flow turns positive and price lifts off the recent low — or
    (b) two-wave confirmed momentum — price up over the window with
    positive flow in both halves.
  * Small probe, then hammer adds spaced in slots, size rising with
    realised profit; per-mint and total exposure caps.
  * Staged bank grid, graduation-door bank, full exit above it;
    stop / trailing / flow-flip / stale cuts; tiered drawdown brake.
  * Urgency mode in the second half to satisfy the >=20-mint
    round-trip guardrail; flatten near the end; no new probes in tail.
All batch fields are read defensively (.get with defaults, alias names)
so missing/renamed fields degrade gracefully instead of crashing.
"""
import sys
import json
from collections import deque

LAMPORTS = 1_000_000_000
CAPITAL_SOL = 10.0
MAX_OPEN = 5
MAX_ORDERS = 16
FEE_HAIRCUT = 0.0125          # ~95+30 bps + base/priority, shadow accounting
PROBE_SOL = 0.045
ADD_LADDER = (0.060, 0.090, 0.130, 0.180, 0.180, 0.180)
MAX_MINT_COST = 0.60          # SOL of cost per mint
MAX_TOTAL_COST = 3.60         # SOL of open cost overall
MIN_TICKET = 0.012            # above the 0.01 round-trip guardrail floor
WINDOW_SLOTS = 900            # flow window (~6 min at 400ms slots)
ADD_SPACING_SLOTS = 40
STALE_SLOTS = 4500
BANK_GRID = ((0.35, 2500), (0.80, 2500), (1.60, 2500), (3.20, 5000))
GRAD_DOOR_RESERVE = 68.0      # real SOL reserve near graduation
GRAD_EXIT_RESERVE = 82.0


def num(v, default=0.0):
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def pick(d, *names, default=None):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return default


def sol_of(d, *names):
    """Read a SOL amount that may be lamports (int/str) or SOL (float)."""
    for n in names:
        v = d.get(n) if isinstance(d, dict) else None
        if v is None:
            continue
        x = num(v)
        if "lamport" in n or x > 10000:      # lamports -> SOL
            return x / LAMPORTS
        return x
    return 0.0


class Mint:
    __slots__ = ("mint", "first_slot", "last_slot", "price", "peak",
                 "recent_low", "trades", "buyers", "real_reserve",
                 "top_holder", "creator_share", "recycled", "snaps", "_cum")

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.peak = 0.0
        self.recent_low = 0.0
        self.trades = deque()       # (slot, signed_sol, wallet, is_buy)
        self.buyers = set()
        self.real_reserve = 0.0
        self.top_holder = None
        self.creator_share = None
        self.recycled = False
        self.snaps = deque()        # (slot, price, cum_net_flow)
        self._cum = 0.0


class Pos:
    __slots__ = ("mint", "cost", "tokens", "avg_price", "peak_price",
                 "adds", "last_buy_slot", "opened_slot", "banked",
                 "bought_sol", "door_banked")

    def __init__(self, mint, slot):
        self.mint = mint
        self.cost = 0.0
        self.tokens = 0.0
        self.avg_price = 0.0
        self.peak_price = 0.0
        self.adds = 0
        self.last_buy_slot = slot
        self.opened_slot = slot
        self.banked = set()
        self.bought_sol = 0.0
        self.door_banked = False


class Bot:
    def __init__(self):
        self.seq_counter = 0
        self.client_counter = 0
        self.start_slot = None
        self.end_slot = None
        self.capital = CAPITAL_SOL
        self.cash = CAPITAL_SOL
        self.cash_known = False
        self.realised = 0.0
        self.peak_equity = CAPITAL_SOL
        self.mints = {}
        self.positions = {}
        self.roundtripped = set()
        self.ever_bought = set()
        self.halted = False
        self.cur_slot = 0

    # ---------- helpers ----------
    def next_client_id(self):
        self.client_counter += 1
        return "c%d" % self.client_counter

    def progress(self):
        if self.start_slot is not None and self.end_slot and self.end_slot > self.start_slot:
            p = (self.cur_slot - self.start_slot) / float(self.end_slot - self.start_slot)
        elif self.start_slot is not None:
            p = (self.cur_slot - self.start_slot) / 216000.0   # 24h of slots
        else:
            p = self.cur_slot / 216000.0
        return max(0.0, min(1.0, p))

    def equity(self):
        # cash (when reported) already excludes open cost; shadow cash
        # is capital + realised - open cost. Either way add position value.
        if self.cash_known:
            eq = self.cash
        else:
            eq = self.capital + self.realised - \
                sum(p.cost for p in self.positions.values())
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            m = self.mints.get(mint)
            if m and m.price > 0 and pos.tokens > 0:
                eq += pos.tokens * m.price * (1.0 - FEE_HAIRCUT)
            else:
                eq += pos.cost
        return eq

    def drawdown(self):
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity <= 0:
            return 0.0
        return max(0.0, 1.0 - eq / self.peak_equity)

    def size_factor(self):
        dd = self.drawdown()
        if dd > 0.35:
            return 0.0
        if dd > 0.22:
            return 0.35
        if dd > 0.12:
            return 0.6
        return 1.0

    # ---------- ingestion ----------
    def on_hello(self, msg):
        self.start_slot = pick(msg, "start_slot", "startSlot", "slot_start")
        self.end_slot = pick(msg, "end_slot", "endSlot", "slot_end")
        cap = sol_of(msg, "capital_lamports", "starting_lamports",
                     "balance_lamports", "capital_sol", "capital")
        if cap > 0:
            self.capital = cap
            self.cash = cap
            self.peak_equity = cap
        slot = pick(msg, "slot", "current_slot")
        if slot is not None:
            self.cur_slot = int(num(slot))
            if self.start_slot is None:
                self.start_slot = self.cur_slot

    def ingest_event(self, ev):
        if not isinstance(ev, dict):
            return
        mint = pick(ev, "mint", "mint_address", "token", "address")
        if not mint:
            return
        mint = str(mint)
        slot = int(num(pick(ev, "slot", "block_slot", default=self.cur_slot)))
        if slot > self.cur_slot:
            self.cur_slot = slot
        m = self.mints.get(mint)
        if m is None:
            m = Mint(mint, slot)
            self.mints[mint] = m
        m.last_slot = max(m.last_slot, slot)

        # reserves / price
        vsol = sol_of(ev, "virtual_sol_reserves_lamports",
                      "virtual_sol_reserves", "v_sol_reserves")
        vtok = num(pick(ev, "virtual_token_reserves", "v_token_reserves",
                        default=0))
        rsol = sol_of(ev, "real_sol_reserves_lamports", "real_sol_reserves",
                      "real_sol_reserve")
        if rsol > 0:
            m.real_reserve = rsol
        price = num(pick(ev, "price_sol", "price", default=0))
        if price <= 0 and vsol > 0 and vtok > 0:
            price = vsol / vtok
        if price > 0:
            m.price = price
            m.peak = max(m.peak, price)
            if m.recent_low <= 0 or price < m.recent_low:
                m.recent_low = price

        # crowd metadata when present
        th = pick(ev, "top_holder_share", "top_holder_pct", "holder_concentration")
        if th is not None:
            m.top_holder = num(th)
        cs = pick(ev, "creator_share", "creator_pct", "dev_share")
        if cs is not None:
            m.creator_share = num(cs)
        if pick(ev, "recycled", "is_recycled", "recycled_mint"):
            m.recycled = True

        # trade flow
        side = str(pick(ev, "side", "kind", "type", default="")).lower()
        is_buy = None
        if side in ("buy", "b"):
            is_buy = True
        elif side in ("sell", "s"):
            is_buy = False
        elif ev.get("is_buy") is not None:
            is_buy = bool(ev.get("is_buy"))
        amt = sol_of(ev, "sol_lamports", "sol_amount_lamports", "amount_lamports",
                     "sol_amount", "sol", "amount_sol")
        if is_buy is not None and amt > 0:
            wallet = str(pick(ev, "wallet", "trader", "user", "signer",
                              default=""))
            signed = amt if is_buy else -amt
            m.trades.append((slot, signed, wallet, is_buy))
            m._cum += signed
            if is_buy and wallet:
                m.buyers.add(wallet)
            if price > 0:
                m.snaps.append((slot, price, m._cum))
        # prune windows
        cutoff = self.cur_slot - WINDOW_SLOTS * 2
        while m.trades and m.trades[0][0] < cutoff:
            m.trades.popleft()
        while m.snaps and m.snaps[0][0] < cutoff:
            m.snaps.popleft()
        if len(m.buyers) > 4000:
            m.buyers = set(sorted(m.buyers)[-2000:])

    def ingest_portfolio(self, msg):
        pf = pick(msg, "portfolio", "account", "state")
        if isinstance(pf, dict):
            cash = sol_of(pf, "cash_lamports", "sol_lamports", "balance_lamports",
                          "cash_sol", "cash", "balance")
            if cash > 0 or pf.get("cash_lamports") is not None:
                self.cash = cash
                self.cash_known = True
            plist = pick(pf, "positions", "holdings", default=[])
            if isinstance(plist, list):
                for p in plist:
                    if not isinstance(p, dict):
                        continue
                    mint = str(pick(p, "mint", "token", default=""))
                    if not mint:
                        continue
                    toks = num(pick(p, "tokens", "token_amount", "amount",
                                    default=0))
                    if toks > 0 and mint in self.positions:
                        self.positions[mint].tokens = toks
        fills = pick(msg, "fills", "executions", default=[])
        if isinstance(fills, list):
            for f in fills:
                if not isinstance(f, dict):
                    continue
                mint = str(pick(f, "mint", "token", default=""))
                side = str(pick(f, "side", default="")).lower()
                if side == "sell" and mint in self.positions:
                    frac = num(pick(f, "fraction_bps", default=0)) / 10000.0
                    if frac >= 0.99:
                        self.close_position(mint)

    def close_position(self, mint):
        pos = self.positions.pop(mint, None)
        if pos and pos.bought_sol >= 0.01:
            self.roundtripped.add(mint)

    # ---------- flow stats ----------
    def flow_stats(self, m):
        cutoff = self.cur_slot - WINDOW_SLOTS
        net = 0.0
        buys = 0
        sells = 0
        buyers = set()
        half = self.cur_slot - WINDOW_SLOTS // 2
        net_first = 0.0
        net_second = 0.0
        for slot, signed, wallet, is_buy in m.trades:
            if slot < cutoff:
                continue
            net += signed
            if slot < half:
                net_first += signed
            else:
                net_second += signed
            if is_buy:
                buys += 1
                if wallet:
                    buyers.add(wallet)
            else:
                sells += 1
        return net, buys, sells, len(buyers), net_first, net_second

    def price_change_window(self, m):
        cutoff = self.cur_slot - WINDOW_SLOTS
        first = None
        for slot, price, _cum in m.snaps:
            if slot >= cutoff:
                first = price
                break
        if first and m.price > 0:
            return m.price / first - 1.0
        return 0.0

    # ---------- order construction ----------
    def buy_order(self, mint, sol):
        # agent-fun/replay/v2 order schema: quote_lamports + slippage cap
        return {"client_id": self.next_client_id(), "mint": mint,
                "side": "buy",
                "quote_lamports": str(int(round(sol * LAMPORTS))),
                "max_slippage_bps": 1500}

    def sell_order(self, mint, frac_bps):
        pos = self.positions.get(mint)
        toks = 0
        if pos and pos.tokens > 0:
            toks = int(pos.tokens * frac_bps / 10000.0)
        return {"client_id": self.next_client_id(), "mint": mint,
                "side": "sell",
                "token_amount": str(max(1, toks)),
                "max_slippage_bps": 2000}

    def apply_buy_shadow(self, mint, sol):
        m = self.mints[mint]
        pos = self.positions.get(mint)
        if pos is None:
            pos = Pos(mint, self.cur_slot)
            self.positions[mint] = pos
        price = m.price if m.price > 0 else 1.0
        toks = sol * (1.0 - FEE_HAIRCUT) / price
        total_cost = pos.cost + sol
        total_toks = pos.tokens + toks
        pos.avg_price = total_cost / total_toks if total_toks > 0 else price
        pos.cost = total_cost
        pos.tokens = total_toks
        pos.bought_sol += sol
        pos.last_buy_slot = self.cur_slot
        pos.peak_price = max(pos.peak_price, price)
        self.ever_bought.add(mint)

    def apply_sell_shadow(self, mint, frac_bps):
        pos = self.positions.get(mint)
        if not pos:
            return
        frac = frac_bps / 10000.0
        m = self.mints.get(mint)
        price = m.price if m and m.price > 0 else pos.avg_price
        proceeds = pos.tokens * frac * price * (1.0 - FEE_HAIRCUT)
        cost_out = pos.cost * frac
        self.realised += proceeds - cost_out
        pos.tokens *= (1.0 - frac)
        pos.cost *= (1.0 - frac)
        if frac_bps >= 9900 or pos.tokens <= 0:
            self.close_position(mint)

    def order_cap(self, m):
        """<=1% of real reserve when known; generous cap otherwise."""
        if m.real_reserve > 0:
            return 0.009 * m.real_reserve
        return 0.20

    # ---------- decision ----------
    def decide(self):
        orders = []
        prog = self.progress()
        dd = self.drawdown()
        if dd > 0.35:
            self.halted = True
        flatten = prog >= 0.97 or self.halted

        # --- exits first ---
        for mint in sorted(list(self.positions.keys())):
            if len(orders) >= MAX_ORDERS:
                break
            pos = self.positions[mint]
            m = self.mints.get(mint)
            if m is None or m.price <= 0 or pos.avg_price <= 0:
                if flatten:
                    orders.append(self.sell_order(mint, 10000))
                    self.apply_sell_shadow(mint, 10000)
                continue
            pos.peak_price = max(pos.peak_price, m.price)
            pnl = m.price / pos.avg_price - 1.0
            net, buys, sells, _ub, _nf, ns = self.flow_stats(m)
            age = self.cur_slot - pos.opened_slot
            sell_bps = 0
            if flatten:
                sell_bps = 10000
            elif m.real_reserve >= GRAD_EXIT_RESERVE:
                sell_bps = 10000
            elif m.real_reserve >= GRAD_DOOR_RESERVE and not pos.door_banked:
                sell_bps = 5000
                pos.door_banked = True
            elif pnl <= -0.18:
                sell_bps = 10000                      # hard stop
            elif pos.peak_price >= pos.avg_price * 1.60 and \
                    m.price <= pos.peak_price * 0.75:
                sell_bps = 10000                      # trailing cut
            elif ns < -0.60 and pnl < 0.05 and sells > buys:
                sell_bps = 10000                      # flow flip
            elif age > STALE_SLOTS and -0.05 < pnl < 0.10:
                sell_bps = 10000                      # stale, free the slot
            else:
                for level, bps in BANK_GRID:
                    if pnl >= level and level not in pos.banked:
                        pos.banked.add(level)
                        sell_bps = bps
                        break
            if sell_bps:
                orders.append(self.sell_order(mint, sell_bps))
                self.apply_sell_shadow(mint, sell_bps)

        if flatten or len(orders) >= MAX_ORDERS:
            return orders[:MAX_ORDERS]

        factor = self.size_factor()
        if factor <= 0:
            return orders[:MAX_ORDERS]
        profit_boost = 1.0 + max(0.0, min(1.0, self.realised / 1.5)) * 0.6
        total_cost = sum(p.cost for p in self.positions.values())
        urgency = 0
        distinct = len(self.roundtripped | set(self.positions.keys()))
        if prog >= 0.50 and distinct < 20:
            urgency = 1
        if prog >= 0.80 and distinct < 20:
            urgency = 2

        # --- hammer adds on winners ---
        for mint in sorted(list(self.positions.keys())):
            if len(orders) >= MAX_ORDERS:
                break
            pos = self.positions[mint]
            m = self.mints.get(mint)
            if m is None or m.price <= 0 or pos.avg_price <= 0:
                continue
            if self.cur_slot - pos.last_buy_slot < ADD_SPACING_SLOTS:
                continue
            if pos.adds >= len(ADD_LADDER) or pos.cost >= MAX_MINT_COST:
                continue
            pnl = m.price / pos.avg_price - 1.0
            net, buys, sells, ub, _nf, ns = self.flow_stats(m)
            if pnl < 0.06 or ns <= 0 or ub < 4:
                continue
            if m.recycled:
                continue
            size = ADD_LADDER[pos.adds] * factor * profit_boost
            size = min(size, self.order_cap(m), MAX_MINT_COST - pos.cost,
                       MAX_TOTAL_COST - total_cost)
            if size < MIN_TICKET:
                continue
            orders.append(self.buy_order(mint, size))
            self.apply_buy_shadow(mint, size)
            pos.adds += 1
            total_cost += size

        # --- new probes ---
        if prog >= 0.92 or dd > 0.22:
            return orders[:MAX_ORDERS]
        if len(self.positions) >= MAX_OPEN:
            return orders[:MAX_ORDERS]

        candidates = []
        for mint in sorted(self.mints.keys()):
            if mint in self.positions:
                continue
            m = self.mints[mint]
            if m.price <= 0 or m.recycled:
                continue
            if self.cur_slot - m.last_slot > WINDOW_SLOTS:
                continue
            if m.top_holder is not None and m.top_holder > 0.35:
                continue
            if m.creator_share is not None and m.creator_share > 0.10:
                continue
            net, buys, sells, ub, nf, ns = self.flow_stats(m)
            min_ub = 8 if urgency == 0 else (5 if urgency == 1 else 3)
            min_buys = 12 if urgency == 0 else (8 if urgency == 1 else 5)
            min_net = 0.80 if urgency == 0 else (0.35 if urgency == 1 else 0.12)
            if ub < min_ub or buys < min_buys or net < min_net or ns <= 0:
                continue
            dip = m.peak > 0 and m.price <= 0.82 * m.peak and \
                m.recent_low > 0 and m.price >= 1.03 * m.recent_low
            chg = self.price_change_window(m)
            two_wave = chg >= 0.12 and nf > 0 and ns > 0
            if not (dip or two_wave or urgency == 2):
                continue
            score = net + 0.05 * ub + (0.5 if dip else 0.0) + max(0.0, chg)
            candidates.append((-score, mint))
        candidates.sort()
        for _neg, mint in candidates:
            if len(orders) >= MAX_ORDERS or len(self.positions) >= MAX_OPEN:
                break
            if total_cost >= MAX_TOTAL_COST:
                break
            m = self.mints[mint]
            base = PROBE_SOL if urgency == 0 else 0.028
            size = min(base * factor * profit_boost, self.order_cap(m),
                       MAX_TOTAL_COST - total_cost)
            if size < MIN_TICKET:
                continue
            orders.append(self.buy_order(mint, size))
            self.apply_buy_shadow(mint, size)
            total_cost += size
        return orders[:MAX_ORDERS]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue                      # malformed line: skip, never crash
        if not isinstance(msg, dict):
            continue
        mtype = str(pick(msg, "type", "kind", default="")).lower()
        seq = pick(msg, "seq", "sequence", "id", default=0)
        # agent-fun/replay/v2: exactly one reply per batch, echoing seq;
        # hello/done/unknown lines get NO reply (extra lines break the
        # harness line protocol).
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
            continue
        if mtype not in ("batch", "tick", "events", ""):
            continue
        try:
            if True:
                slot = pick(msg, "slot", "current_slot", "end_slot")
                if slot is not None:
                    bot.cur_slot = max(bot.cur_slot, int(num(slot)))
                    if bot.start_slot is None:
                        bot.start_slot = bot.cur_slot
                events = pick(msg, "events", "trades", "txs", default=[])
                if isinstance(events, list):
                    for ev in events:
                        bot.ingest_event(ev)
                marks = pick(msg, "marks", default=[])
                if isinstance(marks, list):
                    for mk in marks:
                        if not isinstance(mk, dict):
                            continue
                        # marks carry quote/token reserves, no trade flow
                        bot.ingest_event({
                            "mint": mk.get("mint"),
                            "slot": mk.get("slot", bot.cur_slot),
                            "virtual_sol_reserves":
                                mk.get("virtual_quote_reserves"),
                            "virtual_token_reserves":
                                mk.get("virtual_token_reserves"),
                            "real_sol_reserves":
                                mk.get("real_quote_reserves"),
                        })
                bot.ingest_portfolio(msg)
                reply = {"type": "reply", "seq": seq, "orders": bot.decide()}
            elif mtype == "done":
                reply = {"type": "reply", "seq": seq, "orders": []}
            else:
                reply = {"type": "reply", "seq": seq, "orders": []}
        except Exception:
            reply = {"type": "reply", "seq": seq, "orders": []}
        out.write(json.dumps(reply, separators=(",", ":"), sort_keys=True) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
