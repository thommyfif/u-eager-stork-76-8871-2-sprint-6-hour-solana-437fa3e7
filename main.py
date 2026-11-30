"""Tidepool: a momentum paper-trading bot for the 6-hour Solana memecoin sprint.

The idea in one sentence: buy a coin only once its own tape proves strangers
are piling in faster and faster, start small, add only into strength, and get
out on a stop, a trailing stop, a clock, a creator sale or a fading tape --
never hold a dead coin hoping it comes back.

Why this shape, against the two obvious defaults:
- The default sniper buys every launch at birth and hopes. Most pump.fun
  launches are bundled dumps, so buying at birth mostly buys the dump. This
  bot waits until a coin is mature (400+ slots) and its recent tape shows
  accelerating net inflow from several distinct buyers before it touches it.
- The default holder buys once and waits for a 10x. Fees are ~1.25% a side
  plus a tx fee per order, and most curves bleed out, so holding loses the
  stake slowly. This bot pyramids into strength only, takes a trailing stop
  once up 10%, and cuts every loser at -18% or after 1200 slots.

Everything is a pure function of the batches: integer lamport math only, no
clock, no randomness, no environment reads, iteration only over
insertion-ordered dicts. The grader runs the bot twice and the two action
logs must match byte for byte; this design guarantees that.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- entry signal -----------------------------------------------------------
WINDOW = 40            # slots of tape an entry reads
MIN_AGE = 400          # slots since CreateEvent before an entry is allowed
MIN_NET = 500_000_000  # 0.5 SOL net inflow over the window
MIN_BUYS = 3           # buy trades in the window
MIN_BUYERS = 4         # distinct non-creator buyers in the window
MIN_UP_BPS = 800       # price up at least 8% over the window
MAX_UP_BPS = 12_000    # ... but no more than 120% (already ran too far)
NEAR_HIGH_BPS = 9_000  # price at least 90% of the window high
MAX_BUYER_SHARE_BPS = 6_000  # no single wallet over 60% of window buy SOL
MIN_RQ = 1 * LAMPORTS
MAX_RQ = 60 * LAMPORTS

# --- sizing -----------------------------------------------------------------
INITIAL = 80_000_000   # 0.08 SOL first buy
ADD = 150_000_000      # 0.15 SOL per pyramid add
STAKE = 500_000_000    # 0.5 SOL most into one coin
MIN_BUY = 10_000_000   # 0.01 SOL: smallest buy worth the tx fee (and the guardrail)
BUY_SLIP_BPS = 1_500
SELL_SLIP_BPS = 10_000
MAX_MAIN = 4           # main positions at once (one slot kept for probes)
MAX_EXPOSURE = 6 * LAMPORTS

# --- exits ------------------------------------------------------------------
STOP_BPS = 1_800       # cut at -18% vs cost (fees included)
TRAIL_ARM_BPS = 1_000  # trailing stop arms once up 10%
TRAIL_BPS = 2_000      # ... then exit on a 20% fall from the best value
MAX_HOLD = 1_200       # slots, unless up at least HOLD_IF_UP_BPS
HOLD_IF_UP_BPS = 1_000
FADE_WINDOW = 20       # slots
FADE_NET = -1_000_000_000  # exit when 20-slot net flow falls below -1 SOL
BIG_SELL = 2_000_000_000   # exit on any single recorded sell of 2+ SOL
COOLDOWN = 150         # slots to wait after an exit before re-entering a coin
MAX_ENTRIES = 2        # most entries per coin over the run

# --- guardrail pacing -------------------------------------------------------
TARGET_COINS = 25      # round-trip at least 0.01 SOL on 20+ coins is the bar; aim past it
TARGET_FILLS = 240
PACE_SECS = 21_600     # the 6-hour final window, in seconds of block time
PROBE = 10_000_000     # 0.01 SOL probe round trips when the pace lags
MAX_PROBES = 1

CURVE_FEE_BPS = 125    # protocol 95 + creator 30, charged on curve trades


class Tape:
    """One coin's recorded tape, kept from its CreateEvent on."""

    __slots__ = ("created", "creator", "trades", "entries", "last_exit",
                 "dev_sold", "complete")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.trades = []       # (slot, is_buy, sol_lamports, user, vq, vt), in order
        self.entries = 0
        self.last_exit = -10 ** 12
        self.dev_sold = False
        self.complete = False


class Held:
    """One open position's exit bookkeeping."""

    __slots__ = ("opened", "peak", "invested", "tx_paid", "exiting",
                 "last_add_vq", "last_add_vt", "last_value")

    def __init__(self, opened, invested, vq, vt):
        self.opened = opened
        self.peak = 0
        self.invested = invested
        self.tx_paid = 0
        self.exiting = False
        self.last_add_vq = vq
        self.last_add_vt = vt
        self.last_value = 0


def sell_value(tokens, vq, vt, tx_fee):
    """What selling `tokens` against (vq, vt) pays, after curve fees and one tx fee."""
    if tokens <= 0 or vt <= 0:
        return 0
    quote = (tokens * vq) // (vt + tokens)
    fee = (quote * CURVE_FEE_BPS + BPS - 1) // BPS
    return quote - fee - tx_fee


