# Data study: which launch features predict a winner on the dev dataset?
# For every coin, hypothetically buy at the first trade at age >= entry_age, then walk
# forward: does value (net of curve fees) hit TP before SL within horizon? Correlate with
# features visible at entry.

import json
import os
import sys
import hashlib
import gzip
from collections import defaultdict

KIT = sys.argv[1] if len(sys.argv) > 1 else "."
BPS = 10_000
FEE = 125  # protocol+creator bps combined, approx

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

# Universe membership.
members = set()
mints_all = set()
for e in events:
    if e["event"] == "CreateEvent" and e["mint"] not in members:
        h = int(hashlib.sha256(e["mint"].encode()).hexdigest(), 16)
        if (e["quote_mint"] == "11111111111111111111111111111111"
                and not e["is_mayhem_mode"] and not e["is_cashback_enabled"]
                and e["mint"] not in excluded and h % modulus == residue):
            members.add(e["mint"])
    mints_all.add(e["mint"])
print("universe mints:", len(members), "total mints:", len(mints_all))

# Per-coin trade tape (universe only).
tapes = defaultdict(list)  # mint -> list of (slot, buy, sol, user, vq, vt, rq)
creates = {}
for e in events:
    m = e["mint"]
    if m not in members:
        continue
    k = e["event"]
    if k == "CreateEvent":
        creates[m] = e
    elif k == "TradeEvent":
        tapes[m].append((e["slot"], e["is_buy"], int(e["sol_amount"]), e["user"],
                         int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                         int(e["real_quote_reserves"]), e["user"] == e["creator"]))

ENTRY_AGE = 3
TP = 0.15
SL = 0.12
HORIZON = 600  # slots

rows = []
for m, tape in tapes.items():
    if not tape:
        continue
    cr = creates.get(m)
    if cr is None:
        continue
    cs = cr["slot"]
    dev_buy = 0
    buyers = set()
    bought = sold = 0
    i0 = None
    for i, t in enumerate(tape):
        slot, buy, sol, user, vq, vt, rq, is_dev = t
        if buy and is_dev and slot == cs:
            dev_buy += sol
        if buy and not is_dev:
            buyers.add(user)
        if buy:
            bought += sol
        else:
            sold += sol
        if i0 is None and slot - cs >= ENTRY_AGE:
            i0 = i
    if i0 is None:
        continue
    # Entry state from the tape just before i0 (reserves at entry = tape[i0]'s post-trade reserves).
    t0 = tape[i0]
    vq0, vt0 = t0[4], t0[5]
    rq0 = t0[6]
    price0 = vq0 / vt0
    # Walk forward with a hypothetical 0.01 SOL buy at i0's reserves.
    spend = 10_000_000
    net0 = spend * BPS // (BPS + 95 + 30)
    tokens = (net0 - 1) * vt0 // (vq0 + net0 - 1)
    if tokens <= 0:
        continue
    best_v = worst_v = None
    hit_tp = hit_sl = False
    tp_slot = sl_slot = None
    for t in tape[i0:]:
        vq, vt = t[4], t[5]
        q = tokens * vq // (vt + tokens)
        v = q - (q * FEE + BPS - 1) // BPS
        gain = v / spend - 1
        if best_v is None or v > best_v:
            best_v = v
        if worst_v is None or v < worst_v:
            worst_v = v
        if not hit_tp and v >= spend * (1 + TP):
            hit_tp, tp_slot = True, t[0]
        if not hit_sl and v <= spend * (1 - SL):
            hit_sl, sl_slot = True, t[0]
        if hit_tp and hit_sl:
            break
    # Features at entry.
    sold_before = sold
    feat = {
        "mint": m[:8],
        "dev_buy_sol": dev_buy / 1e9,
        "buyers": len(buyers),
        "sell_ratio": sold_before / bought if bought else 9.9,
        "rq_sol": rq0 / 1e9,
        "trades": i0,
        "tp": hit_tp and (not hit_sl or tp_slot <= sl_slot),
        "tp_then_sl": hit_tp and hit_sl and tp_slot <= sl_slot,
    }
    rows.append(feat)

n = len(rows)
print("coins with entry:", n)
print("TP-before-SL rate:", sum(1 for r in rows if r["tp"]) / n)


def bucket(key, f):
    groups = defaultdict(list)
    for r in rows:
        groups[f(r)].append(r["tp"])
    print(f"--- {key}")
    for g in sorted(groups, key=lambda x: (isinstance(x, str), x)):
        v = groups[g]
        print(f"  {g}: n={len(v)} rate={sum(v)/len(v):.3f}")


bucket("dev_buy_sol", lambda r: "<0.1" if r["dev_buy_sol"] < 0.1 else "<0.5" if r["dev_buy_sol"] < 0.5 else "<1.5" if r["dev_buy_sol"] < 1.5 else ">=1.5")
bucket("buyers", lambda r: r["buyers"] if r["buyers"] < 6 else "6+")
bucket("sell_ratio", lambda r: "0" if r["sell_ratio"] == 0 else "<0.1" if r["sell_ratio"] < 0.1 else "<0.3" if r["sell_ratio"] < 0.3 else ">=0.3")
bucket("rq_sol", lambda r: "<0.5" if r["rq_sol"] < 0.5 else "<1.5" if r["rq_sol"] < 1.5 else "<4" if r["rq_sol"] < 4 else ">=4")
