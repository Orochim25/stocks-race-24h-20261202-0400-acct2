"""backtest_local.py — LOCAL-ONLY deterministic replay for main.py.

Drives main.py as a subprocess over the dev window bars and simulates the
grader's exact fill model (integer math, sequential constant-product pool
walk per symbol per open, decision checks, final flatten at the last close),
then reports net PnL / trades / max drawdown and checks determinism by
running main.py twice and comparing stdout byte-for-byte.

This script is NEVER run by the grader; it only reads the kit dataset on
this machine for local verification.

Usage:
    python3 backtest_local.py [--kit DIR] [--lo N] [--hi N]
    (defaults: kit = the stocks-race kit next to this repo, lo=0, hi=1440)
"""

import argparse
import gzip
import json
import math
import os
import subprocess
import sys
from math import gcd

KIT_DEFAULT = os.path.expanduser(
    "~/workspace/makefun/stocks-race-24h-20261202-0400-kit")
PY313 = os.path.expanduser("~/.local/bin/python3.13")
MAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")

SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
PRICE_SCALE = 7
QTY_SCALE = 8
QUOTE_SCALE = 6
FEE_BPS = 10
SLIP_BPS = 5
MIN_NOTIONAL = 1_000_000
MAX_ORDERS = 16
MAX_POSITIONS = 10
MAX_WEIGHT_BPS = 5000
CAPITAL = 1_000_000_000  # 1000 USDC in quote units
BPS = 10_000


def load_bars(kit):
    data = {}
    for s in SYMS:
        rows = []
        with gzip.open(os.path.join(kit, "dataset", "bars", s + ".ndjson.gz"), "rt") as f:
            for line in f:
                d = json.loads(line)
                rows.append({
                    "t": int(d["t"]),
                    "o": int(d["o"]), "h": int(d["h"]),
                    "l": int(d["l"]), "c": int(d["c"]),
                    "o_depth": [int(x) for x in d["o_depth"]],
                    "c_depth": [int(x) for x in d["c_depth"]],
                })
        rows.sort(key=lambda r: r["t"])
        data[s] = rows
    return data


def load_mints(kit):
    pools = json.load(open(os.path.join(kit, "dataset", "pools.json")))
    items = pools["pools"] if isinstance(pools, dict) else pools
    return {p["asset"]: p["mint"] for p in items}