def price_up_bps(vq_now, vt_now, vq_then, vt_then):
    """(price_now / price_then - 1) in bps, integer math, floor."""
    if vq_then <= 0 or vt_then <= 0 or vt_now <= 0:
        return -BPS
    num = vq_now * vt_then - vq_then * vt_now
    den = vq_then * vt_now
    return (num * BPS) // den


tapes = {}
held = {}
probes = {}  # mint -> selling (False while buying, True once selling)
my_fills = 0
my_coins = set()
first_time = None
last_time = None


def tape_of(mint, created=None, creator=""):
    tape = tapes.get(mint)
    if tape is None:
        tape = Tape(created, creator)
        tapes[mint] = tape
    return tape


def flow(tape, now, window):
    """Net recorded SOL (buys minus sells) over the last `window` slots."""
    net = 0
    for i in range(len(tape.trades) - 1, -1, -1):
        slot, is_buy, sol, _user, _vq, _vt = tape.trades[i]
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


def entry_signal(tape, now, rq):
    """True when the tape shows accelerating buy pressure worth entering on."""
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    if tape.created is None or now - tape.created < MIN_AGE:
        return False
    if tape.dev_sold:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0
    sell_sol = 0
    buys = 0
    net_old = 0
    net_new = 0
    start_vq = -1
    start_vt = 1
    high_vq = 0
    high_vt = 1
    last_vq = 0
    last_vt = 1
    buyers = {}
    for slot, is_buy, sol, user, vq, vt in tape.trades:
        if slot <= start:
            continue
        if start_vq < 0:
            start_vq, start_vt = vq, vt
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            if user != tape.creator:
                buyers[user] = buyers.get(user, 0) + sol
        else:
            sell_sol += sol
        # track the window high by price (vq/vt)
        if vq * high_vt > high_vq * vt:
            high_vq, high_vt = vq, vt
        last_vq, last_vt = vq, vt
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET:
        return False
    if start_vq < 0:
        return False
    up = price_up_bps(last_vq, last_vt, start_vq, start_vt)
    if up < MIN_UP_BPS or up > MAX_UP_BPS:
        return False
    # price now at least 90% of the window high
    if last_vq * high_vt * BPS < NEAR_HIGH_BPS * high_vq * last_vt:
        return False
    # accelerating: the newer half of the window must beat the older half
    if net_new <= 0 or net_new < net_old:
        return False
    top = 0
    for amount in buyers.values():
        if amount > top:
            top = amount
    if buy_sol > 0 and top * BPS > MAX_BUYER_SHARE_BPS * buy_sol:
        return False
    return True


