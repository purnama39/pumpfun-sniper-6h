# Strategy core for the pump.fun replay competition, shared by the graded bot (main.py)
# and the offline sweep harness (tools/).
#
# Idea: momentum entries on pump.fun bonding curves with pyramiding into strength and
# tight, layered exits. A curve becomes a buy when it is mature, shows accelerating net
# buy flow over a short window from several distinct wallets, and its price sits near the
# window high without having already run too far. First buy is small; adds go in only
# while the price steps up and cash still flows in. Exits: stop loss, trailing stop from
# the position's best close value, or a time limit. Tiny probe round trips keep the run
# above the guardrails (20 coins round-tripped with >=0.01 SOL buys) when real signals
# are slow. A exposure cap guards drawdown.
#
# Deterministic by construction: no clock, no randomness, insertion-ordered dicts fed by
# the batch stream.

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125  # protocol 95 bps + creator 30 bps, rounded generously


DEFAULT_PARAMS = {
    "window": 30,
    "minNetSol": 1.0,
    "minBuys": 3,
    "minBuyers": 5,
    "minPriceUp": 0.05,
    "maxPriceUp": 1.5,
    "accel": 1.0,
    "nearHigh": 0.95,
    "maxBuyerShare": 1.0,
    "minRqSol": 2.0,
    "maxRqSol": 60.0,
    "minAge": 500,
    "stakeSol": 2.0,
    "minBuySol": 0.01,
    "buySlipBps": 1500,
    "stopLoss": 0.2,
    "trail": 0.3,
    "trailArm": 0.05,
    "fadeWindow": 15,
    "fadeNetSol": 1000.0,
    "bigSellSol": 1000.0,
    "maxHold": 1500,
    "holdIfUp": 1000.0,
    "cooldown": 150,
    "maxEntries": 2,
    "initialSol": 0.05,
    "addSol": 0.2,
    "addStep": 0.0,
    "addIfUp": -1.0,
    "addNetSol": 0.0,
    "maxMain": 5,
    "targetCoins": 25,
    "targetFills": 240,
    "paceSecs": 14400.0,
    "probeSol": 0.01,
    "maxProbes": 1,
    "maxExposureSol": 6.0,
}


class Tape:
    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None
        self.trades = []  # (slot, buy, sol, user, price)
        self.entries = 0
        self.last_exit = -10**18


class Held:
    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled", "last_add_price", "last_value")

    def __init__(self, opened, price):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = 0.0
        self.exiting = False
        self.filled = False
        self.last_add_price = price
        self.last_value = 0.0


class Probe:
    __slots__ = ("selling",)

    def __init__(self):
        self.selling = False


def entry_signal(tape, now, rq_sol, p):
    """Momentum entry test on a curve's tape; returns True/False."""
    if rq_sol < p["minRqSol"] or rq_sol > p["maxRqSol"]:
        return False
    if tape.created is None or now - tape.created < p["minAge"]:
        return False
    from_slot = now - p["window"]
    mid = now - p["window"] / 2
    buy_sol = sell_sol = 0.0
    buys = 0
    net_old = net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    by_user = {}
    for tr in tape.trades:
        slot, is_buy, sol, user, price = tr
        if slot <= from_slot:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < p["minBuys"] or len(by_user) < p["minBuyers"]:
        return False
    if buy_sol - sell_sol < p["minNetSol"]:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1
    if up < p["minPriceUp"] or up > p["maxPriceUp"]:
        return False
    if last < high * p["nearHigh"]:
        return False
    if net_new <= 0 or net_new < p["accel"] * net_old:
        return False
    top = max(by_user.values()) if by_user else 0.0
    if top > p["maxBuyerShare"] * buy_sol:
        return False
    return True


def flow(tape, now, w):
    net = 0.0
    for tr in reversed(tape.trades):
        if tr[0] <= now - w:
            break
        net += tr[2] if tr[1] else -tr[2]
    return net