def value(qty, price):
    return qty * price * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class Pool:
    """Constant-product pool, exact copy of the grader's BarsPool (bigint)."""

    def __init__(self, yn, yd, kn, kd, unit=10 ** 6):
        g = gcd(yn, yd)
        self.yn = yn // g
        self.yd = yd // g
        self.kn = kn
        self.kd = kd
        self.unit = unit

    @staticmethod
    def of(depth):
        d = [x * 10 ** QUOTE_SCALE for x in depth]
        prod = 1
        for x in d:
            prod *= x
        total = 0
        for i in range(len(d)):
            comp = 1
            for j, x in enumerate(d):
                if j != i:
                    comp *= x
            total += comp
        g = gcd(prod, total)
        return Pool(prod // g, total // g, (prod // g) ** 2, (total // g) ** 2)

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        return (num, den), Pool(yn2, self.yd, self.kn, self.kd, self.unit)

    def sell(self, val):
        t = self.kn * self.yd + val * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        return (num, den), Pool(self.kn * self.yn, t, self.kn, self.kd, self.unit)


def buy_fill(notional, open_px, pool):
    spend = notional * (BPS - FEE_BPS) // BPS
    (num, den), after = pool.buy(spend)
    price = open_px * (BPS + SLIP_BPS) * num // (BPS * den)
    qty = spend * 10 ** (QTY_SCALE + PRICE_SCALE) // (price * 10 ** QUOTE_SCALE)
    return {"price": price, "spend": spend, "fee": notional - spend,
            "qty": qty, "after": after}


def sell_fill(qty, open_px, pool):
    val = value(qty, open_px)
    (num, den), after = pool.sell(val)
    slipped = open_px * (BPS - SLIP_BPS) * den // (BPS * num)
    price = slipped if slipped >= 1 else 1
    gross = value(qty, price)
    proceeds = gross * (BPS - FEE_BPS) // BPS
    return {"price": price, "gross": gross, "fee": gross - proceeds,
            "proceeds": proceeds, "after": after}


class Sim:
    def __init__(self, data, mints, lo, hi):
        self.data = data
        self.mints = mints
        self.lo = lo
        self.hi = hi
        self.n = hi - lo
        self.cash = CAPITAL
        self.qty = {s: 0 for s in SYMS}
        self.cost = {s: 0 for s in SYMS}
        self.trades = 0
        self.peak = CAPITAL
        self.max_dd = 0.0
        self.equity_curve = []
        self.used_ids = set()
        self.pending = []  # orders decided at k-1, resolved at bar k
        self.per_sym_trades = {s: 0 for s in SYMS}

    def equity(self, k):
        e = self.cash
        for s in SYMS:
            e += value(self.qty[s], self.data[s][k]["c"])
        return e

    def mark(self, k):
        e = self.equity(k)
        if e > self.peak:
            self.peak = e
        dd = (self.peak - e) / self.peak if self.peak else 0.0
        if dd > self.max_dd:
            self.max_dd = dd
        self.equity_curve.append(e)

    def account(self, k):
        pos = [{"symbol": s, "qty": str(self.qty[s]),
                "cost_quote_units": str(self.cost[s])}
               for s in SYMS if self.qty[s] > 0]
        return {"cash_quote_units": str(self.cash), "positions": pos,
                "equity_quote_units": str(self.equity(k))}

    def decide_checks(self, k, orders):
        """Grader decision checks against the account at batch k.
        Returns list of (order, amount, reject_reason_or_None)."""
        eq = self.equity(k)
        buys = 0
        bought_by = {}
        sold_by = {}
        held = {s for s in SYMS if self.qty[s] > 0}
        open_syms = set(held)
        out = []
        for idx, o in enumerate(orders):
            s = o["symbol"]
            side = o["side"]
            written = int(o["notional_quote_units"] if side == "buy" else o["qty"])
            amount = written
            reject = None
            if idx >= MAX_ORDERS:
                reject = "max_orders_per_bar"
            elif o["client_id"] in self.used_ids:
                reject = "duplicate_client_id"
            elif s not in SYMS:
                reject = "not_in_universe"
            elif written == 0:
                reject = "zero_amount"
            elif k == self.hi - 1:
                reject = "after_end"
            elif side == "buy":
                cash_left = self.cash - buys
                held_value = value(self.qty[s], self.data[s][k]["c"])
                bought = bought_by.get(s, 0)
                if amount == 0:
                    reject = "insufficient_cash" if cash_left <= 0 else "max_weight"
                elif amount < MIN_NOTIONAL:
                    reject = "below_min_notional"
                elif amount > cash_left:
                    reject = "insufficient_cash"
                elif s not in open_syms and len(open_syms) >= MAX_POSITIONS:
                    reject = "max_open_positions"
                elif (held_value + bought + amount) * BPS > MAX_WEIGHT_BPS * eq:
                    reject = "max_weight"
                if reject is None:
                    buys += amount
                    bought_by[s] = bought + amount
                    open_syms.add(s)
            else:
                sold = sold_by.get(s, 0)
                available = self.qty[s] - sold
                if amount == 0 or amount > available:
                    reject = "insufficient_position"
                elif amount != available and value(amount, self.data[s][k]["c"]) < MIN_NOTIONAL:
                    reject = "below_min_notional"
                if reject is None:
                    sold_by[s] = sold + amount
            self.used_ids.add(o["client_id"])
            out.append((o, amount, reject))
        return out

    def resolve(self, k, decided):
        """Resolve pending orders (decided at k-1) at bar k's open.
        Returns the fills to deliver in batch k."""
        pools = {}
        fills = []
        for o, amount, reject in decided:
            s = o["symbol"]
            bar = self.data[s][k]
            t_dec = self.data[s][k - 1]["t"]
            base = {"client_id": o["client_id"], "symbol": s, "side": o["side"],
                    "status": "rejected", "reason": reject,
                    "decided_bar": t_dec, "fill_bar": bar["t"],
                    "price": "0", "qty": "0",
                    "notional_quote_units": "0", "fee_quote_units": "0"}
            if reject is not None:
                fills.append(base)
                continue
            if s not in pools:
                pools[s] = Pool.of(bar["o_depth"])
            pool = pools[s]
            close_dec = self.data[s][k - 1]["c"]
            max_slip = int(o["max_slippage_bps"])
            if o["side"] == "buy":
                f = buy_fill(amount, bar["o"], pool)
                pools[s] = f["after"]
                if f["price"] * BPS > close_dec * (BPS + max_slip):
                    base["reason"] = "max_slippage"
                    fills.append(base)
                    continue
                if f["qty"] == 0:
                    base["reason"] = "zero_amount"
                    fills.append(base)
                    continue
                self.cash -= amount
                self.qty[s] += f["qty"]
                self.cost[s] += amount
                self.trades += 1
                self.per_sym_trades[s] += 1
                base.update({"status": "filled", "reason": None,
                             "price": str(f["price"]), "qty": str(f["qty"]),
                             "notional_quote_units": str(amount),
                             "fee_quote_units": str(f["fee"])})
                fills.append(base)
            else:
                f = sell_fill(amount, bar["o"], pool)
                pools[s] = f["after"]
                if f["price"] * BPS < close_dec * (BPS - max_slip):
                    base["reason"] = "max_slippage"
                    fills.append(base)
                    continue
                self.cash += f["proceeds"]
                self.cost[s] = self.cost[s] * (self.qty[s] - amount) // self.qty[s]
                self.qty[s] -= amount
                self.trades += 1
                self.per_sym_trades[s] += 1
                base.update({"status": "filled", "reason": None,
                             "price": str(f["price"]), "qty": str(amount),
                             "notional_quote_units": str(f["proceeds"]),
                             "fee_quote_units": str(f["fee"])})
                fills.append(base)
        return fills

    def flatten(self, k):
        for s in SYMS:
            q = self.qty[s]
            if q <= 0:
                continue
            bar = self.data[s][k]
            pool = Pool.of(bar["c_depth"])
            f = sell_fill(q, bar["c"], pool)
            self.cash += f["proceeds"]
            self.qty[s] = 0
            self.cost[s] = 0


def run_once(data, mints, lo, hi):
    sim = Sim(data, mints, lo, hi)
    hello = {"type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "1",
             "symbols": [{"symbol": s, "mint": mints[s],
                          "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}
                         for s in SYMS],
             "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE,
                         "quote_units": str(CAPITAL)},
             "bar_interval": "1m",
             "first_close_ms": data[SYMS[0]][lo]["t"],
             "caps": {"max_open_positions": MAX_POSITIONS,
                      "max_orders_per_bar": MAX_ORDERS,
                      "max_weight_bps": MAX_WEIGHT_BPS,
                      "shorts": False, "leverage": False},
             "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS,
                      "min_notional_quote_units": str(MIN_NOTIONAL)},
             "latency_bars": 1}
    proc = subprocess.Popen([PY313, "-P", "-s", MAIN],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    out_lines = []
    try:
        proc.stdin.write(json.dumps(hello) + "\n")
        proc.stdin.flush()
        decided = []
        for k in range(lo, hi):
            fills = sim.resolve(k, decided) if decided else []
            sim.mark(k)
            bars = []
            for s in SYMS:
                b = sim.data[s][k]
                bars.append({"symbol": s, "t": b["t"], "o": str(b["o"]),
                             "h": str(b["h"]), "l": str(b["l"]), "c": str(b["c"]),
                             "v": None,
                             "o_depth": [str(x) for x in b["o_depth"]],
                             "c_depth": [str(x) for x in b["c_depth"]]})
            batch = {"type": "batch", "seq": k - lo, "t": sim.data[SYMS[0]][k]["t"],
                     "bars": bars, "fills": fills, "account": sim.account(k)}
            proc.stdin.write(json.dumps(batch) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("main.py stopped early at bar %d: %s"
                                   % (k, proc.stderr.read()[-2000:]))
            out_lines.append(line)
            reply = json.loads(line)
            assert reply["seq"] == k - lo, "seq mismatch at bar %d" % k
            decided = sim.decide_checks(k, reply["orders"])
        # Last batch's orders are rejected (after_end) — already handled by
        # decide_checks; flatten at the last close and send done.
        sim.flatten(hi - 1)
        sim.mark(hi - 1)
        done = {"type": "done", "seq": hi - lo, "reason": "end_of_data",
                "account": sim.account(hi - 1)}
        proc.stdin.write(json.dumps(done) + "\n")
        proc.stdin.flush()
        proc.stdin.close()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    err = proc.stderr.read()
    if proc.returncode != 0:
        raise RuntimeError("main.py exited %d: %s" % (proc.returncode, err[-2000:]))
    pnl = (sim.cash - CAPITAL) / 1e6
    return {"pnl": pnl, "trades": sim.trades, "max_dd": sim.max_dd,
            "final": sim.cash / 1e6, "peak": sim.peak / 1e6,
            "per_sym": dict(sim.per_sym_trades),
            "stdout": "".join(out_lines).encode(), "stderr": err}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", default=KIT_DEFAULT)
    ap.add_argument("--lo", type=int, default=0)
    ap.add_argument("--hi", type=int, default=1440)
    args = ap.parse_args()
    data = load_bars(args.kit)
    mints = load_mints(args.kit)
    r1 = run_once(data, mints, args.lo, args.hi)
    r2 = run_once(data, mints, args.lo, args.hi)
    print("bars %d-%d: net PnL $%+.2f  trades %d  max DD %.2f%%  "
          "final $%.2f  peak $%.2f  per-symbol %s"
          % (args.lo, args.hi, r1["pnl"], r1["trades"], r1["max_dd"] * 100,
             r1["final"], r1["peak"], r1["per_sym"]))
    print("DETERMINISM: two runs byte-identical: %s"
          % (r1["stdout"] == r2["stdout"],))
    if r1["stderr"].strip():
        print("main.py stderr (run 1):", r1["stderr"][-500:])


if __name__ == "__main__":
    main()
