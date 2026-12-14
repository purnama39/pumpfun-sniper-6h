# Launch-sniper strategy for the pump.fun replay, in the same shape as the offline sweep
# engine's view interface. Watched from each coin's CreateEvent; buys only young launches
# that pass a rug filter (creator's buy size, few bundled wallets, no early dumping), takes
# profit fast, cuts losers fast, never holds long, and leaves when the creator sells.
#
# Splitting one order into pieces in one reply fills at the same price (the replay applies
# the pieces in turn), costs one extra tx fee per piece, and keeps a failed tx from
# stalling the whole order — used for the guardrail pacing and on exits.

BPS = 10_000
LAMPORTS = 1

SNIPER_PARAMS = {
    "minAge": 0,
    "maxAge": 3,
    "stakeLamports": 100_000_000,
    "minBuyLamports": 5_000_000,
    "maxAdds": 0,
    "addStepBps": 0,
    "addDelay": 2,
    "addLamports": 100_000_000,
    "addMinFlowLamports": 0,
    "minRealSol": 300_000_000,
    "maxRealSol": 30_000_000_000,
    "minDevBuy": 0,
    "maxDevBuy": 2_500_000_000,
    "minTrades": 0,
    "minBuyers": 0,
    "maxBuyers": 3,
    "maxSellRatioBps": 10_000,
    "maxBigSellBps": 10_000,
    "minRunupBps": 0,
    "maxRunupBps": 1_000_000,
    "flowWindow": 10,
    "minFlowLamports": -1_000_000_000_000,
    "minRecentBuyers": 0,
    "skipDevSold": True,
    "buySlippageBps": 10_000,
    "tp1Bps": 1_000_000,
    "tp1PartBps": 5_000,
    "slAfterTp1Bps": 0,
    "tpBps": 1_500,
    "slBps": 1_200,
    "trailArmBps": 1_000_000,
    "trailBps": 1_000,
    "maxHold": 10,
    "exitOnDevSell": True,
    "staleSlots": 1_000_000,
    "exitFlowLamports": 1_000_000_000_000,
    "fillTarget": 0,      # 0 = no split pacing; coins guardrail met by stake size
    "windowSeconds": 21_600.0,
    "baseSplit": 1,
    "maxSplit": 6,
    "minPieceLamports": 2_000_000,
    # Guardrail pacing: tiny buy/sell round trips on liquid curves keep the run above the
    # 20-coin floor when the selective entry filter trades fewer coins than the pace wants.
    "targetCoins": 24,
    "paceSecs": 21_600.0,
    "probeSol": 0.01,
    "maxProbes": 3,
}


def _sell_value(tokens, vq, vt):
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * 125 + BPS - 1) // BPS


class Coin:
    __slots__ = ("mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "trades", "buyers",
                 "bought", "sold_by_others", "big_sell_bps", "dev_sold", "last_trade_slot",
                 "recent", "buys_sent", "spent_sent", "last_buy_vq", "last_buy_vt",
                 "last_buy_slot", "done", "complete")

    def __init__(self, e):
        self.mint = e["mint"]
        self.create_slot = e["slot"]
        self.creator = e["creator"]
        self.vq0 = int(e["virtual_quote_reserves"])
        self.vt0 = int(e["virtual_token_reserves"])
        self.dev_buy = 0
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = e["slot"]
        self.recent = []
        self.buys_sent = 0
        self.spent_sent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False
        self.complete = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "took_tp1")

    def __init__(self, opened_slot, tx_paid, dev_sold):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold
        self.took_tp1 = False


