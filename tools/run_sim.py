# Offline sweep harness: run the strategy over the kit's dev dataset (whole or in
# rolling windows) with the local engine port, scoring parameter grids across windows.
#
# Usage: python3 tools/run_sim.py <kit dir> [--base <json>] [--grid <json>] [--top N]
#        [--windows N] [--stride HOURS] [--hours 6] [--failkeys 11,22,33,44]
#
# Rolling windows: the dataset covers 24h; --hours cuts windows of that length (in slot
# terms, from block time), --stride moves the window start by that many hours, giving N
# windows. A config is judged on how many windows it wins, not on one dev score.

import json
import sys
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))

import sim  # noqa: E402
from strategy_core import Strategy, DEFAULT_PARAMS  # noqa: E402
from sniper_core import SniperStrategy  # noqa: E402

GUARD_MIN_MINTS = 20
GUARD_MAX_DD = 0.5
GUARD_MIN_BUY = 10_000_000  # 0.01 SOL


class SimView:
    """Adapts the sim engine's Snapshot to the strategy_core view interface."""

    __slots__ = ("slot", "events", "fills", "positions", "costs", "curves", "free_cash_sol",
                 "max_open", "max_orders", "tx_fee_sol", "max_order_bps", "pending",
                 "_pend_by_mint", "_pend_sells", "_snap", "_marks", "_raw", "_cache")

    def __init__(self, snap, hello):
        self._snap = snap
        self.slot = snap.slot
        self.events = snap.events
        self.fills = snap.fills
        self.positions = {m: p[0] for m, p in snap.positions.items()}
        self.costs = {m: p[1] for m, p in snap.positions.items()}
        self._marks = {m["mint"]: m for m in snap.marks}
        self._raw = snap.curves
        self._cache = {}
        self.curves = {}  # lazy: use view.curve(mint)
        fees = hello["fees"]
        tx = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        pend = 0
        for p in snap.pending:
            o = p["order"]
            pend += tx
            if o["side"] == "buy":
                pend += o["quote_lamports"]
        self.free_cash_sol = (snap.cash - pend) / 1e9
        caps = hello["caps"]
        self.max_open = caps["max_open_positions"]
        self.max_orders = caps["max_orders_per_batch"]
        self.max_order_bps = caps["max_order_bps_of_real_reserve"]
        self.tx_fee_sol = tx / 1e9
        pend_by_mint = {}
        pend_sells = set()
        plist = []
        for p in snap.pending:
            o = p["order"]
            plist.append({"side": o["side"], "mint": o["mint"]})
            m = o["mint"]
            pend_by_mint[m] = pend_by_mint.get(m, 0) + 1
            if o["side"] == "sell":
                pend_sells.add(m)
        self.pending = plist
        self._pend_by_mint = pend_by_mint
        self._pend_sells = pend_sells

    def curve(self, mint):
        """Latest tradeable reserves view for a mint: {"vq","vt","rq","complete"} or None."""
        d = self._cache.get(mint)
        if d is not None:
            return d
        mk = self._marks.get(mint)
        if mk is not None:
            d = {"vq": int(mk["virtual_quote_reserves"]), "vt": int(mk["virtual_token_reserves"]),
                 "rq": int(mk["real_quote_reserves"]), "complete": False}
        else:
            c = self._raw.get(mint)
            if c is None:
                return None
            s = sim.offset_reserves(c)
            d = {"vq": s[0], "vt": s[1], "rq": s[2], "complete": c.complete}
        self._cache[mint] = d
        return d

    def pending_counts(self):
        return self._pend_by_mint, self._pend_sells

    def max_buy_lamports(self, mint):
        c = self._snap.curves.get(mint)
        if c is None or c.complete:
            return 0
        return c.rq * self.max_order_bps // sim.BPS


class Bot:
    def __init__(self, params, kind="momentum"):
        self.strategy = SniperStrategy(params) if kind == "sniper" else Strategy(params)
        self._next = 1

    def on_hello(self, snap):
        self.strategy.on_hello(None)

    def on_batch(self, snap):
        view = SimView(snap, sim.HELLO)
        orders = self.strategy.on_batch(view)
        out = []
        for i, (side, mint, amount, slip) in enumerate(orders):
            out.append((side, "o%d" % (self._next + i), mint, amount, slip))
        self._next += len(out)
        return out


