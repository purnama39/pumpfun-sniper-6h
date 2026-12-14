# Staged parameter sweep over rolling windows of the dev dataset, with the local engine.
#
# python3 tools/sweep_windows.py <kit dir> <stage.json>
#
# stage.json: {"strategy": "sniper", "base": {...}, "grid": {param: [values...]}, "coords": true}
# Every config is scored on every rolling window (6h, stride 2h) with several failed-tx
# keys averaged, and rows are appended to sweep_results.jsonl for aggregation. The aim:
# pick the config that wins the MAJORITY of windows, never a single dev-window best.

import json
import os
import sys
import time
from multiprocessing import Pool

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))

import sim  # noqa: E402
from strategy_core import DEFAULT_PARAMS  # noqa: E402
from sniper_core import SNIPER_PARAMS  # noqa: E402
from run_sim import run_window  # noqa: E402

KIT = None
WINDOWS = None
FAIL_KEYS = [11, 22]
HOURS = 6.0
STRIDE = 2.0

_STATE = {}


def _init(kit, strategy):
    global KIT, WINDOWS, _STATE
    KIT = kit
    events, end_slot = sim.load_dataset(kit)
    t0 = events[0]["block_time"]
    t1 = events[-1]["block_time"]
    win = HOURS * 3600.0
    stride = STRIDE * 3600.0
    wins = []
    s = t0
    while True:
        e = s + win
        if e > t1:
            e = t1
        evs = [x for x in events if s <= x["block_time"] <= e]
        wins.append(sim.slice_batches(evs))
        if e >= t1:
            break
        s += stride
    WINDOWS = wins
    _STATE["strategy"] = strategy


def _score(cfg):
    base, kind = _STATE["strategy"]
    params = dict(base)
    params.update(cfg)
    nets = []
    dds = []
    mints = []
    for batches in WINDOWS:
        net_sum = 0.0
        for fk in FAIL_KEYS:
            r = run_window(batches, params, fail_key=fk, kind=kind)
            net_sum += r["netPnl"] / 1e9
            dds.append(r["maxDrawdown"])
            mints.append(r["mints"])
        nets.append(net_sum / len(FAIL_KEYS))
    pos = sum(1 for n in nets if n > 0)
    return {
        "cfg": cfg,
        "nets": [round(n, 4) for n in nets],
        "mean": round(sum(nets) / len(nets), 4),
        "worst": round(min(nets), 4),
        "pos": pos,
        "n": len(nets),
        "max_dd": round(max(dds), 4),
        "min_mints": min(mints),
    }


def main():
    kit = sys.argv[1]
    stage = json.load(open(sys.argv[2]))
    base = stage.get("base", {})
    grid = stage.get("grid", {})
    strategy = (base.get("__kind__", stage.get("strategy", "sniper")),
                base.get("__kind__", stage.get("strategy", "sniper")))
    kind = stage.get("strategy", "sniper")
    if kind == "sniper":
        base = dict(SNIPER_PARAMS)
    else:
        base = dict(DEFAULT_PARAMS)
    base.update(stage.get("base", {}))
    combos = [{}]
    for k, vals in grid.items():
        nxt = []
        for c in combos:
            for v in vals:
                d = dict(c)
                d[k] = v
                nxt.append(d)
        combos = nxt
    t0 = time.time()
    with Pool(2, initializer=_init, initargs=(kit, (base, kind))) as pool:
        rows = []
        for i, row in enumerate(pool.imap_unordered(_score, combos)):
            rows.append(row)
            print(f"[{i+1}/{len(combos)}] {row['mean']:+.3f} worst {row['worst']:+.3f} "
                  f"pos {row['pos']}/{row['n']} dd {row['max_dd']:.3f} mints {row['min_mints']} "
                  f"{json.dumps(row['cfg'])} ({time.time()-t0:.0f}s)", flush=True)
    out = os.path.join(HERE, "..", "sweep_results.jsonl")
    with open(out, "a") as fh:
        for row in rows:
            fh.write(json.dumps({"stage": stage.get("name", ""), "kind": kind,
                                 "base_key": stage.get("name", ""), **row}) + "\n")
    rows.sort(key=lambda r: (-r["pos"], -r["mean"]))
    print("TOP:")
    for r in rows[:10]:
        print(json.dumps(r))


if __name__ == "__main__":
    main()