def on_batch(state, batch):
    global first_time, last_time, my_fills
    now = batch["slot"]
    tx = state.tx_fee_lamports()
    cap = state.hello["caps"]["max_orders_per_batch"]
    orders = []
    traded = []       # mints with a trade this batch, in event order
    traded_seen = set()
    big_sell = set()

    # --- fold this batch's events into the tapes ---------------------------
    for e in batch["events"]:
        block_time = e.get("block_time")
        if block_time is not None:
            if first_time is None:
                first_time = block_time
            if last_time is None or block_time > last_time:
                last_time = block_time
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            tape = tape_of(mint, e["slot"], e.get("creator", ""))
            tape.created = e["slot"]
            tape.creator = e.get("creator", "")
        elif kind == "TradeEvent":
            tape = tape_of(mint)
            sol = int(e.get("sol_amount", "0"))
            is_buy = bool(e.get("is_buy", True))
            user = e.get("user", "")
            vq = int(e["virtual_quote_reserves"])
            vt = int(e["virtual_token_reserves"])
            tape.trades.append((e["slot"], is_buy, sol, user, vq, vt))
            if not is_buy and user == tape.creator:
                tape.dev_sold = True
            if not is_buy and sol >= BIG_SELL:
                big_sell.add(mint)
            if mint not in traded_seen:
                traded_seen.add(mint)
                traded.append(mint)
        else:  # CompleteEvent
            tape_of(mint).complete = True
    keep_from = now - max(WINDOW, FADE_WINDOW) - 5
    for mint in traded:
        tape = tapes[mint]
        cut = 0
        while cut < len(tape.trades) and tape.trades[cut][0] <= keep_from:
            cut += 1
        if cut:
            del tape.trades[:cut]

    # --- fold this batch's fills -------------------------------------------
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1
    for f in batch["fills"]:
        cid = f["client_id"]
        if cid.startswith("_"):
            held.pop(f["mint"], None)
            probes.pop(f["mint"], None)
            continue
        if f["status"] == "filled":
            my_fills += 1
            my_coins.add(f["mint"])
            h = held.get(f["mint"])
            if h is not None:
                h.tx_paid += int(f.get("tx_fee_lamports", "0"))

    # --- drop held positions that are gone ----------------------------------
    for mint in list(held):
        if mint not in state.positions and mint not in pending_by_mint:
            h = held.pop(mint)
            tape = tapes.get(mint)
            if tape is not None:
                tape.last_exit = now
    for mint in list(probes):
        if mint not in state.positions and mint not in pending_by_mint:
            probes.pop(mint)

    marks = {}
    for m in batch["marks"]:
        marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                            int(m["virtual_token_reserves"]))

    def price_of(mint):
        mk = marks.get(mint)
        if mk is not None:
            return mk
        curve = state.curves.get(mint)
        if curve is None:
            return None
        return (curve.virtual_quote_reserves, curve.virtual_token_reserves)

    # --- exits first ---------------------------------------------------------
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap:
            break
        h = held.get(mint)
        price = price_of(mint)
        if price is None:
            continue
        vq, vt = price
        if h is None:
            h = Held(now, int(pos.cost_lamports), vq, vt)
            held[mint] = h
        tokens = int(pos.token_amount)
        value = sell_value(tokens, vq, vt, tx)
        basis = int(pos.cost_lamports) + h.tx_paid
        if value > h.peak:
            h.peak = value
        h.last_value = value
        if h.exiting:
            continue
        tape = tapes.get(mint)
        exit_now = False
        if basis > 0:
            if value * BPS <= basis * (BPS - STOP_BPS):
                exit_now = True
            if (not exit_now and h.peak * BPS >= basis * (BPS + TRAIL_ARM_BPS)
                    and value * BPS <= h.peak * (BPS - TRAIL_BPS)):
                exit_now = True
        if not exit_now and now - h.opened > MAX_HOLD:
            if basis <= 0 or value * BPS < basis * (BPS + HOLD_IF_UP_BPS):
                exit_now = True
        if not exit_now and tape is not None:
            if tape.dev_sold:
                exit_now = True
            elif mint in big_sell:
                exit_now = True
            elif flow(tape, now, FADE_WINDOW) < FADE_NET:
                exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        if mint in pending_by_mint:
            sell_pending = any(po.order["mint"] == mint and po.order["side"] == "sell"
                               for po in state.pending.values())
            if sell_pending:
                continue
        orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                       "max_slippage_bps": SELL_SLIP_BPS})

    # --- probe sells: dump a landed probe at once ---------------------------
    for mint, selling in list(probes.items()):
        if len(orders) >= cap:
            break
        pos = state.positions.get(mint)
        if pos is None:
            continue
        if mint in pending_by_mint:
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": int(pos.token_amount),
                       "max_slippage_bps": SELL_SLIP_BPS})
        probes[mint] = True

    # --- entries and pyramid adds -------------------------------------------
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = 0
    for h in held.values():
        exposure += h.invested
    for mint in traded:
        if len(orders) >= cap:
            break
        if mint in probes or mint in pending_by_mint:
            continue
        tape = tapes.get(mint)
        if tape is None or tape.complete:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        h = held.get(mint)
        price = price_of(mint)
        if price is None:
            continue
        vq, vt = price
        rq = curve.real_quote_reserves
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if tape.entries >= MAX_ENTRIES or now - tape.last_exit < COOLDOWN:
                continue
            if not entry_signal(tape, now, rq):
                continue
            want = INITIAL
            max_buy = state.max_buy_lamports(mint)
            amount = min(want, max_buy, MAX_EXPOSURE - exposure)
            if amount > free - tx:
                amount = free - tx
            if amount < MIN_BUY:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx
            exposure += amount
            tape.entries += 1
            held[mint] = Held(now, amount, vq, vt)
            slots_left -= 1
            main_left -= 1
        else:
            # Pyramid into strength only: price at or above the last buy's,
            # position still open, room left under the stake.
            if h.exiting or h.invested >= STAKE - MIN_BUY:
                continue
            if price_up_bps(vq, vt, h.last_add_vq, h.last_add_vt) < 0:
                continue
            if flow(tape, now, WINDOW) < 0:
                continue
            max_buy = state.max_buy_lamports(mint)
            amount = min(ADD, STAKE - h.invested, max_buy, MAX_EXPOSURE - exposure)
            if amount > free - tx:
                amount = free - tx
            if amount < MIN_BUY:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx
            exposure += amount
            h.invested += amount
            h.last_add_vq, h.last_add_vt = vq, vt

    # --- guardrail pacing: probe round trips when the pace lags -------------
    # Wait until 5% of the window has elapsed before probing, so momentum
    # entries get the first chance to fill the coin/fill targets on their own;
    # probes are a backstop for the guardrails, not the strategy.
    if (len(probes) < MAX_PROBES and slots_left > 0 and first_time is not None
            and last_time is not None):
        pace = min(1.0, (last_time - first_time) / PACE_SECS)
        need_coins = pace >= 0.05 and len(my_coins) < int(TARGET_COINS * pace + 0.999)
        need_fills = pace >= 0.05 and my_fills < int(TARGET_FILLS * pace + 0.999)
        if need_coins or need_fills:
            min_rq = (PROBE * BPS) // state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(probes) >= MAX_PROBES:
                    break
                if mint in held or mint in probes or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < min_rq * 3 // 2:
                    continue
                if free < PROBE + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": PROBE,
                               "max_slippage_bps": BUY_SLIP_BPS})
                probes[mint] = False
                free -= PROBE + tx
                slots_left -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