def run_window(batches, params, fail_key=None, end_slot=None, kind="momentum"):
    bot = Bot(params, kind)
    return sim.simulate(batches, sim.HELLO, bot, fail_key=fail_key, end_slot=end_slot)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("kit")
    ap.add_argument("--base", default="{}")
    ap.add_argument("--grid", default="{}")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--windows", type=int, default=7)
    ap.add_argument("--stride", type=float, default=3.0)
    ap.add_argument("--hours", type=float, default=6.0)
    ap.add_argument("--failkeys", default="11,22,33,44")
    ap.add_argument("--single", default=None, help="run one config and print details")
    ap.add_argument("--strategy", default="sniper", choices=["sniper", "momentum"])
    ap.add_argument("--default-params", default=None, choices=["sniper", None])
    args = ap.parse_args()

    events, end_slot = sim.load_dataset(args.kit)
    t0 = events[0]["block_time"] if events and events[0].get("block_time") else None
    t1 = events[-1]["block_time"] if events and events[-1].get("block_time") else None
    total_h = (t1 - t0) / 3600.0
    fail_keys = [int(x) for x in args.failkeys.split(",") if x]
    base = dict(DEFAULT_PARAMS)
    if args.strategy == "sniper":
        from sniper_core import SNIPER_PARAMS
        base = dict(SNIPER_PARAMS)
    base.update(json.loads(args.base))

    if args.single:
        params = dict(base)
        params.update(json.loads(args.single))
        batches = sim.slice_batches(events)
        r = run_window(batches, params, fail_key=fail_keys[0], kind=args.strategy)
        trips = sorted(r["trips"], key=lambda t: -t[3])
        print(json.dumps({
            "net_sol": r["netPnl"] / 1e9, "fills": r["fills"], "mints": r["mints"],
            "dd": r["maxDrawdown"], "trips": len(r["trips"]),
            "rejects": r["rejectReasons"],
            "best_trips": [(t[0][:8], t[3] / 1e9) for t in trips[:5]],
            "worst_trips": [(t[0][:8], t[3] / 1e9) for t in trips[-5:]],
        }, indent=1))
        return

    # Window boundaries from block time.
    stride = args.stride * 3600.0
    win = args.hours * 3600.0
    starts = []
    s = t0
    while True:
        e = s + win
        if e > t1 and starts:
            break
        if e > t1:
            e = t1
        starts.append((s, e))
        if e >= t1:
            break
        s += stride
    # Pre-slice event index by time for speed: events sorted by slot; block_time monotone-ish.
    wins = []
    for (s, e) in starts:
        evs = [x for x in events if x.get("block_time") is not None and s <= x["block_time"] <= e]
        batches = sim.slice_batches(evs)
        wins.append(batches)
    print(f"windows: {len(wins)}", file=sys.stderr)

    keys = list(json.loads(args.grid).keys())
    grid = json.loads(args.grid)
    combos = [{}]
    for k in keys:
        nxt = []
        for c in combos:
            for v in grid[k]:
                d = dict(c)
                d[k] = v
                nxt.append(d)
        combos = nxt
    rows = []
    for i, c in enumerate(combos):
        params = dict(base)
        params.update(c)
        nets = []
        stats = []
        for wi, batches in enumerate(wins):
            for fk in fail_keys:
                r = run_window(batches, params, fail_key=fk, kind=args.strategy)
                nets.append(r["netPnl"] / 1e9)
                stats.append((r["mints"], r["maxDrawdown"], r["fills"], len(r["trips"])))
        mean = sum(nets) / len(nets)
        worst = min(nets)
        med_mints = sorted(x[0] for x in stats)[len(stats) // 2]
        max_dd = max(x[1] for x in stats)
        min_fills = min(x[2] for x in stats)
        rows.append({"c": c, "mean": mean, "worst": worst, "wins": sum(1 for n in nets if n > 0),
                     "neg": sum(1 for n in nets if n <= 0), "mints": med_mints, "dd": max_dd,
                     "fills": min_fills, "nets": [round(n, 3) for n in nets]})
        print(f"[{i+1}/{len(combos)}] mean {mean:.3f} worst {worst:.3f} pos {rows[-1]['wins']}/{len(nets)} "
              f"mints {med_mints} dd {max_dd:.3f} fills {min_fills} {json.dumps(c)}", file=sys.stderr)
    rows.sort(key=lambda r: (-r["wins"], -r["mean"]))
    for r in rows[: args.top]:
        print(json.dumps(r))


if __name__ == "__main__":
    main()
