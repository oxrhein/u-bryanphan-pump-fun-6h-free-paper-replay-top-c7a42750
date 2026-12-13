"""Flow-filtered sniper with a runner pyramid for the pump.fun 6h replay.

This instance (top 10 share $2, free entry) is scored purely by net PnL
after fees on a future frozen 6-hour window, with a guardrail of a
round trip of at least 0.01 SOL on each of at least 20 coins. The dev
window is the same one the earlier pump sprints graded on, and the
lessons from those boards are consistent: buying every launch bleeds
curve fees on coins that never move, a fixed tiny stake that scalps
+25% cannot reach the paid places, and the bots that place pyramid
into the one runner instead of selling it once.

Entry therefore demands proof of demand while the coin is still young:
  * at least MIN_BUYERS distinct non-creator wallets bought inside the
    last FLOW_WINDOW_SLOTS slots,
  * age at most MAX_AGE_SLOTS, so we never chase a vertical candle,
  * creator dev-buy at most DEV_BUY_MAX (a big dev bag is a dump
    waiting to happen),
  * the harness size cap (1% of real reserves) already allows the
    floor stake, meaning real liquidity arrived while the coin is
    young.
The stake scales with that cap, min(cap, STAKE_MAX) and never below
STAKE_FLOOR: liquid launches get a real position, thin ones get the
floor or nothing. At most five positions are held at once, which also
keeps the 20-coin guardrail reachable over six hours of flow.

Pyramid: a position marked at ADD_MULTIPLES[0] times cost earns one
add of its original stake; reaching the second multiple earns one
more. Winners raise their own ceiling, losers never see a second
lamport. Adds respect the size cap and free cash.

Exits are mechanical, marked from the curve's virtual reserves:
  * take profit at TP_BPS (+100%) over blended cost — on this dev
    window +100% banked the runner, while +150% and +250% gave it
    back and +60% sold it too early,
  * stop loss at SL_BPS (-20%) under cost.
There is deliberately no trailing stop and no stall rotation: both
were graded on this window in earlier sprints and both destroyed the
result (the trailing stop sold recoveries; stall rotation churned the
five slots into hundreds of fresh fee-paying entries). A coin that
hits neither bar is closed by the harness flatten at the end.

Everything is a pure function of the batches seen: no clock, no
network, no randomness, so both graded executions agree byte for
byte. Standard library only; the wire protocol is vendor/makefun_bot.py
from the competition kit SDK.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P drops the script dir)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- entry filter -----------------------------------------------------------
MIN_BUYERS = 3                     # distinct recent non-creator buyers
FLOW_WINDOW_SLOTS = 480            # ...seen inside this many slots
MAX_AGE_SLOTS = 240                # enter only while the coin is this young
DEV_BUY_MAX_LAMPORTS = LAMPORTS * 2         # creator bag cap: 2 SOL
STAKE_FLOOR_LAMPORTS = LAMPORTS // 50       # 0.02 SOL minimum entry
STAKE_MAX_LAMPORTS = LAMPORTS // 20         # 0.05 SOL cap-scaled maximum
BUY_SLIPPAGE_BPS = 1500            # young curves move fast; allow the fill

# --- pyramid adds -----------------------------------------------------------
ADD_MULTIPLES_BPS = (16000, 26000)  # add at +60%, then again at +160%

# --- exit rules -------------------------------------------------------------
TP_BPS = 10000                     # take profit at +100% over blended cost
SL_BPS = 2000                      # stop loss at -20% under cost
SELL_SLIPPAGE_BPS = 10000          # exits must fill; price already decided

# Per-coin bookkeeping, keyed by mint:
#   creator   wallet that created the coin (None if first seen via a trade)
#   born      slot of the CreateEvent (None if never seen)
#   dev_buy   lamports the creator spent buying near birth
#   buyers    list of (slot, wallet) for non-creator buys, pruned by window
#   entered   True once we have sent (or decided against) our one entry
#   bought_at slot our entry was decided on
#   stake0    lamports of the first entry, the pyramid add size
#   adds      pyramid adds already sent
coins = {}


def coin_for(mint):
    c = coins.get(mint)
    if c is None:
        c = {"creator": None, "born": None, "dev_buy": 0, "buyers": [],
             "entered": False, "bought_at": None, "stake0": 0, "adds": 0}
        coins[mint] = c
    return c


def note_event(e):
    """Fold one market event into the per-coin bookkeeping."""
    mint = e.get("mint")
    if not mint:
        return
    c = coin_for(mint)
    kind = e.get("event")
    slot = e.get("slot", 0)
    if kind == "CreateEvent":
        c["creator"] = e.get("creator") or e.get("user")
        c["born"] = slot
    elif kind == "TradeEvent":
        user = e.get("user")
        creator = e.get("creator") or c["creator"]
        if c["creator"] is None and creator:
            c["creator"] = creator
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        if e.get("is_buy"):
            if user and creator and user == creator:
                if c["born"] is None or slot - c["born"] <= MAX_AGE_SLOTS:
                    c["dev_buy"] += amount
            elif user:
                c["buyers"].append((slot, user))
        cutoff = slot - FLOW_WINDOW_SLOTS
        if c["buyers"] and c["buyers"][0][0] < cutoff:
            c["buyers"] = [b for b in c["buyers"] if b[0] >= cutoff]


def recent_distinct_buyers(c, slot):
    cutoff = slot - FLOW_WINDOW_SLOTS
    seen = set()
    for at, wallet in c["buyers"]:
        if at >= cutoff:
            seen.add(wallet)
    return len(seen)


def marked_value_lamports(state, mint, holding):
    """Spot value of a holding from the curve's virtual reserves.

    Selling moves the curve, so this overstates proceeds a little; the
    take-profit bar is set with that in mind and the stop loss errs
    early. Returns None when the curve is unknown or degenerate.
    """
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def multiple_bps(state, mint, holding):
    """Marked value as bps of cost (10000 = break-even), or None."""
    value = marked_value_lamports(state, mint, holding)
    if value is None or holding.cost_lamports <= 0:
        return None
    return value * 10000 // holding.cost_lamports


def exit_orders(state, budget):
    """Sell orders for held coins that hit an exit rule this batch."""
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending_sells:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue  # the harness closes completed curves itself
        mult = multiple_bps(state, mint, holding)
        reason = None
        if mult is not None:
            if mult >= 10000 + TP_BPS:
                reason = "take profit"
            elif mult <= 10000 - SL_BPS:
                reason = "stop loss"
        if reason is not None:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return orders


def add_orders(state, budget, free_cash):
    """Pyramid adds for positions that earned a bigger ceiling."""
    orders = []
    if budget <= 0:
        return orders, free_cash
    tx = state.tx_fee_lamports()
    pending = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending:
            continue
        c = coin_for(mint)
        if c["adds"] >= len(ADD_MULTIPLES_BPS) or c["stake0"] <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        mult = multiple_bps(state, mint, state.positions[mint])
        if mult is None or mult < ADD_MULTIPLES_BPS[c["adds"]]:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(c["stake0"], cap)
        if amount < STAKE_FLOOR_LAMPORTS or free_cash < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        c["adds"] += 1
        free_cash -= amount + tx
    return orders, free_cash


def entry_orders(state, batch, budget, free_cash, open_slots):
    """Buy orders for young coins whose tape just proved real demand."""
    orders = []
    if budget <= 0 or open_slots <= 0:
        return orders
    tx = state.tx_fee_lamports()
    held_or_pending = set(state.positions)
    for p in state.pending.values():
        if p.order["side"] == "buy":
            held_or_pending.add(p.order["mint"])
    seen_this_batch = []
    for e in batch["events"]:
        mint = e.get("mint")
        if mint and mint not in seen_this_batch:
            seen_this_batch.append(mint)
    for mint in seen_this_batch:
        if len(orders) >= budget or open_slots <= 0:
            break
        c = coins.get(mint)
        if c is None or c["entered"] or mint in held_or_pending:
            continue
        if c["born"] is None:
            continue  # never saw the birth: age and dev-buy are unknowable
        age = state.slot - c["born"]
        if age < 0 or age > MAX_AGE_SLOTS:
            c["entered"] = True  # too old now, and only getting older
            continue
        if c["dev_buy"] > DEV_BUY_MAX_LAMPORTS:
            c["entered"] = True  # creator bag too big; never reconsider
            continue
        if recent_distinct_buyers(c, state.slot) < MIN_BUYERS:
            continue  # flow not proven yet; a later batch may prove it
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            c["entered"] = True
            continue
        cap = state.max_buy_lamports(mint)
        if cap < STAKE_FLOOR_LAMPORTS:
            continue  # reserves too thin: the cap is a liquidity filter
        amount = min(STAKE_MAX_LAMPORTS, cap)
        if free_cash < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        c["entered"] = True
        c["bought_at"] = state.slot
        c["stake0"] = amount
        free_cash -= amount + tx
        open_slots -= 1
    return orders


def on_batch(state, batch):
    for e in batch["events"]:
        note_event(e)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, budget)
    free_cash = state.free_cash_lamports()
    adds, free_cash = add_orders(state, budget - len(orders), free_cash)
    orders += adds
    # A sell decided this batch does not free its position slot until it
    # fills, so entries still respect the committed-position count.
    open_slots = caps["max_open_positions"] - state.committed_position_count()
    orders += entry_orders(state, batch, budget - len(orders),
                           free_cash, open_slots)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
