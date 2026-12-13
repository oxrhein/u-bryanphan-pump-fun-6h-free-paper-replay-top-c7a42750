"""Selective pump.fun replay bot: proven flow in, runner pyramid, hard exits.

Scoring here is net PnL after every fee over a frozen six-hour window,
with a guardrail round trip on at least twenty coins. Two failure
modes dominate this template. Spraying every launch pays curve and
transaction fees on hundreds of coins that never move. Scalping a
small fixed stake at a modest target leaves the one genuine runner
behind, and that runner is where the paid places come from.

This bot therefore waits for evidence before spending anything. A
coin qualifies only while it is young, only after several distinct
wallets other than its creator have bought recently, only when the
creator's own early bag stayed small, and only when real reserves are
already deep enough that the per-order cap permits a meaningful
stake. Position size follows that cap between a floor and a ceiling,
so liquid launches receive more capital than thin ones.

A holding that appreciates strongly earns additional stake in two
steps, each add equal to the original entry. Nothing is averaged
down. Exits are fixed rules rather than judgement calls: bank a
doubling over blended cost, cut a position that falls a fifth below
cost, otherwise let the harness flatten whatever remains at the end.
Earlier graded variants showed trailing stops selling recoveries and
stall-based rotation churning the five position slots into fee
bleed, so neither mechanism exists here.

The decision function is deterministic: identical batches always
produce identical orders, with no clock, network, or randomness.
Only the standard library is used; vendor/makefun_bot.py carries the
wire protocol from the kit SDK.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Qualification thresholds for a fresh launch.
FLOW_WALLETS_NEEDED = 3
FLOW_LOOKBACK_SLOTS = 480
OLDEST_ENTRY_AGE_SLOTS = 240
CREATOR_BAG_LIMIT = 2 * SOL

# Position sizing: the reserve cap decides, inside this corridor.
MIN_STAKE = SOL // 50
MAX_STAKE = SOL // 20
ENTRY_SLIPPAGE_BPS = 1500  # young curves move fast; let the fill happen

# A winner may be topped up twice, at these marks over cost.
TOP_UP_MARKS_BPS = (16000, 26000)

# Mechanical exits, measured against blended cost.
BANK_GAIN_BPS = 10000
CUT_LOSS_BPS = 2000
EXIT_SLIPPAGE_BPS = 10000

# mint -> dict(creator, born_slot, creator_spent, recent_buys,
#              decided, first_stake, top_ups)
book = {}


def ledger(mint):
    row = book.get(mint)
    if row is None:
        row = {
            "creator": None,
            "born_slot": None,
            "creator_spent": 0,
            "recent_buys": [],
            "decided": False,
            "first_stake": 0,
            "top_ups": 0,
        }
        book[mint] = row
    return row


def absorb(event):
    mint = event.get("mint")
    if not mint:
        return
    row = ledger(mint)
    slot = event.get("slot", 0)
    kind = event.get("event")
    if kind == "CreateEvent":
        row["creator"] = event.get("creator") or event.get("user")
        row["born_slot"] = slot
        return
    if kind != "TradeEvent":
        return
    actor = event.get("user")
    creator = event.get("creator") or row["creator"]
    if row["creator"] is None and creator:
        row["creator"] = creator
    spent = int(event.get("quote_amount") or event.get("sol_amount") or 0)
    if event.get("is_buy") and actor:
        young = row["born_slot"] is None or slot - row["born_slot"] <= OLDEST_ENTRY_AGE_SLOTS
        if creator and actor == creator:
            if young:
                row["creator_spent"] += spent
        else:
            row["recent_buys"].append((slot, actor))
    horizon = slot - FLOW_LOOKBACK_SLOTS
    buys = row["recent_buys"]
    if buys and buys[0][0] < horizon:
        row["recent_buys"] = [pair for pair in buys if pair[0] >= horizon]


def distinct_recent_buyers(row, slot):
    horizon = slot - FLOW_LOOKBACK_SLOTS
    wallets = {wallet for at, wallet in row["recent_buys"] if at >= horizon}
    return len(wallets)


def spot_value(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def mark_bps(state, mint, holding):
    value = spot_value(state, mint, holding)
    if value is None or holding.cost_lamports <= 0:
        return None
    return value * 10000 // holding.cost_lamports


def sell_orders(state, budget):
    already_selling = {
        pending.order["mint"]
        for pending in state.pending.values()
        if pending.order["side"] == "sell"
    }
    orders = []
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in already_selling:
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue
        mark = mark_bps(state, mint, state.positions[mint])
        if mark is None:
            continue
        bank = mark >= 10000 + BANK_GAIN_BPS
        cut = mark <= 10000 - CUT_LOSS_BPS
        if bank or cut:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": EXIT_SLIPPAGE_BPS,
            })
    return orders


def top_up_orders(state, budget, cash):
    orders = []
    if budget <= 0:
        return orders, cash
    fee = state.tx_fee_lamports()
    busy = {pending.order["mint"] for pending in state.pending.values()}
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in busy:
            continue
        row = ledger(mint)
        if row["top_ups"] >= len(TOP_UP_MARKS_BPS) or row["first_stake"] <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        mark = mark_bps(state, mint, state.positions[mint])
        if mark is None or mark < TOP_UP_MARKS_BPS[row["top_ups"]]:
            continue
        amount = min(row["first_stake"], state.max_buy_lamports(mint))
        if amount < MIN_STAKE or cash < amount + fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": ENTRY_SLIPPAGE_BPS,
        })
        row["top_ups"] += 1
        cash -= amount + fee
    return orders, cash


def fresh_entry_orders(state, batch, budget, cash, free_slots):
    orders = []
    if budget <= 0 or free_slots <= 0:
        return orders
    fee = state.tx_fee_lamports()
    committed = set(state.positions)
    for pending in state.pending.values():
        if pending.order["side"] == "buy":
            committed.add(pending.order["mint"])
    touched = []
    for event in batch["events"]:
        mint = event.get("mint")
        if mint and mint not in touched:
            touched.append(mint)
    for mint in touched:
        if len(orders) >= budget or free_slots <= 0:
            break
        row = book.get(mint)
        if row is None or row["decided"] or mint in committed:
            continue
        if row["born_slot"] is None:
            continue
        age = state.slot - row["born_slot"]
        if age < 0 or age > OLDEST_ENTRY_AGE_SLOTS:
            row["decided"] = True
            continue
        if row["creator_spent"] > CREATOR_BAG_LIMIT:
            row["decided"] = True
            continue
        if distinct_recent_buyers(row, state.slot) < FLOW_WALLETS_NEEDED:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            row["decided"] = True
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_STAKE:
            continue
        stake = min(MAX_STAKE, cap)
        if cash < stake + fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": ENTRY_SLIPPAGE_BPS,
        })
        row["decided"] = True
        row["first_stake"] = stake
        cash -= stake + fee
        free_slots -= 1
    return orders


def decide(state, batch):
    for event in batch["events"]:
        absorb(event)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = sell_orders(state, budget)
    cash = state.free_cash_lamports()
    extra, cash = top_up_orders(state, budget - len(orders), cash)
    orders.extend(extra)
    # Pending sells have not freed their slot yet, so fresh entries
    # still count every committed position against the cap.
    free_slots = caps["max_open_positions"] - state.committed_position_count()
    orders.extend(
        fresh_entry_orders(state, batch, budget - len(orders), cash, free_slots)
    )
    return orders


if __name__ == "__main__":
    makefun_bot.run(decide)
