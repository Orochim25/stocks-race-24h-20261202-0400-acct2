"""main.py — stocks-race-24h-20261202-0400, account 2.

Hybrid, slow-trend strategy: rotate into the top-2 assets by 240-bar log
return (ret240 >= +30 bps), scale in over 4 tranches (50/20/15/15 of a 40%
of-equity core), exit a rotation-out in two halves (50% now, 50% after 5
bars), per-lot stop-loss (-0.9%) and time exit (600 bars), re-entry cooldown
(60 bars), drawdown guard (no new entries above 4%, flatten above 8%).

Python 3.13 standard library only. Strictly deterministic: no network, no
wall clock, no file I/O, no unseeded randomness. Speaks
agent-fun/bars-replay/v1 through the vendored shim (vendor/makefun_bars.py,
a byte-identical copy of the kit SDK). All money is integer quote units
(1 USDC = 1,000,000); all quantities are integer raw token units.

Lot ledger is exact from fills only: a lot is created from a buy fill's qty
and price, and removed only when its sell fill lands. A sell of a specific
lot removes THAT lot (never FIFO-consumes an older lot first). Orders are
never assumed filled until the fill arrives.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---- Strategy parameters (validated split-half; do not retune without re-validation) ----
REB = 60                    # rebalance every 60 bars, from bar 240
R240_MIN_BPS = 30           # ret240 threshold to hold (bps)
CORE_SIZE = 0.40            # core position size, fraction of equity
SPLITS = (0.50, 0.20, 0.15, 0.15)   # tranche fractions of core
DELAYS = (20, 30, 40)       # tranche B/C/D delays (bars after rotation)
SL = 0.009                  # per-lot stop-loss
TMAX = 600                  # per-lot time exit (bars held)
DD_NEW = 0.04               # drawdown above this: no new entries
DD_FLAT = 0.08              # drawdown above this: flatten everything
COOLDOWN = 60               # re-entry cooldown after a rotation-out (bars)
EXIT_SPLIT = 0.5            # rotation-out: sell this fraction now
EXIT_DELAY = 5              # rotation-out: sell the rest this many bars later
MAX_SLIP_BPS = 10000        # max slippage, wide open (like the house momentum bot)
MIN_NOTIONAL = 1000000      # $1 in quote units


class Strategy:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.capital = int(hello["capital"]["quote_units"])
        self.peak = self.capital
        # Per-symbol close history (int price-scale units), one entry per batch
        # seen (warm-up bars included, so indicators can use them).
        self.closes = {s: [] for s in self.symbols}
        self.e8 = {s: None for s in self.symbols}
        self.e21 = {s: None for s in self.symbols}
        # Lot ledger: symbol -> list of lots {id, qty, px, k, kind}.
        self.lots = {s: [] for s in self.symbols}
        self._lot_id = 0
        # Pending fills, keyed by the client_id we assigned.
        self.pending_buy = {}   # cid -> (symbol, kind)
        self.pending_sell = {}  # cid -> [(lot_id, qty), ...] in consumption order
        self.tranches = {}      # symbol -> [{k, size, delay, kind}]
        self.exit_t = {}        # symbol -> scored bar when the remainder sells
        self.cooldown = {}      # symbol -> scored bar of last rotation-out
        self._cid = 0

    # -- indicators ---------------------------------------------------------
    def _ret240(self, s, n):
        c = self.closes[s]
        if n < 240:
            return 0.0
        return math.log(c[n] / c[n - 240]) * 10000.0

    # -- order helpers ------------------------------------------------------
    def _next_cid(self):
        self._cid += 1
        return "o%d" % self._cid

    def _lot_qty(self, s):
        return sum(l["qty"] for l in self.lots[s])

    def _apply_sell_fill(self, plan, filled_qty):
        """Remove `filled_qty` raw units from the ledger, in plan order."""
        rem = filled_qty
        by_id = {}
        for s in self.symbols:
            for lot in self.lots[s]:
                by_id[lot["id"]] = lot
        for lot_id, qty in plan:
            if rem <= 0:
                break
            lot = by_id.get(lot_id)
            if lot is None:
                continue
            take = qty if qty < rem else rem
            lot["qty"] -= take
            rem -= take
        for s in self.symbols:
            self.lots[s] = [l for l in self.lots[s] if l["qty"] > 0]

    # -- fills --------------------------------------------------------------
    def _apply_fills(self, state, batch, k):
        """Fold this batch's fills into the lot ledger. `k` is the scored-bar
        index of the batch carrying the fills (the fill bar itself)."""
        for f in batch.get("fills", []):
            cid = f.get("client_id")
            if f.get("status") != "filled":
                self.pending_buy.pop(cid, None)
                self.pending_sell.pop(cid, None)
                continue
            sym = f["symbol"]
            if f["side"] == "buy":
                _, kind = self.pending_buy.pop(cid, ("", "core"))
                if int(f["qty"]) <= 0:
                    # A zero-quantity fill carries no position; never let a
                    # phantom lot mark the symbol as held.
                    continue
                self._lot_id += 1
                self.lots[sym].append({
                    "id": self._lot_id,
                    "qty": int(f["qty"]),
                    "px": int(f["price"]),
                    "k": k,
                    "kind": kind,
                })
            else:
                plan = self.pending_sell.pop(cid, None) or []
                self._apply_sell_fill(plan, int(f["qty"]))

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        k = state.seq - self.warmup  # scored-bar index
        self._apply_fills(state, batch, k)

        # Fold this batch's bars into history (repeat the last close if a
        # symbol has no bar this minute, so closes[s][n] stays aligned).
        bars = {b["symbol"]: b for b in batch.get("bars", [])}
        for s in self.symbols:
            bar = bars.get(s)
            if bar is not None:
                px = int(bar["c"])
            elif self.closes[s]:
                px = self.closes[s][-1]
            else:
                continue
            self.closes[s].append(px)
            if self.e8[s] is None:
                self.e8[s] = float(px)
                self.e21[s] = float(px)
            else:
                a8 = 2.0 / 9.0
                a21 = 2.0 / 22.0
                self.e8[s] = a8 * px + (1.0 - a8) * self.e8[s]
                self.e21[s] = a21 * px + (1.0 - a21) * self.e21[s]

        # Peak equity / drawdown from the harness account (post-fill).
        if state.equity > self.peak:
            self.peak = state.equity
        dd = (self.peak - state.equity) / self.peak if self.peak > 0 else 0.0

        if state.warming_up:
            return []

        orders = []
        sell_qty = {}   # symbol -> total raw units to sell this reply
        sell_plan = {}  # symbol -> [(lot_id, qty), ...]

        def note_sell(s, plan):
            if not plan:
                return
            sell_plan.setdefault(s, []).extend(plan)
            sell_qty[s] = sell_qty.get(s, 0) + sum(q for _, q in plan)

        def plan_fifo(s, qty):
            """FIFO consumption plan for `qty` raw units of s, net of what
            is already planned for sale in this reply."""
            planned = {}
            for lid, q in sell_plan.get(s, []):
                planned[lid] = planned.get(lid, 0) + q
            plan = []
            rem = qty
            for lot in self.lots[s]:
                if rem <= 0:
                    break
                avail = lot["qty"] - planned.get(lot["id"], 0)
                if avail <= 0:
                    continue
                take = avail if avail < rem else rem
                plan.append((lot["id"], take))
                rem -= take
            return plan

        held = [s for s in self.symbols
                if s in state.positions and state.positions[s].qty > 0
                and self.lots[s]]

        # --- drawdown flatten: sell everything, now. ---
        if dd > DD_FLAT:
            for s in held:
                note_sell(s, plan_fifo(s, self._lot_qty(s)))
            return self._emit(state, sell_qty, sell_plan, [])

        # --- per-lot exits: stop-loss / time exit (specific lots only). ---
        for s in held:
            px_now = self.closes[s][-1]
            for lot in list(self.lots[s]):
                gain = px_now / lot["px"] - 1.0
                if gain <= -SL or k - lot["k"] >= TMAX:
                    note_sell(s, [(lot["id"], lot["qty"])])

        # --- pending rotation-out remainder (5 bars after the first half). ---
        for s in list(self.exit_t):
            if k >= self.exit_t[s]:
                if self.lots[s]:
                    remaining = self._lot_qty(s) - sell_qty.get(s, 0)
                    if remaining > 0:
                        note_sell(s, plan_fifo(s, remaining))
                del self.exit_t[s]

        if dd > DD_NEW:
            return self._emit(state, sell_qty, sell_plan, [])

        buys = []  # (symbol, notional_units, kind)
        cash_left = state.cash
        committed = {s: 0 for s in self.symbols}

        def buy_size(s, want):
            nonlocal cash_left
            room = state.weight_room(s) - committed[s]
            size = want
            if size > room:
                size = room
            if size > cash_left:
                size = cash_left
            if size < MIN_NOTIONAL:
                return 0
            committed[s] += size
            cash_left -= size
            return size

        # --- rotation rebalance (every 60 scored bars from bar 240). ---
        if k >= 240 and k % REB == 0:
            ranked = sorted(self.symbols,
                            key=lambda s: self._ret240(s, len(self.closes[s]) - 1),
                            reverse=True)
            top = [s for s in ranked[:2]
                   if self._ret240(s, len(self.closes[s]) - 1) >= R240_MIN_BPS]
            for s in held:
                if s not in top:
                    remaining = self._lot_qty(s) - sell_qty.get(s, 0)
                    half = int(remaining * EXIT_SPLIT)
                    if half > 0:
                        note_sell(s, plan_fifo(s, half))
                    self.exit_t[s] = k + EXIT_DELAY
                    self.cooldown[s] = k
            for s in top:
                if s in state.positions and state.positions[s].qty > 0:
                    continue
                if k - self.cooldown.get(s, -10 ** 9) < COOLDOWN:
                    continue
                eq = state.equity
                size = buy_size(s, int(eq * CORE_SIZE * SPLITS[0]))
                if size > 0:
                    buys.append((s, size, "core"))
                    self.tranches[s] = [
                        {"k": k, "size": int(eq * CORE_SIZE * frac),
                         "delay": d, "kind": "core%d" % (i + 2)}
                        for i, (frac, d) in enumerate(zip(SPLITS[1:], DELAYS))
                    ]

        # --- follow-on tranches. ---
        for s in list(self.tranches):
            if s not in state.positions or state.positions[s].qty <= 0:
                continue
            if self.e8[s] is None or self.e21[s] is None:
                # No bar seen for this symbol yet: no trend to follow.
                continue
            n = len(self.closes[s]) - 1
            for info in list(self.tranches[s]):
                due = k - info["k"] >= info["delay"]
                ok = (self.e8[s] > self.e21[s]
                      and self._ret240(s, n) >= R240_MIN_BPS)
                if due and ok:
                    size = buy_size(s, info["size"])
                    if size > 0:
                        buys.append((s, size, info["kind"]))
                    self.tranches[s].remove(info)
                elif k - info["k"] > info["delay"] + 60:
                    self.tranches[s].remove(info)
            if not self.tranches[s]:
                del self.tranches[s]

        return self._emit(state, sell_qty, sell_plan, buys)

    def _emit(self, state, sell_qty, sell_plan, buys):
        orders = []
        for s in self.symbols:
            qty = sell_qty.get(s, 0)
            if qty <= 0:
                continue
            cid = self._next_cid()
            self.pending_sell[cid] = list(sell_plan.get(s, []))
            orders.append({"side": "sell", "symbol": s, "qty": qty,
                           "max_slippage_bps": MAX_SLIP_BPS, "client_id": cid})
        for s, size, kind in buys:
            cid = self._next_cid()
            self.pending_buy[cid] = (s, kind)
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": size,
                           "max_slippage_bps": MAX_SLIP_BPS, "client_id": cid})
        return orders[:16]


def main():
    strat = None

    def on_hello(state):
        nonlocal strat
        strat = Strategy(state.hello)

    def on_batch(state, batch):
        return strat.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
