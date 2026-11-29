"""Ridge Runner: a cbBTC 1-minute-bar scalping bot for the BTC scalp race.

Strategy (paper $1,000, long only, one symbol: CBBTC on 1-minute bars):
  * CORE trend leg: when the 120-bar log return reaches +60 bps, buy all
    available cash. Exit everything when the 120-bar return falls to -20 bps.
    Scale out a third at +50 bps and half of the rest at +100 bps versus the
    core average cost, and add $300 more at +40 bps when cash allows.
  * SCALP overlay (four $100 legs, each tracked as its own lot):
      - MR: buy $100 when the close dips >= 8 bps under the 10-bar EMA;
        exit at +18 / -12 bps from the leg entry.
      - MR20: buy $100 on a deep dip, >= 20 bps under the 10-bar EMA;
        exit at +30 / -25 bps.
      - U2D: buy $100 on the first up bar after two down bars;
        exit at +25 / -20 bps.
      - BURST: buy $100 when the 5-bar return reaches +15 bps; exit on a
        15 bps trailing drawdown from the leg peak, a -20 bps stop, or when
        the 5-bar return turns non-positive.
    The overlay legs pause while the 120-bar return is below -60 bps
    (strong downtrend: bounces fail there and the legs bleed).

Costs per round trip are about 15 bps at $100 size (4 bps fee + 2 bps
slippage + pool impact each way), so every leg needs a real move to pay.
The core leg is the profit engine (it rides multi-hour trends); the scalp
legs exist to clear the 20-trade guardrail at the smallest possible cost.

Wire protocol: agent-fun/bars-replay/v1, newline-delimited JSON on stdin
and stdout. One reply per batch, echoing its seq. All money is integer
quote units (1 USDC = 1,000,000 units); prices are integers at the
symbol's price_scale. Indicators use the same float EMA / log-return math
the strategy was backtested with. No clock, no environment, no files, no
randomness: the same bars always produce the same orders.
"""

import json
import math
import sys

# --- tunables (bps unless noted) -------------------------------------------
CORE_ENTER_BPS = 60       # 120-bar return to go long with the core leg
CORE_EXIT_BPS = -20       # 120-bar return to flatten the core leg
CORE_TP1_BPS = 50         # sell a third of the core at this gain vs avg cost
CORE_TP2_BPS = 100        # sell half of the rest at this gain vs avg cost
CORE_ADD_BPS = 40         # add $300 to the core at this gain vs avg cost
CORE_ADD_NOTIONAL = 300_000_000
CORE_BASE_NOTIONAL = 1_000_000_000   # up to $1,000, all cash on hand
LOT_NOTIONAL = 100_000_000           # $100 scalp legs (the minimum size)
DOWNTREND_BLOCK_BPS = -60  # pause scalp legs while 120-bar return is below this
MR_DIP_BPS = 8
MR_TP_BPS = 18
MR_SL_BPS = -12
MR20_DIP_BPS = 20
MR20_TP_BPS = 30
MR20_SL_BPS = -25
U2D_TP_BPS = 25
U2D_SL_BPS = -20
BURST_ENTER_BPS = 15      # 5-bar return to buy the burst leg
BURST_TRAIL_BPS = 15      # trailing drawdown from the leg peak to exit
BURST_SL_BPS = -20
MAX_SLIPPAGE_BPS = 100    # 1%: fills that far from the latest close are rejected