class Strategy:
    def __init__(self, params=None):
        self.p = dict(DEFAULT_PARAMS)
        if params:
            self.p.update(params)
        p = self.p
        self.keep = max(p["window"], p["fadeWindow"]) + 5
        self.tapes = {}
        self.held = {}
        self.probes = {}
        self.my_fills = 0
        self.my_coins = set()
        self.first_time = None
        self.last_time = None

    def tape_of(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def on_hello(self, view):
        pass

    def on_batch(self, view):
        p = self.p
        now = view.slot
        cap = view.max_orders
        tx = view.tx_fee_sol
        big_sell = set()
        traded = []
        for f in view.fills:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(f["mint"])
        for e in view.events:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                self.tape_of(mint).created = e["slot"]
            elif kind == "TradeEvent":
                t = self.tape_of(mint)
                sol = int(e["sol_amount"]) / LAMPORTS
                price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
                t.trades.append((e["slot"], e["is_buy"], sol, e["user"], price))
                traded.append(mint)
                if not e["is_buy"] and sol >= p["bigSellSol"]:
                    big_sell.add(mint)
        for mint in dict.fromkeys(traded):
            t = self.tapes.get(mint)
            if t is None:
                continue
            cut = 0
            trades = t.trades
            n = len(trades)
            while cut < n and trades[cut][0] <= now - self.keep:
                cut += 1
            if cut:
                del trades[:cut]

        pend_mints, pend_sells = view.pending_counts()
        orders = []

        # Exits first.
        for mint in list(self.held.keys()):
            h = self.held[mint]
            pos_tokens = view.positions.get(mint)
            curve = view.curve(mint)
            if pos_tokens is None:
                if mint not in pend_mints:
                    del self.held[mint]
                    t = self.tape_of(mint)
                    if h.filled:
                        t.last_exit = now
                    else:
                        t.entries -= 1
                continue
            h.filled = True
            if curve is None or curve["complete"]:
                continue
            tokens = pos_tokens
            vq, vt = curve["vq"], curve["vt"]
            rq_sol = curve["rq"] / LAMPORTS
            value = (tokens * vq / (vt + tokens) / LAMPORTS) * (1 - CURVE_FEE) - tx
            cost = view.costs.get(mint, 0) / LAMPORTS
            if value > h.peak_value:
                h.peak_value = value
            h.last_value = value
            exit_now = h.exiting
            riding = rq_sol >= 1000.0
            if not exit_now and value < cost * (1 - p["stopLoss"]):
                exit_now = True
            if not exit_now and h.peak_value >= cost * (1 + p["trailArm"]) and value < h.peak_value * (1 - p["trail"]):
                exit_now = True
            if not exit_now and flow(self.tape_of(mint), now, p["fadeWindow"]) < -p["fadeNetSol"]:
                exit_now = True
            if not exit_now and mint in big_sell:
                exit_now = True
            if not exit_now and now - h.opened > p["maxHold"] and value < cost * (1 + p["holdIfUp"]):
                exit_now = True
            if not exit_now:
                continue
            h.exiting = True
            if mint in pend_mints and mint in pend_sells:
                continue
            if len(orders) >= cap:
                break
            orders.append(("sell", mint, tokens, 10_000))

        # Probe round trips: sell the whole probe once its buy landed.
        for mint in list(self.probes.keys()):
            pr = self.probes[mint]
            pos_tokens = view.positions.get(mint)
            curve = view.curve(mint)
            if pos_tokens is None:
                if mint not in pend_mints:
                    del self.probes[mint]
                continue
            if curve is None or curve["complete"] or mint in pend_mints:
                continue
            if len(orders) >= cap:
                break
            orders.append(("sell", mint, pos_tokens, 10_000))
            pr.selling = True

        # Entries and adds.
        free = view.free_cash_sol
        slots_left = view.max_open - len(view.positions) - len(
            {o["mint"] for o in view.pending if o["side"] == "buy" and o["mint"] not in view.positions})
        main_left = p["maxMain"] - len(self.held)
        exposure = 0.0
        for mint, h in self.held.items():
            exposure += max(h.invested, view.costs.get(mint, 0) / LAMPORTS)
        for mint in dict.fromkeys(traded):
            if len(orders) >= cap:
                break
            curve = view.curve(mint)
            if curve is None or curve["complete"]:
                continue
            if mint in pend_mints or mint in self.probes:
                continue
            t = self.tape_of(mint)
            h = self.held.get(mint)
            price = curve["vq"] / curve["vt"]
            rq_sol = curve["rq"] / LAMPORTS
            if h is None:
                if slots_left <= 0 or main_left <= 0:
                    continue
                if t.entries >= p["maxEntries"] or now - t.last_exit < p["cooldown"]:
                    continue
                if not entry_signal(t, now, rq_sol, p):
                    continue
                want = min(p["initialSol"], p["stakeSol"])
            else:
                if h.exiting or not h.filled or h.invested >= p["stakeSol"] - p["minBuySol"]:
                    continue
                pos_cost = view.costs.get(mint, 0) / LAMPORTS
                if price < h.last_add_price * (1 + p["addStep"]):
                    continue
                if h.last_value < pos_cost * (1 + p["addIfUp"]) and p["addIfUp"] > -900:
                    continue
                if flow(t, now, p["window"]) < p["addNetSol"]:
                    continue
                if rq_sol > p["maxRqSol"]:
                    continue
                want = min(p["addSol"], p["stakeSol"] - h.invested)
            cap_sol = view.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, want, p["maxExposureSol"] - exposure)
            if amount > free - tx:
                amount = free - tx
            if amount < p["minBuySol"]:
                continue
            lamports = int(amount * LAMPORTS)
            orders.append(("buy", mint, lamports, p["buySlipBps"]))
            free -= amount + tx
            exposure += amount
            if h is None:
                self.held[mint] = Held(now, price)
                t.entries += 1
                slots_left -= 1
                main_left -= 1
            else:
                h.invested += amount
                h.last_add_price = price

        # Guardrail pacing: open probes when fills or coins lag the pace.
        if len(self.probes) < p["maxProbes"] and slots_left > 0 and self.first_time is not None and self.last_time is not None:
            pace = min(1.0, (self.last_time - self.first_time) / p["paceSecs"])
            need_coins = len(self.my_coins) < -(-int(p["targetCoins"] * pace) // 1)
            need_fills = self.my_fills < -(-int(p["targetFills"] * pace) // 1)
            if need_coins or need_fills:
                min_rq = (p["probeSol"] * 10_000) / view.max_order_bps
                for mint in dict.fromkeys(traded):
                    if len(orders) >= cap or len(self.probes) >= p["maxProbes"]:
                        break
                    if mint in self.held or mint in self.probes or mint in pend_mints or mint in view.positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = view.curve(mint)
                    if curve is None or curve["complete"]:
                        continue
                    if curve["rq"] / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < p["probeSol"] + 2 * tx:
                        break
                    orders.append(("buy", mint, int(p["probeSol"] * LAMPORTS), p["buySlipBps"]))
                    self.probes[mint] = Probe()
                    free -= p["probeSol"] + tx
        return orders
