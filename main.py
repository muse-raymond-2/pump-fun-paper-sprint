"""Pump.fun 6h paper sprint bot (agent-fun/replay/v2, Python 3.13, stdlib only).

Strategy: launch sniper with a rug filter, fast exits, and pyramiding.
- Every coin is watched from its CreateEvent. A buy is decided only in the
  coin's first slots, while it is still near its creation price: the creator
  must have real skin in the game (>= 0.8 SOL of own buys) but not a
  whale-sized stack, must not have sold, only a handful of other wallets may
  have bought in yet (a launch bundled by many wallets is a dump waiting to
  happen), other sellers must be small next to the buyers, and the curve
  must already hold enough real SOL for a meaningful (>= 0.01 SOL) buy
  under the 1%-of-reserves size cap.
- One fixed 0.10 SOL stake per coin, never averaged down; winners get up to
  two adds while they keep rising and the size cap allows a chunky add, so
  the fixed per-order tx fee shrinks as a share of the trade.
- Exits are fast: take profit at +50% (the fill lands two slots after the
  decision, so a still-vertical coin fills higher), trail the peak once up
  20% (sell 10% below the peak), stop out at -12%, leave at once if the
  creator sells, dump a stalled coin, never hold past the max hold. The
  replay flattens what is left at the end. No partial sales: in this
  universe a coin that reaches the take-profit band is usually still
  running, and banking half early forfeits the move.
- Guardrail first: at least 20 coins must complete a >= 0.01 SOL round
  trip, so the buy filter relaxes in stages as the window runs on with too
  few round trips finished (wider run-up band, lower creator-skin bar).

Determinism: no clock, no randomness, no environment reads, no network.
All price comparisons are exact integer cross-multiplication on reserve
pairs, so the two graded executions agree byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -----------------------------------------------------------------
STAKE_LAMPORTS = 100_000_000           # 0.10 SOL per coin
MIN_BUY_LAMPORTS = 10_000_000          # smallest buy worth the tx fee / round trip
ROUND_TRIP_MIN_LAMPORTS = 10_000_000   # guardrail: a round trip needs >= 0.01 SOL

# --- launch filter ----------------------------------------------------------
MAX_AGE_SLOTS = 8                      # buy only this young (slots since create)
MIN_DEV_BUY_LAMPORTS = 800_000_000     # creator's own buys, at least this
MAX_DEV_BUY_LAMPORTS = 2_500_000_000   # creator's own buys, at most this
MAX_BUYERS = 3                         # distinct non-creator buyers before entry, at most
MAX_SELL_RATIO_NUM = 50                # others' sells / others' buys, at most 50%
MAX_SELL_RATIO_DEN = 100
MAX_RUNUP_NUM = 108                    # price now / creation price, at most 1.08x
MAX_RUNUP_DEN = 100
BUY_SLIPPAGE_BPS = 10_000              # wide open: a launch buy must fill

# --- adds (pyramid winners while the size cap allows a chunky add) --------
ADD_MAX_AGE_SLOTS = 120                # adds only while the coin is this young
ADD_MIN_PRICE_NUM = 105                # add only at >= 1.05x the blended entry
ADD_MIN_PRICE_DEN = 100
ADD_STAKE_LAMPORTS = 100_000_000       # 0.10 SOL per add
ADD_MAX_PER_COIN = 2
ADD_MAX_TOTAL_LAMPORTS = 300_000_000   # at most 0.30 SOL spent per coin
ADD_MIN_CAP_LAMPORTS = 50_000_000      # only add when the cap allows >= 0.05 SOL

# --- exits ------------------------------------------------------------------
TP_NUM = 150                           # take profit at 1.50x the entry price
TP_DEN = 100
TRAIL_ARM_NUM = 120                    # trail once the peak is >= 1.20x entry
TRAIL_ARM_DEN = 100
TRAIL_NUM = 90                         # sell at 90% of the peak
TRAIL_DEN = 100
SL_NUM = 88                            # stop out at 88% of the entry price
SL_DEN = 100
MAX_HOLD_SLOTS = 600                   # never hold longer than this
STALL_SLOTS = 300                      # no trades for this long: sell
SELL_SLIPPAGE_BPS = 500
MIN_SELL_PROCEEDS_LAMPORTS = 315_000   # never pay a tx fee to sell dust
MAX_ATTEMPTS = 2                       # retries after a failed/rejected buy

# --- guardrail relaxation ---------------------------------------------------
RELAX_1_AFTER_SLOTS = 30000
RELAX_2_AFTER_SLOTS = 60000


def price_ge(a_vq, a_vt, b_vq, b_vt, num, den):
    """True when price a (= a_vq/a_vt) is >= price b * num/den. Exact ints."""
    return a_vq * b_vt * den >= a_vt * b_vq * num


def price_le(a_vq, a_vt, b_vq, b_vt, num, den):
    """True when price a is <= price b * num/den. Exact ints."""
    return a_vq * b_vt * den <= a_vt * b_vq * num


class Coin:
    """Per-mint tracking. __slots__ keeps the window cheap over many coins."""

    __slots__ = (
        "created_slot", "creator", "create_vq", "create_vt",
        "dev_buy", "dev_sold", "buyers", "buy_sol", "sell_sol",
        "last_price_vq", "last_price_vt", "last_trade_slot",
        "status", "attempts", "adds", "spent",
        "entry_q", "entry_t", "entry_slot", "peak_vq", "peak_vt",
    )

    def __init__(self, created_slot, creator, vq, vt):
        self.created_slot = created_slot
        self.creator = creator
        self.create_vq = vq
        self.create_vt = vt
        self.dev_buy = 0
        self.dev_sold = False
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.last_price_vq = vq
        self.last_price_vt = vt
        self.last_trade_slot = created_slot
        self.status = "watch"      # watch | pending | held | done
        self.attempts = 0
        self.adds = 0
        self.spent = 0             # total quote lamports spent on buys
        self.entry_q = 0           # buy fills: quote lamports spent (blended)
        self.entry_t = 0           # buy fills: tokens received (blended)
        self.entry_slot = -1
        self.peak_vq = 0
        self.peak_vt = 0


class Bot:
    def __init__(self):
        self.coins = {}
        self.orders = {}           # client_id -> (mint, side)
        self.first_slot = -1
        self.round_trips = 0
        self.round_trip_mints = set()

    # -- fills ---------------------------------------------------------------
    def on_fills(self, batch):
        for f in batch["fills"]:
            cid = f["client_id"]
            mine = self.orders.pop(cid, None)
            status = f["status"]
            if cid.startswith("_"):
                # Harness close (complete / flatten / writeoff) of a position.
                if status == "filled" and f["side"] == "sell":
                    self._finish_round_trip(f["mint"])
                continue
            if mine is None:
                continue
            mint, side, kind = mine
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if side == "buy":
                if status == "filled":
                    q = int(f["quote_lamports"])
                    t = int(f["token_amount"])
                    if q > 0 and t > 0:
                        coin.entry_q += q
                        coin.entry_t += t
                        coin.spent += q
                        if kind == "add":
                            coin.adds += 1
                        else:
                            coin.entry_slot = int(f["slot"])
                            coin.peak_vq = 0
                            coin.peak_vt = 0
                        coin.status = "held"
                    elif kind != "add":
                        coin.status = "done"
                elif kind == "add":
                    pass  # a failed/rejected add leaves the position held
                elif status == "failed":
                    coin.attempts += 1
                    coin.status = "watch" if coin.attempts < MAX_ATTEMPTS else "done"
                else:  # rejected: nothing paid
                    if f.get("reason") == "max_slippage" and coin.attempts + 1 < MAX_ATTEMPTS:
                        coin.attempts += 1
                        coin.status = "watch"
                    else:
                        coin.status = "done"
            else:  # my sell filled
                if status == "filled":
                    self._finish_round_trip(mint)
                # a failed/rejected sell just leaves the position held; the
                # exit check re-sends it on a later batch if it still applies

    def _finish_round_trip(self, mint):
        coin = self.coins.get(mint)
        if coin is not None:
            coin.status = "done"
        if mint not in self.round_trip_mints:
            self.round_trip_mints.add(mint)
            self.round_trips += 1

    # -- events ---------------------------------------------------------------
    def on_events(self, batch):
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                if mint not in self.coins:
                    self.coins[mint] = Coin(
                        int(e["slot"]), e["creator"],
                        int(e["virtual_quote_reserves"]),
                        int(e["virtual_token_reserves"]),
                    )
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    coin = Coin(int(e["slot"]), e.get("creator", ""),
                                int(e["virtual_quote_reserves"]),
                                int(e["virtual_token_reserves"]))
                    self.coins[mint] = coin
                slot = int(e["slot"])
                coin.last_price_vq = int(e["virtual_quote_reserves"])
                coin.last_price_vt = int(e["virtual_token_reserves"])
                coin.last_trade_slot = slot
                sol = int(e["sol_amount"])
                if e.get("is_buy"):
                    if e["user"] == coin.creator:
                        coin.dev_buy += sol
                    else:
                        coin.buy_sol += sol
                        coin.buyers.add(e["user"])
                else:
                    if e["user"] == coin.creator:
                        coin.dev_sold = True
                    else:
                        coin.sell_sol += sol
            else:  # CompleteEvent
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.status = "done"

    # -- exits ----------------------------------------------------------------
    def exits(self, state, batch):
        orders = []
        pending_sell = set()
        for p in state.pending.values():
            if p.order["side"] == "sell":
                pending_sell.add(p.order["mint"])
        slot = batch["slot"]
        for mint in sorted(state.positions):
            if mint in pending_sell:
                continue
            coin = self.coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if coin.status != "held" or coin.entry_t <= 0:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            if vt <= 0 or vq <= 0:
                continue
            # Track the peak with the mark price (reserves include own impact).
            if coin.peak_vt <= 0 or price_ge(vq, vt, coin.peak_vq, coin.peak_vt, 1, 1):
                coin.peak_vq = vq
                coin.peak_vt = vt
            sell = False
            if price_ge(vq, vt, coin.entry_q, coin.entry_t, TP_NUM, TP_DEN):
                sell = True  # take profit
            elif price_le(vq, vt, coin.entry_q, coin.entry_t, SL_NUM, SL_DEN):
                sell = True  # stop out
            elif (
                price_ge(coin.peak_vq, coin.peak_vt, coin.entry_q, coin.entry_t,
                         TRAIL_ARM_NUM, TRAIL_ARM_DEN)
                and price_le(vq, vt, coin.peak_vq, coin.peak_vt, TRAIL_NUM, TRAIL_DEN)
            ):
                sell = True  # trailing stop
            elif coin.dev_sold:
                sell = True  # creator sold: leave at once
            elif slot - coin.entry_slot > MAX_HOLD_SLOTS:
                sell = True  # max hold
            elif slot - coin.last_trade_slot > STALL_SLOTS:
                sell = True  # stalled: no trades for a while
            tokens = state.positions[mint].token_amount
            if tokens <= 0:
                continue
            if not sell:
                continue
            # Rough proceeds at the mark price, net of curve fees: skip dust.
            proceeds = tokens * vq // vt if vt else 0
            if proceeds * 98 // 100 < MIN_SELL_PROCEEDS_LAMPORTS:
                continue
            cid = state.client_id()
            self.orders[cid] = (mint, "sell", "full")
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": tokens,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
        return orders

    # -- entries --------------------------------------------------------------
    def entries(self, state, batch):
        orders = []
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        slots = caps["max_open_positions"] - state.committed_position_count()
        if slots <= 0:
            return orders
        slot = batch["slot"]
        if self.first_slot < 0:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        # Guardrail relaxation: loosen the launch filter as the window runs
        # on with too few round trips finished.
        max_age = MAX_AGE_SLOTS
        max_buyers = MAX_BUYERS
        min_dev_buy = MIN_DEV_BUY_LAMPORTS
        max_runup_num = MAX_RUNUP_NUM
        if elapsed > RELAX_2_AFTER_SLOTS and self.round_trips < 20:
            max_age = 40
            max_buyers = 8
            min_dev_buy = 300_000_000
            max_runup_num = 120
        elif elapsed > RELAX_1_AFTER_SLOTS and self.round_trips < 15:
            max_age = 20
            max_buyers = 6
            min_dev_buy = 500_000_000
            max_runup_num = 115
        active = []
        for e in batch["events"]:
            if e["mint"] not in active:
                active.append(e["mint"])
        for mint in active:
            if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            coin = self.coins.get(mint)
            if coin is None or coin.status != "watch":
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                coin.status = "done"
                continue
            age = slot - coin.created_slot
            if age > max_age:
                coin.status = "done"
                continue
            if coin.dev_sold:
                coin.status = "done"
                continue
            if coin.dev_buy < min_dev_buy or coin.dev_buy > MAX_DEV_BUY_LAMPORTS:
                continue  # decided later only while still young; see age check
            if len(coin.buyers) > max_buyers:
                coin.status = "done"
                continue
            if coin.buy_sol > 0 and coin.sell_sol * MAX_SELL_RATIO_DEN > coin.buy_sol * MAX_SELL_RATIO_NUM:
                coin.status = "done"
                continue
            if not price_le(coin.last_price_vq, coin.last_price_vt,
                            coin.create_vq, coin.create_vt, max_runup_num, MAX_RUNUP_DEN):
                coin.status = "done"
                continue
            cap = state.max_buy_lamports(mint)
            if cap < MIN_BUY_LAMPORTS:
                continue
            amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
            if amount < ROUND_TRIP_MIN_LAMPORTS or free < amount + tx:
                continue
            coin.status = "pending"
            coin.attempts += 1
            cid = state.client_id()
            self.orders[cid] = (mint, "buy", "buy")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            slots -= 1
        return orders

    def adds(self, state, batch):
        """Pyramid winners: buy more of a held coin while it keeps rising,
        is still young, and the size cap allows a chunky add."""
        orders = []
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        slot = batch["slot"]
        pending_buy = set()
        pending_sell = set()
        for p in state.pending.values():
            if p.order["side"] == "buy":
                pending_buy.add(p.order["mint"])
            else:
                pending_sell.add(p.order["mint"])
        for mint in sorted(state.positions):
            if mint in pending_buy or mint in pending_sell:
                continue
            coin = self.coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if coin.status != "held" or coin.entry_t <= 0:
                continue
            if coin.adds >= ADD_MAX_PER_COIN:
                continue
            if slot - coin.created_slot > ADD_MAX_AGE_SLOTS:
                continue
            if coin.spent >= ADD_MAX_TOTAL_LAMPORTS:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            if vt <= 0 or vq <= 0:
                continue
            if not price_ge(vq, vt, coin.entry_q, coin.entry_t,
                            ADD_MIN_PRICE_NUM, ADD_MIN_PRICE_DEN):
                continue
            cap = state.max_buy_lamports(mint)
            if cap < ADD_MIN_CAP_LAMPORTS:
                continue
            room = ADD_MAX_TOTAL_LAMPORTS - coin.spent
            amount = ADD_STAKE_LAMPORTS
            if amount > cap:
                amount = cap
            if amount > room:
                amount = room
            if amount < ADD_MIN_CAP_LAMPORTS or free < amount + tx:
                continue
            cid = state.client_id()
            self.orders[cid] = (mint, "buy", "add")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
        return orders

    def on_batch(self, state, batch):
        self.on_fills(batch)
        self.on_events(batch)
        orders = self.exits(state, batch)
        orders.extend(self.entries(state, batch))
        orders.extend(self.adds(state, batch))
        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