class Bot:
    def __init__(self, hello):
        self.hello = hello
        symbol = hello["symbols"][0]
        self.symbol = symbol["symbol"]
        self.price_scale = int(symbol["price_scale"])
        self.qty_scale = int(symbol["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.cash = int(hello["capital"]["quote_units"])
        caps = hello["caps"]
        self.max_orders = int(caps["max_orders_per_bar"])
        self.max_weight_bps = int(caps["max_weight_bps"])
        self.max_positions = int(caps["max_open_positions"])
        fees = hello["fees"]
        self.fee_bps = int(fees["fee_bps"])
        self.min_notional = int(fees["min_notional_quote_units"])
        # Scalp legs are $100, but never below the harness minimum: if the
        # minimum were higher, $100 buys would be rejected outright.
        self.lot_notional = max(LOT_NOTIONAL, self.min_notional)
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.seq = -1
        self.closes = []          # int closes, price_scale units
        self.ema10 = None        # float EMAs, seeded on the first close
        self.ema120 = None
        # lots[owner] = list of [qty, cost_quote_units]; pending maps
        # client_id -> owner for orders awaiting their fill report.
        self.lots = {}
        self.pending = {}
        self.next_id = 1
        # per-leg state
        self.core_sold1 = False
        self.core_sold2 = False
        self.core_added = False
        self.leg_entry = {}       # owner -> entry close (price_scale units)
        self.leg_peak = {}        # owner -> highest close since entry

    # --- helpers -----------------------------------------------------------
    def value_of(self, qty, price):
        return qty * price * 10 ** self.quote_scale // 10 ** (
            self.qty_scale + self.price_scale
        )

    def total_qty(self):
        return sum(q for lots in self.lots.values() for q, _ in lots)

    def owner_qty(self, owner):
        return sum(q for q, _ in self.lots.get(owner, []))

    def owner_cost(self, owner):
        return sum(c for _, c in self.lots.get(owner, []))

    def owner_avg_price(self, owner):
        qty = self.owner_qty(owner)
        if not qty:
            return 0
        cost = self.owner_cost(owner)
        return cost * 10 ** (self.qty_scale + self.price_scale) // (
            qty * 10 ** self.quote_scale
        )

    def equity(self):
        price = self.closes[-1] if self.closes else 0
        return self.cash + self.value_of(self.total_qty(), price)

    def weight_room(self):
        """Most a buy may spend under the max-weight cap."""
        price = self.closes[-1] if self.closes else 0
        room = (
            self.max_weight_bps * self.equity() // 10000
            - self.value_of(self.total_qty(), price)
        )
        return room if room > 0 else 0

    def new_client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def log_return_bps(self, n):
        """Log return over the last n bars, in bps (None when too short)."""
        if len(self.closes) <= n:
            return None
        return math.log(self.closes[-1] / self.closes[-1 - n]) * 10000.0

    # --- fills --------------------------------------------------------------
    def apply_fills(self, fills):
        for fill in fills:
            if fill.get("status") != "filled":
                self.pending.pop(fill.get("client_id", ""), None)
                continue
            owner = self.pending.pop(fill.get("client_id", ""), None)
            if owner is None:
                # A fill we did not order, e.g. the harness's end-of-run
                # _flatten_ closes: the position is gone, so drop every lot.
                if str(fill.get("client_id", "")).startswith("_flatten_"):
                    self.lots = {}
                continue
            qty = int(fill["qty"])
            cost = int(fill["notional_quote_units"]) + int(
                fill["fee_quote_units"]
            )
            if fill["side"] == "buy":
                self.lots.setdefault(owner, []).append([qty, cost])
            else:
                # Remove the filled qty from the owner's lots first; a sell
                # may have been topped up from other lots (see sell()), so
                # spill the remainder across the other owners, oldest first.
                remaining = qty
                owners = [owner] + [
                    o for o in self.lots if o != owner
                ]
                for own in owners:
                    lots = self.lots.get(own, [])
                    while remaining > 0 and lots:
                        take = min(remaining, lots[0][0])
                        lots[0][1] = lots[0][1] * (lots[0][0] - take) // lots[0][0]
                        lots[0][0] -= take
                        if lots[0][0] == 0:
                            lots.pop(0)
                        remaining -= take
                    if remaining == 0:
                        break

    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        mine = positions.get(self.symbol, (0, 0))
        if self.total_qty() != mine[0]:
            # Ledger drifted from the authoritative account: rebuild as one
            # lot under the core leg (the only leg that can hold size).
            self.lots = {}
            if mine[0] > 0:
                self.lots["core"] = [[mine[0], mine[1]]]

    # --- strategy -----------------------------------------------------------
    def decide(self):
        price = self.closes[-1]
        orders = []
        # Shadow books for this batch only. Orders in one reply are applied
        # in order, so a later order must see the earlier ones: cash_left
        # falls as buys are issued (a second buy sized on the stale cash
        # would breach the weight cap), and shadow_qty falls as sells are
        # issued (a sell topped up from another owner's lot shrinks that
        # lot for any sell later in the same reply).
        cash_left = self.cash
        shadow_qty = {
            owner: self.owner_qty(owner) for owner in self.lots
        }

        def buy(notional, owner):
            nonlocal cash_left
            pos_val = self.value_of(sum(shadow_qty.values()), price)
            # A buy of notional n also pays fee = n*fee_bps//10000, so the
            # cash needed is n + fee. The largest affordable n is
            # cash*10000//(10000+fee_bps); sizing n to cash_left itself
            # would make every all-cash buy fail the cash check.
            affordable = cash_left * 10000 // (10000 + self.fee_bps)
            fee_est = min(notional, cash_left) * self.fee_bps // 10000
            room = (
                self.max_weight_bps * (cash_left + pos_val - fee_est)
                // 10000
                - pos_val
            )
            n = min(notional, affordable, room)
            if n >= max(self.min_notional, 1):
                cid = self.new_client_id()
                self.pending[cid] = owner
                orders.append(
                    {
                        "side": "buy",
                        "client_id": cid,
                        "symbol": self.symbol,
                        "notional_quote_units": str(n),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                cash_left -= n + n * self.fee_bps // 10000

        def sell(qty, owner):
            if qty <= 0:
                return
            qty = min(qty, shadow_qty.get(owner, 0))
            if qty <= 0:
                return
            # A sell must be worth at least min_notional at the latest close
            # unless it empties the whole position. A $100 scalp lot exiting
            # at a small loss is worth slightly less than $100, so top the
            # order up from other owners' shadow lots when the position is
            # bigger than it. The fill happens at the NEXT bar's open, which
            # can sit a few bps below this close, so top up whenever the lot
            # is within a $2 buffer of the minimum, not only when it is
            # already below it.
            if self.value_of(qty, price) < self.min_notional + 2_000_000:
                total_avail = sum(shadow_qty.values())
                if total_avail > qty:
                    short = self.min_notional + 2_000_000 - self.value_of(
                        qty, price
                    )
                    # value = qty * price * 10**quote_scale / 10**(qty_scale
                    # + price_scale), so the qty that adds `short` of value
                    # is short * 10**(qty_scale + price_scale - quote_scale)
                    # / price.
                    extra = -(
                        -short
                        * 10
                        ** (
                            self.qty_scale
                            + self.price_scale
                            - self.quote_scale
                        )
                        // price
                    )
                    qty += min(extra, total_avail - qty)
            # Reserve the sold qty from the shadow books, owner first, so a
            # later sell in this reply cannot sell the same units twice.
            remaining = qty
            for own in [owner] + [o for o in shadow_qty if o != owner]:
                take = min(remaining, shadow_qty.get(own, 0))
                shadow_qty[own] = shadow_qty.get(own, 0) - take
                remaining -= take
                if remaining == 0:
                    break
            cid = self.new_client_id()
            self.pending[cid] = owner
            orders.append(
                {
                    "side": "sell",
                    "client_id": cid,
                    "symbol": self.symbol,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )

        def finish():
            # A sell that empties the current position is only valid if no
            # buy in the same reply refills the position first (fills are
            # processed in order, so the sell would no longer empty it and
            # would be rejected below the minimum). Hold such sells for one
            # bar; the leg re-fires next batch once the buy has filled.
            if any(o["side"] == "buy" for o in orders):
                kept = []
                for o in orders:
                    if (
                        o["side"] == "sell"
                        and self.value_of(int(o["qty"]), price)
                        < self.min_notional + 2_000_000
                    ):
                        self.pending.pop(o["client_id"], None)
                        continue
                    kept.append(o)
                return kept[: self.max_orders]
            return orders[: self.max_orders]

        r120 = self.log_return_bps(120)

        # ---- core trend leg ----
        core_qty = self.owner_qty("core")
        if r120 is not None:
            if core_qty == 0 and r120 >= CORE_ENTER_BPS:
                buy(CORE_BASE_NOTIONAL, "core")
                self.core_sold1 = False
                self.core_sold2 = False
                self.core_added = False
                self.leg_entry["core"] = price
            elif core_qty > 0:
                avg = self.owner_avg_price("core")
                chg = (price - avg) * 10000 // avg if avg else 0
                if r120 <= CORE_EXIT_BPS:
                    sell(core_qty, "core")
                elif chg >= CORE_TP2_BPS and not self.core_sold2:
                    sell(core_qty // 2, "core")
                    self.core_sold2 = True
                elif chg >= CORE_TP1_BPS and not self.core_sold1:
                    sell(core_qty // 3, "core")
                    self.core_sold1 = True
                elif (
                    chg >= CORE_ADD_BPS
                    and not self.core_added
                    and self.cash >= CORE_ADD_NOTIONAL
                ):
                    buy(CORE_ADD_NOTIONAL, "core")
                    self.core_added = True

        # ---- scalp legs (paused in a strong downtrend) ----
        if r120 is not None and r120 < DOWNTREND_BLOCK_BPS:
            return finish()

        # MR: dip under the 10-bar EMA
        mr_qty = self.owner_qty("mr")
        if mr_qty == 0:
            dip = (self.ema10 - price) * 10000 // int(self.ema10)
            if dip >= MR_DIP_BPS and self.cash >= self.lot_notional:
                buy(self.lot_notional, "mr")
                self.leg_entry["mr"] = price
        else:
            entry = self.leg_entry.get("mr", price)
            chg = (price - entry) * 10000 // entry if entry else 0
            if chg >= MR_TP_BPS or chg <= MR_SL_BPS:
                sell(mr_qty, "mr")

        # MR20: deep dip under the 10-bar EMA
        mr20_qty = self.owner_qty("mr20")
        if mr20_qty == 0:
            dip = (self.ema10 - price) * 10000 // int(self.ema10)
            if dip >= MR20_DIP_BPS and self.cash >= self.lot_notional:
                buy(self.lot_notional, "mr20")
                self.leg_entry["mr20"] = price
        else:
            entry = self.leg_entry.get("mr20", price)
            chg = (price - entry) * 10000 // entry if entry else 0
            if chg >= MR20_TP_BPS or chg <= MR20_SL_BPS:
                sell(mr20_qty, "mr20")

        # U2D: first up bar after two down bars
        u2d_qty = self.owner_qty("u2d")
        if u2d_qty == 0:
            if (
                len(self.closes) >= 3
                and self.closes[-1] > self.closes[-2]
                and self.closes[-2] < self.closes[-3]
                and self.cash >= self.lot_notional
            ):
                buy(self.lot_notional, "u2d")
                self.leg_entry["u2d"] = price
        else:
            entry = self.leg_entry.get("u2d", price)
            chg = (price - entry) * 10000 // entry if entry else 0
            if chg >= U2D_TP_BPS or chg <= U2D_SL_BPS:
                sell(u2d_qty, "u2d")

        # BURST: 5-bar momentum with a trailing exit
        bu_qty = self.owner_qty("bu")
        r5 = self.log_return_bps(5)
        if bu_qty == 0:
            if (
                r5 is not None
                and r5 >= BURST_ENTER_BPS
                and self.cash >= self.lot_notional
            ):
                buy(self.lot_notional, "bu")
                self.leg_entry["bu"] = price
                self.leg_peak["bu"] = price
        else:
            entry = self.leg_entry.get("bu", price)
            peak = self.leg_peak.get("bu", price)
            if price > peak:
                self.leg_peak["bu"] = price
                peak = price
            chg = (price - entry) * 10000 // entry if entry else 0
            trail = (peak - price) * 10000 // peak if peak else 0
            if (
                trail >= BURST_TRAIL_BPS
                or chg <= BURST_SL_BPS
                or (r5 is not None and r5 <= 0)
            ):
                sell(bu_qty, "bu")

        return finish()

    # --- wire ---------------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            if bar["symbol"] != self.symbol:
                continue
            close = int(bar["c"])
            self.closes.append(close)
            if self.ema10 is None:
                self.ema10 = float(close)
                self.ema120 = float(close)
            else:
                self.ema10 += (close - self.ema10) * 2.0 / 11.0
                self.ema120 += (close - self.ema120) * 2.0 / 121.0
        self.apply_fills(batch.get("fills", []))
        self.apply_account(batch["account"])
        if not self.closes:
            return []
        if self.seq < self.warmup_bars:
            return []
        return self.decide()


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                sys.stderr.write("unknown protocol\n")
                return 1
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                sys.stderr.write("batch before hello\n")
                return 1
            orders = bot.on_batch(msg)
            out.write(
                json.dumps(
                    {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            return 0
        else:
            sys.stderr.write("unknown message type\n")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
