# Data study 2: combined entry filters, entry age, and TP/SL grid on the dev tape data.

import json
import os
import sys
import hashlib
import gzip
from collections import defaultdict

KIT = sys.argv[1] if len(sys.argv) > 1 else "."
BPS = 10_000
FEE = 125

manifest = json.load(open(os.path.join(KIT, "dataset", "manifest.json")))
sample = manifest["universe"]["sample"]
modulus, residue = sample["modulus"], sample["residue"]
excluded = {x["mint"] if isinstance(x, dict) else x for x in manifest.get("excluded_mints", [])}

events = []
for name in sorted(os.listdir(os.path.join(KIT, "dataset", "events"))):
    if not name.endswith(".ndjson.gz"):
        continue
    with gzip.open(os.path.join(KIT, "dataset", "events", name), "rt") as fh:
        for line in fh:
            if line.strip():
                events.append(json.loads(line))

members = set()
for e in events:
    if e["event"] == "CreateEvent" and e["mint"] not in members:
        h = int(hashlib.sha256(e["mint"].encode()).hexdigest(), 16)
        if (e["quote_mint"] == "11111111111111111111111111111111"
                and not e["is_mayhem_mode"] and not e["is_cashback_enabled"]
                and e["mint"] not in excluded and h % modulus == residue):
            members.add(e["mint"])

tapes = defaultdict(list)
creates = {}
for e in events:
    m = e["mint"]
    if m not in members:
        continue
    if e["event"] == "CreateEvent":
        creates[m] = e
    elif e["event"] == "TradeEvent":
        tapes[m].append((e["slot"], e["is_buy"], int(e["sol_amount"]), e["user"],
                         int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                         int(e["real_quote_reserves"]), e["user"] == e["creator"]))

SPEND = 10_000_000


def entry_state(tape, cs, entry_age):
    dev_buy = buyers = bought = sold = 0
    buyer_set = set()
    i0 = None
    for i, t in enumerate(tape):
        slot, buy, sol, user, vq, vt, rq, is_dev = t
        if buy and is_dev and slot == cs:
            dev_buy += sol
        if buy and not is_dev:
            buyer_set.add(user)
        if buy:
            bought += sol
        else:
            sold += sol
        if i0 is None and slot - cs >= entry_age:
            i0 = i
    if i0 is None:
        return None
    t0 = tape[i0]
    return {"i0": i0, "vq": t0[4], "vt": t0[5], "rq": t0[6], "dev_buy": dev_buy,
            "buyers": len(buyer_set), "sell_ratio": sold / bought if bought else 9.9}


def walk(tape, i0, tp, sl, horizon):
    vq0, vt0 = tape[i0][4], tape[i0][5]
    net0 = SPEND * BPS // (BPS + 95 + 30)
    tokens = (net0 - 1) * vt0 // (vq0 + net0 - 1)
    if tokens <= 0:
        return None
    tp_slot = sl_slot = None
    best = 0.0
    for t in tape[i0:i0 + horizon]:
        vq, vt = t[4], t[5]
        q = tokens * vq // (vt + tokens)
        v = q - (q * FEE + BPS - 1) // BPS
        gain = v / SPEND - 1
        best = max(best, gain)
        if tp_slot is None and v >= SPEND * (1 + tp):
            tp_slot = t[0]
        if sl_slot is None and v <= SPEND * (1 - sl):
            sl_slot = t[0]
        if tp_slot is not None and sl_slot is not None:
            break
    if tp_slot is not None and (sl_slot is None or tp_slot <= sl_slot):
        return (tp, best)
    if sl_slot is not None:
        return (-sl, best)
    # neither hit within horizon: mark-to-market at end
    t = tape[min(i0 + horizon, len(tape) - 1)]
    vq, vt = t[4], t[5]
    q = tokens * vq // (vt + tokens)
    v = q - (q * FEE + BPS - 1) // BPS
    return (v / SPEND - 1, best)


def ev(rows):
    n = len(rows)
    if n == 0:
        return (0, 0, 0)
    return (sum(r[0] for r in rows) / n, n, sum(1 for r in rows if r[0] > 0) / n)


coins = []
for m, tape in tapes.items():
    cr = creates.get(m)
    if cr is None or not tape:
        continue
    coins.append((m, tape, cr["slot"]))
print("coins:", len(coins))

for age in (2, 3, 8, 20, 50):
    rows = []
    for m, tape, cs in coins:
        st = entry_state(tape, cs, age)
        if st is None:
            continue
        rows.append((st, walk(tape, st["i0"], 0.15, 0.12, 600)))
    print(f"age {age}: all EV {ev([r[1] for r in rows])}")

AGE = 3
studies = []
for m, tape, cs in coins:
    st = entry_state(tape, cs, AGE)
    if st is None:
        continue
    studies.append((m, tape, st))

def filt(st, f):
    return f(st)

FILTERS = {
    "all": lambda st: True,
    "buyers>=6": lambda st: st["buyers"] >= 6,
    "buyers>=6,rq>=1.5": lambda st: st["buyers"] >= 6 and st["rq"] >= 1.5e9,
    "buyers>=6,rq>=4": lambda st: st["buyers"] >= 6 and st["rq"] >= 4e9,
    "buyers>=6,dev>=1": lambda st: st["buyers"] >= 6 and st["dev_buy"] >= 1e9,
    "buyers>=10,rq>=4": lambda st: st["buyers"] >= 10 and st["rq"] >= 4e9,
    "buyers>=6,rq>=2,sr<0.5": lambda st: st["buyers"] >= 6 and st["rq"] >= 2e9 and st["sell_ratio"] < 0.5,
    "buyers>=6,rq>=4,sr<0.5": lambda st: st["buyers"] >= 6 and st["rq"] >= 4e9 and st["sell_ratio"] < 0.5,
    "buyers>=6,rq>=2,dev>=1": lambda st: st["buyers"] >= 6 and st["rq"] >= 2e9 and st["dev_buy"] >= 1e9,
}

print("filter study (TP15/SL12, horizon 600):")
for name, f in FILTERS.items():
    sel = [walk(tape, st["i0"], 0.15, 0.12, 600) for m, tape, st in studies if f(st)]
    e = ev(sel)
    print(f"  {name}: n={e[1]} EV={e[0]*100:.2f}% win={e[2]:.3f}")

print("TP/SL grid on buyers>=6,rq>=2,dev>=1 (horizon 600):")
sel_set = [(m, tape, st) for m, tape, st in studies if FILTERS["buyers>=6,rq>=2,dev>=1"](st)]
for tp in (0.10, 0.15, 0.25, 0.40, 0.80):
    line = []
    for sl in (0.06, 0.10, 0.15, 0.25, 0.40):
        e = ev([walk(tape, st["i0"], tp, sl, 600) for m, tape, st in sel_set])
        line.append(f"sl{sl}:{e[0]*100:+.2f}%/n{e[1]}")
    print(f"  tp{tp}: " + "  ".join(line))
