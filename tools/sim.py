# Local replay-market engine for the agent-fun/replay/v2 pump.fun competition.
#
# A dependency-free port of the house replay market model (fee curve, latency, slippage,
# force closes, failed-tx draw), written from the protocol description, used only for
# offline parameter sweeps on the dev window. The grader's own engine is what scores.
#
# The dataset loader mirrors the harness: only SOL-quoted, non-mayhem, non-cashback mints
# whose sha256(mint) % modulus == residue belong to the universe.
#
# Windows: the caller slices the filtered event stream by slot range; each slice becomes a
# list of per-slot batches, exactly like the harness groups events by slot.

import hashlib
import json
import math
import os
import re

BPS = 10_000
MASK = (1 << 64) - 1
GAMMA = 0x9E3779B97F4A7C15
FAILED_TX = 0x6661696C65642D74
PUBLIC_FAIL_KEY = 0x6661696C2D6B6579
PART_RE = re.compile(r"events/part-\d{5}\.ndjson\.gz$")

HELLO = {
    "type": "hello",
    "protocol": "agent-fun/replay/v2",
    "seed": "0",
    "universe": {
        "program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
        "quote": "SOL",
        "mayhem": "excluded",
        "exclude_cashback": True,
        "sample": {"hash": "sha256", "modulus": 16, "residue": 0},
    },
    "capital": {"lamports": "10000000000"},
    "caps": {
        "max_open_positions": 5,
        "max_order_bps_of_real_reserve": 100,
        "max_orders_per_batch": 16,
        "shorts": False,
        "leverage": False,
    },
    "latency_slots": 2,
    "fees": {
        "protocol_bps_fallback": 95,
        "creator_bps_fallback": 30,
        "base_fee_lamports": "5000",
        "priority_fee_lamports": "100000",
        "failed_tx_bps": 200,
    },
}


def mix64(z0):
    z = z0 & MASK
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
    return z ^ (z >> 31)


def keyed_u64(seed, *parts):
    h = mix64((seed + GAMMA) & MASK)
    for p in parts:
        h = mix64(((h ^ (p & MASK)) + GAMMA) & MASK)
    return h