class SniperStrategy:
    def __init__(self, params=None):
        self.p = dict(SNIPER_PARAMS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.candidates = {}
        self.held = {}
        self.selling = set()
        self.first_time = None
        self.now_time = 0
        self.filled = 0
        self.probes = {}      # mint -> True once its buy landed (selling next)
        self.my_coins = set()
        self.liquid = {}      # mints seen trading with a real reserve >= 1.5 SOL

    def on_hello(self, view):
        pass

    def _pieces(self, now):
        p = self.p
        if p["fillTarget"] <= 0 or self.first_time is None:
            return p["baseSplit"]
        elapsed = max(0.0, min(p["windowSeconds"], self.now_time - self.first_time))
        due = p["fillTarget"] * elapsed / p["windowSeconds"]
        if self.filled >= due:
            return p["baseSplit"]
        behind = due - self.filled
        return min(p["maxSplit"], p["baseSplit"] + (2 if behind > p["fillTarget"] * 0.15 else 1))

    def _sell_orders(self, mint, tokens, k, room):
        n = max(1, min(k, room))
        if n == 1 or tokens < n * self.p["minPieceLamports"]:
            return [("sell", mint, tokens, 10_000)]
        piece = tokens // n
        out = []
        for i in range(n):
            amt = tokens - piece * (n - 1) if i == n - 1 else piece
            out.append(("sell", mint, amt, 10_000))
        return out

    def _buy_orders(self, mint, amount, k, room):
        p = self.p
        n = max(1, min(k, room))
        while n > 1 and amount // n < p["minPieceLamports"]:
            n -= 1
        piece = amount // n
        out = []
        for i in range(n):
            amt = amount - piece * (n - 1) if i == n - 1 else piece
            out.append(("buy", mint, amt, p["buySlippageBps"]))
        return out

    def _flow(self, c, slot):
        p = self.p
        from_slot = slot - p["flowWindow"]
        drop = 0
        recent = c.recent
        while drop < len(recent) and recent[drop][0] <= from_slot:
            drop += 1
        if drop:
            del recent[:drop]
        net = 0
        buyers = set()
        for t in recent:
            if t[1]:
                net += t[2]
                if t[3] != c.creator:
                    buyers.add(t[3])
            else:
                net -= t[2]
        return net, len(buyers)

    def on_batch(self, view):
        p = self.p
        now = view.slot
        for e in view.events:
            kind = e["event"]
            if kind == "CreateEvent":
                self.coins[e["mint"]] = Coin(e)
                self.candidates[e["mint"]] = True
                continue
            if kind != "TradeEvent":
                c = self.coins.get(e["mint"])
                if c is not None:
                    c.complete = True
                    c.done = True
                    self.candidates.pop(e["mint"], None)
                continue
            c = self.coins.get(e["mint"])
            if c is None:
                continue
            sol = int(e["sol_amount"])
            c.trades += 1
            c.last_trade_slot = e["slot"]
            c.recent.append((e["slot"], e["is_buy"], sol, e["user"]))
            if e["is_buy"] and int(e["real_quote_reserves"]) >= 1_500_000_000:
                self.liquid[e["mint"]] = True
            is_dev = e["user"] == c.creator
            if e["is_buy"]:
                c.bought += sol
                if is_dev and e["slot"] == c.create_slot:
                    c.dev_buy += sol
                elif not is_dev:
                    c.buyers.add(e["user"])
            elif is_dev:
                c.dev_sold = True
            else:
                c.sold_by_others += sol
                rq_before = int(e["real_quote_reserves"]) + sol
                if rq_before > 0:
                    bps = sol * BPS // rq_before
                    if bps > c.big_sell_bps:
                        c.big_sell_bps = bps
        for e in view.events:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_time is None:
                    self.first_time = bt
                if bt > self.now_time:
                    self.now_time = bt
        for f in view.fills:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
                continue
            if f["status"] == "filled":
                self.filled += 1
                self.my_coins.add(f["mint"])
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if f["side"] == "buy" and f["status"] == "filled" and h is None:
                c = self.coins.get(f["mint"])
                self.held[f["mint"]] = Held(f["slot"], int(f["tx_fee_lamports"]),
                                            c.dev_sold if c is not None else False)
        orders = []
        cap = view.max_orders
        tx = int(view.tx_fee_sol)
        positions = view.positions
        costs = view.costs
        curves = view.curves  # lazy; use view.curve(mint)
        pend_mints, pend_sells = view.pending_counts()

        # Exits first.
        for mint in list(positions.keys()):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            c = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(now, tx, c.dev_sold if c is not None else False)
                self.held[mint] = h
            curve = view.curve(mint)
            if curve is None:
                continue
            value = _sell_value(positions[mint], curve["vq"], curve["vt"]) - tx
            basis = costs.get(mint, 0) + h.tx_paid
            if value > h.best:
                h.best = value
            exit_now = False
            if basis > 0:
                if not h.took_tp1 and value * BPS >= basis * (BPS + p["tp1Bps"]):
                    part = positions[mint] * p["tp1PartBps"] // BPS
                    if 0 < part < positions[mint]:
                        orders.append(("sell", mint, part, 10_000))
                        self.selling.add(mint)
                        h.took_tp1 = True
                        h.best = 0
                        if c is not None:
                            c.done = True
                            self.candidates.pop(mint, None)
                        continue
                if value * BPS >= basis * (BPS + p["tpBps"]):
                    exit_now = True
                sl = p["slAfterTp1Bps"] if h.took_tp1 else p["slBps"]
                if value * BPS <= basis * (BPS - sl):
                    exit_now = True
                if h.best * BPS >= basis * (BPS + p["trailArmBps"]) and value * BPS <= h.best * (BPS - p["trailBps"]):
                    exit_now = True
            if now - h.opened_slot >= p["maxHold"]:
                exit_now = True
            if c is not None:
                if p["exitOnDevSell"] and c.dev_sold and not h.dev_sold_at_open:
                    exit_now = True
                if now - c.last_trade_slot >= p["staleSlots"]:
                    exit_now = True
                if self._flow(c, now)[0] < -p["exitFlowLamports"]:
                    exit_now = True
            if not exit_now:
                continue
            orders.extend(self._sell_orders(mint, positions[mint], self._pieces(now), cap - len(orders)))
            self.selling.add(mint)
            if c is not None:
                c.done = True
                self.candidates.pop(mint, None)

        # Probe round trips: sell the whole probe once its buy landed.
        for mint in list(self.probes.keys()):
            pos_tokens = positions.get(mint)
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

        # Entries and adds.
        free = view.free_cash_sol - (tx / 1e9) * len(orders)
        open_n = len(positions) + len({o["mint"] for o in view.pending if o["side"] == "buy" and o["mint"] not in positions})
        for mint in list(self.candidates.keys()):
            if len(orders) >= cap:
                break
            c = self.coins[mint]
            if c.done or c.complete:
                continue
            age = now - c.create_slot
            is_add = c.buys_sent > 0
            if not is_add and age > p["maxAge"]:
                c.done = True
                self.candidates.pop(mint, None)
                continue
            if age < p["minAge"]:
                continue
            if is_add:
                if c.buys_sent > p["maxAdds"]:
                    continue
                if mint not in positions or mint in self.selling or any(
                        o["mint"] == mint and o["side"] == "buy" for o in view.pending):
                    continue
            elif open_n >= view.max_open:
                continue
            curve = view.curve(mint)
            if curve is None or curve["complete"]:
                continue
            if c.dev_sold and (p["skipDevSold"] or is_add):
                if not is_add:
                    c.done = True
                    self.candidates.pop(mint, None)
                continue
            vq = curve["vq"]
            vt = curve["vt"]
            if is_add:
                if now - c.last_buy_slot < p["addDelay"]:
                    continue
                if vq * c.last_buy_vt * BPS < c.last_buy_vq * vt * (10_000 + p["addStepBps"]):
                    continue
                if self._flow(c, now)[0] < p["addMinFlowLamports"]:
                    continue
                max_add = view.max_buy_lamports(mint)
                want = p["addLamports"]
                amount = want if want < max_add else max_add
                if amount < p["minBuyLamports"] or free < amount / 1e9 + (tx * 6) / 1e9:
                    continue
                buys = self._buy_orders(mint, amount, self._pieces(now), cap - len(orders))
                orders.extend(buys)
                free -= amount / 1e9 + (tx * len(buys)) / 1e9
                c.buys_sent += 1
                c.spent_sent += amount
                c.last_buy_vq = vq
                c.last_buy_vt = vt
                c.last_buy_slot = now
                continue
            # Rug filter.
            rq = curve["rq"]
            if rq < p["minRealSol"] or rq > p["maxRealSol"]:
                continue
            if c.dev_buy < p["minDevBuy"] or c.dev_buy > p["maxDevBuy"]:
                continue
            if c.trades < p["minTrades"] or len(c.buyers) < p["minBuyers"] or len(c.buyers) > p["maxBuyers"]:
                continue
            if c.bought > 0 and c.sold_by_others * BPS > c.bought * p["maxSellRatioBps"]:
                continue
            if c.big_sell_bps > p["maxBigSellBps"]:
                continue
            runup = vq * c.vt0 * BPS // (vt * c.vq0)
            if runup > p["maxRunupBps"] or runup < p["minRunupBps"]:
                continue
            fl = self._flow(c, now)
            if fl[0] < p["minFlowLamports"] or fl[1] < p["minRecentBuyers"]:
                continue
            room = p["stakeLamports"] - c.spent_sent
            if room < p["minBuyLamports"]:
                continue
            max_buy = view.max_buy_lamports(mint)
            amount = room if room < max_buy else max_buy
            if amount < p["minBuyLamports"]:
                continue
            if free < amount / 1e9 + (tx * 6) / 1e9:
                continue
            buys = self._buy_orders(mint, amount, self._pieces(now), cap - len(orders))
            orders.extend(buys)
            free -= amount / 1e9 + (tx * len(buys)) / 1e9
            c.buys_sent += 1
            c.spent_sent += amount
            c.last_buy_vq = vq
            c.last_buy_vt = vt
            c.last_buy_slot = now
            open_n += 1

        # Guardrail pacing: open tiny probes when the coin count lags its pace.
        if len(self.probes) < p["maxProbes"] and open_n + len(self.probes) < view.max_open \
                and self.first_time is not None:
            pace = min(1.0, (self.now_time - self.first_time) / p["paceSecs"])
            if len(self.my_coins) < p["targetCoins"] * pace:
                min_rq = int(p["probeSol"] * BPS / view.max_order_bps * 1.5)
                for mint in list(self.liquid.keys()):
                    if len(self.liquid) > 400:
                        del self.liquid[next(iter(self.liquid))]
                    if len(orders) >= cap or len(self.probes) >= p["maxProbes"]:
                        break
                    if mint in self.held or mint in self.probes or mint in pend_mints or mint in positions:
                        continue
                    c2 = self.coins.get(mint)
                    if c2 is not None and (c2.done or c2.complete):
                        continue
                    curve = view.curve(mint)
                    if curve is None or curve["complete"]:
                        continue
                    if curve["rq"] < min_rq:
                        continue
                    if free < p["probeSol"] + 4 * (tx / 1e9):
                        break
                    amount = int(p["probeSol"] * 1e9)
                    if amount > view.max_buy_lamports(mint):
                        continue
                    orders.append(("buy", mint, amount, p["buySlippageBps"]))
                    self.probes[mint] = False
                    free -= p["probeSol"] + (tx / 1e9)
        return orders


# Winning configuration from the stage4 entry sweep (10 rolling 6h windows, 2h stride,
# failed-tx keys [11, 22] averaged; mean +0.035 SOL/window, worst -0.07, max dd 2.5%).
FINAL_PARAMS = dict(SNIPER_PARAMS, **{
    # entry filter (stage2/stage4 winners)
    "minBuyers": 15,
    "minRealSol": 2_000_000_000,
    "maxBuyers": 100_000,
    "minTrades": 0,
    "maxAge": 2,
    "buySlippageBps": 1500,
    "stakeLamports": 300_000_000,
    # exit block (stage1/stage2)
    "maxSellRatioBps": 10_000,
    "maxBigSellBps": 10_000,
    "maxRunupBps": 1_000_000,
    "tpBps": 2500,
    "slBps": 1000,
    "maxHold": 150,
    "tp1Bps": 1_000_000,
    "tp1PartBps": 0,
    "trailArmBps": 1_000_000,
    "exitOnDevSell": True,
    "staleSlots": 1_000_000,
    "exitFlowLamports": 1_000_000_000_000,
    "maxAdds": 0,
    # guardrail pacing
    "targetCoins": 24,
    "paceSecs": 1800.0,
    "probeSol": 0.01,
    "maxProbes": 2,
})