def ceil_div(a, b):
    return -((-a) // b)


def tdiv(a, b):
    """BigInt division: truncate toward zero."""
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def fee_of(amount, bps):
    return ceil_div(amount * bps, BPS)


def sell_quote_out(t, s):
    return tdiv(t * s[0], s[1] + t)  # s = (vq, vt, rq, rt)


def buy_quote_in_for_tokens(t, s):
    return tdiv(t * s[0], s[1] - t) + 1


def buy_tokens_out_for_quote(q, s):
    return 0 if q <= 1 else ((q - 1) * s[1]) // (s[0] + q - 1)


class Curve:
    __slots__ = ("vq", "vt", "rq", "rt", "complete", "last_trade", "last_trade_slot", "off_q", "off_t", "state_slot")

    def __init__(self):
        self.vq = self.vt = self.rq = self.rt = 0
        self.complete = False
        self.last_trade = None
        self.last_trade_slot = -1
        self.off_q = 0
        self.off_t = 0
        self.state_slot = -1


def offset_reserves(c):
    num, den = 1, 1
    if c.off_t > c.rt:
        num, den = c.rt, c.off_t
    if c.off_q < 0 and c.rq * den < num * -c.off_q:
        num, den = c.rq, -c.off_q
    def scale(x):
        if num == den:
            return x
        if x >= 0:
            return (x * num) // den
        return -((-x * num) // den)
    q = scale(c.off_q)
    t = scale(c.off_t)
    return (c.vq + q, c.vt - t, c.rq + q, c.rt - t)


def quote_buy_exact_in(spend, s, proto_bps, creator_bps):
    net0 = (spend * BPS) // (BPS + proto_bps + creator_bps)
    fee = fee_of(net0, proto_bps)
    creator_fee = fee_of(net0, creator_bps)
    over = net0 + fee + creator_fee - spend
    if over < 0:
        over = 0
    q0 = net0 - over
    t = buy_tokens_out_for_quote(q0, s)
    if t > s[3]:
        tc = s[3]
        if tc == 0:
            return (0, 0, 0)
        q = buy_quote_in_for_tokens(tc, s)
        return (q, tc, q + fee_of(q, proto_bps) + fee_of(q, creator_bps))
    return (q0, t, q0 + fee + creator_fee)


def quote_sell(t, s, proto_bps, creator_bps):
    q = sell_quote_out(t, s)
    return (q, q - fee_of(q, proto_bps) - fee_of(q, creator_bps))


def load_dataset(kit):
    """Filtered, in-order event list of the kit's dev dataset."""
    manifest = json.load(open(os.path.join(kit, "dataset", "manifest.json")))
    files = manifest.get("files")
    if files:
        paths = [f["path"] for f in files]
    else:
        paths = sorted(p for p in os.listdir(os.path.join(kit, "dataset", "events")) if PART_RE.search(p))
        paths = ["events/" + p for p in paths]
    import gzip
    all_events = []
    for p in paths:
        with gzip.open(os.path.join(kit, "dataset", p), "rt") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    all_events.append(json.loads(line))
    sample = manifest["universe"]["sample"]
    modulus = sample["modulus"]
    residue = sample["residue"]
    excluded = {x["mint"] if isinstance(x, dict) else x for x in manifest.get("excluded_mints", [])}
    members = set()
    events = []
    for e in all_events:
        if e["event"] == "CreateEvent" and e["mint"] not in members:
            h = int(hashlib.sha256(e["mint"].encode()).hexdigest(), 16)
            if (
                e["quote_mint"] == "11111111111111111111111111111111"
                and not e["is_mayhem_mode"]
                and not e["is_cashback_enabled"]
                and e["mint"] not in excluded
                and h % modulus == residue
            ):
                members.add(e["mint"])
        if e["mint"] in members:
            events.append(e)
    end_slot = manifest.get("window", {}).get("end_slot")
    if end_slot is None:
        end_slot = all_events[-1]["slot"] if all_events else 0
    return events, end_slot


def slice_batches(events, start_slot=None, end_slot=None):
    """Group a slot-range slice of the event stream into per-slot batches."""
    out = []
    for e in events:
        if start_slot is not None and e["slot"] < start_slot:
            continue
        if end_slot is not None and e["slot"] > end_slot:
            continue
        if out and out[-1][0] == e["slot"]:
            out[-1][1].append(e)
        else:
            out.append((e["slot"], [e]))
    return out


def simulate(batches, hello, bot, fail_key=None, end_slot=None):
    """Run one replay. bot is a callable (snapshot) -> list of orders; snapshot fields below.

    Returns a dict with netPnl, fills, mints, rejected, failed, maxDrawdown, trips,
    perMint, rejectReasons, finalCash.
    """
    fees = hello["fees"]
    caps = hello["caps"]
    proto_fb = int(fees["protocol_bps_fallback"])
    creator_fb = int(fees["creator_bps_fallback"])
    tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
    failed_bps = int(fees["failed_tx_bps"])
    latency = hello["latency_slots"]
    start_cash = int(hello["capital"]["lamports"])
    max_open = caps["max_open_positions"]
    size_cap_bps = caps["max_order_bps_of_real_reserve"]
    max_orders = caps["max_orders_per_batch"]

    if fail_key is None:
        fail_key = keyed_u64(int(hello["seed"]), PUBLIC_FAIL_KEY)

    curves = {}
    positions = {}  # mint -> [tokens, cost]
    pending = []  # dicts: order, seq, index, decided_slot, fill_slot, reject, decision, failed
    used_ids = set()
    cash = start_cash
    undelivered = []
    seq = 0
    close_counter = 0
    spent_seq = -1
    spent_by_mint = {}
    fills = rejected = failed = 0
    reject_reasons = {}
    filled_mints = set()
    per_mint = {}
    open_pnl = {}
    trips = []
    peak = start_cash
    max_dd = 0.0

    def flow(mint, d):
        per_mint[mint] = per_mint.get(mint, 0) + d
        o = open_pnl.get(mint)
        if o is not None:
            o[0] += d

    def close_trip(mint, slot):
        o = open_pnl.pop(mint, None)
        if o is not None:
            trips.append((mint, o[1], slot, o[0]))

    def fees_for(landing):
        if landing is not None and int(landing["fee_basis_points"]) > 0:
            return (int(landing["fee_basis_points"]), int(landing["creator_fee_basis_points"]))
        return (proto_fb, creator_fb)

    def close_quote(curve, tokens):
        pb, cb = fees_for(curve.last_trade)
        s = offset_reserves(curve)
        q, proceeds = quote_sell(tokens, s, pb, cb)
        if q > s[2]:
            q = s[2]
        raw_q, _ = quote_sell(tokens, s, pb, cb)
        if raw_q > s[2]:
            q = s[2]
        proceeds = q - fee_of(q, pb) - fee_of(q, cb)
        net = proceeds - tx_fee
        return q, proceeds, net, net <= 0

    def equity_now():
        e = cash
        for mint, p in positions.items():
            c = curves.get(mint)
            if c is None:
                continue
            _, _, net, abandon = close_quote(c, p[0])
            if not abandon:
                e += net
        return e

    def push_equity(e):
        nonlocal peak, max_dd
        if e > peak:
            peak = e
        dd = (peak - e) / peak
        if dd > max_dd:
            max_dd = dd

    def is_failed(p):
        return keyed_u64(fail_key, FAILED_TX, p["seq"], p["index"]) % 10_000 < failed_bps

    def fill(p, status, reason, quote, tokens):
        nonlocal rejected, failed, fills
        if status == "rejected":
            rejected += 1
            reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
        elif status == "failed":
            failed += 1
        elif status == "filled":
            fills += 1
            filled_mints.add(p["order"]["mint"])
        undelivered.append({
            "client_id": p["order"]["client_id"],
            "mint": p["order"]["mint"],
            "side": p["order"]["side"],
            "status": status,
            "reason": reason,
            "decided_slot": p["decided_slot"],
            "slot": p["fill_slot"],
            "quote_lamports": str(quote),
            "token_amount": str(tokens),
            "fee_lamports": "0",
            "tx_fee_lamports": "0" if status == "rejected" else str(tx_fee),
            "fee_fallback": False,
        })

    def open_count():
        return sum(1 for p in positions.values() if p[0] > 0)

    def resolve(p):
        nonlocal cash, spent_seq, spent_by_mint
        if p["reject"] is not None:
            return fill(p, "rejected", p["reject"], 0, 0)
        c = curves[p["order"]["mint"]]
        if c.complete:
            return fill(p, "rejected", "token_complete", 0, 0)
        landing = c.last_trade if c.last_trade_slot == p["fill_slot"] else None
        pb, cb = fees_for(landing)
        slip = p["order"]["max_slippage_bps"]
        decision = p["decision"]
        s = offset_reserves(c)
        order = p["order"]
        if order["side"] == "sell":
            pos = positions.get(order["mint"])
            t = order["token_amount"]
            if pos is None or pos[0] < t:
                return fill(p, "rejected", "insufficient_tokens", 0, 0)
            q, proceeds = quote_sell(t, s, pb, cb)
            if q > s[2]:
                return fill(p, "rejected", "max_order_size", 0, 0)
            if proceeds <= 0:
                return fill(p, "rejected", "zero_amount", 0, 0)
            exp_q, exp_proceeds = quote_sell(t, decision, pb, cb)
            if proceeds * BPS < exp_proceeds * (BPS - slip):
                return fill(p, "rejected", "max_slippage", 0, 0)
            if cash < tx_fee:
                return fill(p, "rejected", "insufficient_cash", 0, 0)
            if is_failed(p):
                cash -= tx_fee
                flow(order["mint"], -tx_fee)
                return fill(p, "failed", None, 0, 0)
            cash += proceeds - tx_fee
            flow(order["mint"], proceeds - tx_fee)
            removed = pos[1] if pos[0] == t else tdiv(pos[1] * t, pos[0])
            pos[0] -= t
            pos[1] -= removed
            c.off_q -= q
            c.off_t -= t
            if pos[0] == 0:
                del positions[order["mint"]]
                close_trip(order["mint"], p["fill_slot"])
            return fill(p, "filled", None, proceeds, t)
        # buy
        spend = order["quote_lamports"]
        held = positions.get(order["mint"])
        if (held is None or held[0] == 0) and open_count() >= max_open:
            return fill(p, "rejected", "max_open_positions", 0, 0)
        if spent_seq != p["seq"]:
            spent_seq = p["seq"]
            spent_by_mint = {}
        total = spent_by_mint.get(order["mint"], 0) + spend
        if total * BPS > decision[2] * size_cap_bps:
            return fill(p, "rejected", "max_order_size", 0, 0)
        spent_by_mint[order["mint"]] = total
        q, t, paid = quote_buy_exact_in(spend, s, pb, cb)
        if t == 0:
            return fill(p, "rejected", "zero_amount", 0, 0)
        _, exp_t, _ = quote_buy_exact_in(spend, decision, pb, cb)
        if t * BPS < exp_t * (BPS - slip):
            return fill(p, "rejected", "max_slippage", 0, 0)
        if cash < spend + tx_fee:
            return fill(p, "rejected", "insufficient_cash", 0, 0)
        if is_failed(p):
            cash -= tx_fee
            flow(order["mint"], -tx_fee)
            return fill(p, "failed", None, 0, 0)
        cash -= paid + tx_fee
        opening = held is None or held[0] == 0
        if held is None:
            held = [0, 0]
            positions[order["mint"]] = held
        if opening:
            open_pnl[order["mint"]] = [0, p["fill_slot"]]
        flow(order["mint"], -(paid + tx_fee))
        held[0] += t
        held[1] += paid
        c.off_q += q
        c.off_t += t
        return fill(p, "filled", None, paid, t)

    def force_close(mint, why, slot):
        nonlocal cash, close_counter
        pos = positions.pop(mint)
        c = curves[mint]
        q, proceeds, net, abandon = close_quote(c, pos[0])
        n = close_counter
        close_counter += 1
        kind = "writeoff" if abandon else why
        if not abandon:
            cash += net
            flow(mint, net)
            c.off_q -= q
            c.off_t -= pos[0]
        undelivered.append({
            "client_id": "_%s_%d" % (kind, n),
            "mint": mint,
            "side": "sell",
            "status": "filled",
            "reason": None,
            "decided_slot": slot,
            "slot": slot,
            "quote_lamports": "0" if abandon else str(proceeds),
            "token_amount": str(pos[0]),
            "fee_lamports": "0",
            "tx_fee_lamports": "0" if abandon else str(tx_fee),
            "fee_fallback": False,
        })
        close_trip(mint, slot)

    def account_snapshot():
        pos_list = [
            {"mint": m, "token_amount": str(p[0]), "cost_lamports": str(p[1])}
            for m, p in sorted(positions.items())
        ]
        return {"cash_lamports": str(cash), "positions": pos_list}

    def marks_snapshot():
        want = set(positions.keys())
        for p in pending:
            if p["order"]["mint"] in curves:
                want.add(p["order"]["mint"])
        out = []
        for mint in sorted(want):
            c = curves[mint]
            s = offset_reserves(c)
            out.append({
                "mint": mint,
                "slot": c.state_slot,
                "virtual_token_reserves": str(s[1]),
                "virtual_quote_reserves": str(s[0]),
                "real_token_reserves": str(s[3]),
                "real_quote_reserves": str(s[2]),
            })
        return out

    bot_started = False
    for slot, batch_events in batches:
        while pending and pending[0]["fill_slot"] < slot:
            p = pending.pop(0)
            resolve(p)
        completed = []
        for e in batch_events:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                c = Curve()
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = 0
                c.rt = int(e["real_token_reserves"])
                c.state_slot = slot
                curves[mint] = c
            elif kind == "TradeEvent":
                c = curves.get(mint)
                if c is None:
                    c = Curve()
                    curves[mint] = c
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = int(e["real_quote_reserves"])
                c.rt = int(e["real_token_reserves"])
                c.state_slot = slot
                c.last_trade = e
                c.last_trade_slot = slot
            else:
                c = curves.get(mint)
                if c is None:
                    c = Curve()
                    curves[mint] = c
                c.complete = True
                completed.append(mint)
        for mint in completed:
            if mint in positions:
                force_close(mint, "complete", slot)
        while pending and pending[0]["fill_slot"] == slot:
            resolve(pending.pop(0))
        batch = {
            "seq": seq,
            "slot": slot,
            "events": batch_events,
            "marks": marks_snapshot(),
            "fills": undelivered,
            "account": account_snapshot(),
        }
        undelivered = []
        push_equity(equity_now())
        snapshot = Snapshot(slot, batch, curves, positions, cash, pending, seq, hello)
        if not bot_started:
            bot.on_hello(snapshot)
            bot_started = True
        orders = bot.on_batch(snapshot)
        if orders is None:
            orders = []
        for index, order in enumerate(orders):
            reject = None
            amount = order[3]
            if index >= max_orders:
                reject = "max_orders_per_batch"
            elif order[1] in used_ids:
                reject = "duplicate_client_id"
            elif amount == 0:
                reject = "zero_amount"
            elif order[2] not in curves:
                reject = "not_in_universe"
            used_ids.add(order[1])
            c = curves.get(order[2])
            pending.append({
                "order": {
                    "side": order[0],
                    "client_id": order[1],
                    "mint": order[2],
                    "quote_lamports": order[3] if order[0] == "buy" else 0,
                    "token_amount": order[3] if order[0] == "sell" else 0,
                    "max_slippage_bps": order[4],
                },
                "seq": seq,
                "index": index,
                "decided_slot": slot,
                "fill_slot": slot + latency,
                "reject": reject,
                "decision": offset_reserves(c) if c is not None else None,
            })
        seq += 1
    if end_slot is None:
        end_slot = batches[-1][0] if batches else 0
    while pending:
        p = pending.pop(0)
        if p["fill_slot"] > end_slot:
            fill(p, "rejected", "after_end", 0, 0)
        else:
            resolve(p)
    for mint in sorted(positions.keys()):
        force_close(mint, "flatten", end_slot)
    push_equity(cash)
    return {
        "netPnl": cash - start_cash,
        "fills": fills,
        "mints": len(filled_mints),
        "rejected": rejected,
        "failed": failed,
        "maxDrawdown": max_dd,
        "trips": trips,
        "perMint": per_mint,
        "rejectReasons": reject_reasons,
        "finalCash": cash,
    }


class Snapshot:
    """What the strategy sees for one batch: live engine views (read-only by convention).

    curves: mint -> Curve (raw engine object; use offset_reserves(c) for tradeable reserves).
    positions: mint -> [tokens, cost]. pending: live list of in-flight orders (p['order']).
    cash: int lamports.
    """

    __slots__ = ("slot", "seq", "batch", "curves", "positions", "cash", "pending", "hello",
                 "fills", "events", "marks")

    def __init__(self, slot, batch, curves, positions, cash, pending, seq, hello):
        self.slot = slot
        self.seq = seq
        self.batch = batch
        self.curves = curves
        self.positions = positions
        self.cash = cash
        self.pending = pending
        self.hello = hello
        self.fills = batch["fills"]
        self.events = batch["events"]
        self.marks = batch["marks"]


def pending_counts(snapshot):
    """Per-mint pending order counts and the set of mints with a sell in flight."""
    by_mint = {}
    sells = set()
    for p in snapshot.pending:
        m = p["order"]["mint"]
        by_mint[m] = by_mint.get(m, 0) + 1
        if p["order"]["side"] == "sell":
            sells.add(m)
    return by_mint, sells
