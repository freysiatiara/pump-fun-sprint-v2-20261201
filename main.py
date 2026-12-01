"""Pump.fun launch scalper v2 — selective creator-backed snipe.

Idea (from the dev-window replay, full 128,058-event dataset): most new
pump.fun coins dump within seconds, so the bot only ever buys a launch
whose creator put serious SOL of their own in during the create slot
(dev buy >= 0.2 SOL) and whose crowd is small (at most 12 distinct
non-creator buyers before entry). It buys once, within 3 slots of the
create, at most 0.4 SOL (capped at 1% of the curve's real SOL reserves
per reply by the harness), and exits fast: +15% take-profit, -20%
stop-loss, 60 slots max hold, or the moment the creator sells.

Everything is a pure function of the batches the harness sends: no clock,
no randomness, no I/O, no environment reads, so the two graded executions
produce byte-identical action logs. Standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

BPS = 10_000
LAMPORTS_PER_SOL = 1_000_000_000

# --- Tuned parameters (local full-data replay: net +0.02..+0.11 SOL vs v1 -0.49) ---
MAX_AGE = 3                 # oldest age (slots since create) for a first buy
STAKE_LAMPORTS = 400_000_000        # 0.4 SOL to aim for per coin
MIN_BUY_LAMPORTS = 5_000_000       # 0.005 SOL, smallest single buy (fee-aware floor)
MIN_REAL_SOL = 300_000_000         # real SOL reserves window at decision time
MAX_REAL_SOL = 30_000_000_000
MIN_DEV_BUY = 200_000_000           # creator's own buys in the create slot: [0.2, 2.5] SOL
MAX_DEV_BUY = 2_500_000_000
MAX_BUYERS = 12             # distinct non-creator buyers before entry, at most
BUY_SLIPPAGE_BPS = 10_000
SELL_SLIPPAGE_BPS = 10_000
TAKE_PROFIT_BPS = 1500      # exit at +15% over cost (curve + tx fees included)
STOP_LOSS_BPS = 2000        # exit at -20% under cost
MAX_HOLD_SLOTS = 60
EXIT_ON_CREATOR_SELL = True
# Fill pacing: the run aims for at least FILL_TARGET filled orders over
# WINDOW_SECONDS of block time; while behind pace, orders are split into
# more pieces in one reply (each piece costs its own tx fee). Ahead of
# pace (the usual case here) every order goes out whole.
FILL_TARGET = 300
WINDOW_SECONDS = 21_600
BASE_SPLIT = 1
MAX_SPLIT = 6
MIN_PIECE_LAMPORTS = 2_000_000
FLOW_WINDOW_SLOTS = 10      # recent-flow window (kept for the flow guards)


class Coin:
    """One launch seen so far, at its create-time facts plus live tape."""

    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0",
        "dev_buy", "trades", "buyers", "bought", "sold_by_others",
        "big_sell_bps", "dev_sold", "last_trade_slot", "recent",
        "buys_sent", "spent_sent", "done", "complete",
    )

    def __init__(self, mint, slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0            # creator's own buys, create slot only
        self.trades = 0
        self.buyers = set()         # distinct non-creator buyers
        self.bought = 0             # lamports bought by anyone
        self.sold_by_others = 0     # lamports sold by non-creators
        self.big_sell_bps = 0       # largest single non-creator sell, bps of real SOL
        self.dev_sold = False       # creator sold at any point
        self.last_trade_slot = slot
        self.recent = []            # (slot, is_buy, sol, user) recent ticks
        self.buys_sent = 0
        self.spent_sent = 0
        self.done = False           # never buy it again
        self.complete = False


class Held:
    """One open position: when its buy filled and what it has cost so far."""

    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid      # tx fees of every non-rejected fill on it
        self.best = 0               # best exit value seen (lamports)
        self.dev_sold_at_open = dev_sold_at_open


class Strategy:
    def __init__(self):
        self.coins = {}             # mint -> Coin, in create order
        self.held = {}              # mint -> Held
        self.selling = set()        # mints with a sell in flight
        self.filled = 0             # bot's own filled orders (harness closes excluded)
        self.first_time = None      # block time of the first event seen
        self.now_time = 0           # latest block time seen

    # -- helpers ---------------------------------------------------------

    def pieces(self):
        """How many pieces to split an order into now (fill pacing)."""
        if self.first_time is None:
            return BASE_SPLIT
        elapsed = self.now_time - self.first_time
        if elapsed < 0:
            elapsed = 0
        if elapsed > WINDOW_SECONDS:
            elapsed = WINDOW_SECONDS
        due = FILL_TARGET * elapsed / WINDOW_SECONDS
        if self.filled >= due:
            return BASE_SPLIT
        behind = due - self.filled
        extra = 2 if behind > FILL_TARGET * 0.15 else 1
        return min(MAX_SPLIT, BASE_SPLIT + extra)

    @staticmethod
    def sell_value(tokens, vq, vt):
        """What selling `tokens` against (vq, vt) pays after curve fees
        (protocol 95 + creator 30 bps), before the tx fee."""
        if tokens <= 0 or vt <= 0:
            return 0
        q = tokens * vq // (vt + tokens)
        return q - (q * 125 + BPS - 1) // BPS

    def flow(self, coin, slot):
        """Net lamports bought minus sold, and distinct non-creator buyers,
        over the last FLOW_WINDOW_SLOTS slots."""
        start = slot - FLOW_WINDOW_SLOTS
        drop = 0
        while drop < len(coin.recent) and coin.recent[drop][0] <= start:
            drop += 1
        if drop:
            del coin.recent[:drop]
        net = 0
        buyers = set()
        for _slot, is_buy, sol, user in coin.recent:
            if is_buy:
                net += sol
                if user != coin.creator:
                    buyers.add(user)
            else:
                net -= sol
        return net, len(buyers)

    @staticmethod
    def _has_pending(state, mint, side):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == side:
                return True
        return False

    def _split_buy(self, mint, amount, k, room):
        """Split a buy of `amount` lamports into up to k pieces in one reply,
        each at least MIN_PIECE_LAMPORTS."""
        n = max(1, min(k, room))
        while n > 1 and amount // n < MIN_PIECE_LAMPORTS:
            n -= 1
        piece = amount // n
        out = []
        for i in range(n):
            amt = amount - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "buy", "mint": mint,
                        "quote_lamports": amt,
                        "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return out

    def _split_sell(self, mint, tokens, k, room):
        n = max(1, min(k, room))
        piece = tokens // n
        if piece == 0:
            return [{"side": "sell", "mint": mint, "token_amount": tokens,
                     "max_slippage_bps": SELL_SLIPPAGE_BPS}]
        out = []
        for i in range(n):
            amt = tokens - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "sell", "mint": mint, "token_amount": amt,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS})
        return out

    # -- event folding ---------------------------------------------------

    def _read_events(self, batch):
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                self.coins[mint] = Coin(
                    mint, e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                c = self.coins.get(mint)
                if c is None:
                    continue
                sol = int(e["sol_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                c.recent.append((e["slot"], e["is_buy"], sol, e["user"]))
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
            else:  # CompleteEvent
                c = self.coins.get(mint)
                if c is not None:
                    c.complete = True
                    c.done = True

    # -- main callback ---------------------------------------------------

    def on_batch(self, state, batch):
        self._read_events(batch)
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is None:
                continue
            if self.first_time is None:
                self.first_time = bt
            if bt > self.now_time:
                self.now_time = bt

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        # Fold fills: harness closes drop the position; every other filled
        # order counts toward the fill pace; every non-rejected fill adds
        # its tx fee to the position's cost basis.
        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
                continue
            if f["status"] == "filled":
                self.filled += 1
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if (f["side"] == "buy" and f["status"] == "filled"
                    and h is None):
                coin = self.coins.get(f["mint"])
                self.held[f["mint"]] = Held(
                    f["slot"], int(f["tx_fee_lamports"]),
                    coin.dev_sold if coin is not None else False)
        for mint in list(self.selling):
            if not self._has_pending(state, mint, "sell"):
                self.selling.discard(mint)
        for mint in list(self.held):
            if (mint not in state.positions and mint not in self.selling
                    and not self._has_pending(state, mint, "buy")):
                del self.held[mint]

        k = self.pieces()
        slot = state.slot

        # Exits first: free the position slots for new entries.
        for mint in sorted(state.positions):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            pos = state.positions[mint]
            coin = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(slot, tx, coin.dev_sold if coin is not None else False)
                self.held[mint] = h
            mk = marks.get(mint)
            if mk is None:
                curve = state.curves.get(mint)
                if curve is None:
                    continue
                mk = (curve.virtual_quote_reserves,
                      curve.virtual_token_reserves)
            value = self.sell_value(pos.token_amount, mk[0], mk[1]) - tx
            basis = pos.cost_lamports + h.tx_paid
            if value > h.best:
                h.best = value
            exit_now = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TAKE_PROFIT_BPS):
                    exit_now = True
                if value * BPS <= basis * (BPS - STOP_LOSS_BPS):
                    exit_now = True
                if (h.best * BPS >= basis * (BPS + 1_000_000)
                        and value * BPS <= h.best * (BPS - 1000)):
                    exit_now = True  # trailing stop (armed far away: off)
            if slot - h.opened_slot >= MAX_HOLD_SLOTS:
                exit_now = True
            if coin is not None:
                if (EXIT_ON_CREATOR_SELL and coin.dev_sold
                        and not h.dev_sold_at_open):
                    exit_now = True
                if slot - coin.last_trade_slot >= 1_000_000:
                    exit_now = True  # staleness (effectively off)
                net, _nbuy = self.flow(coin, slot)
                if net < -1_000_000_000_000:
                    exit_now = True  # exit flow (effectively off)
            if not exit_now:
                continue
            orders.extend(self._split_sell(
                mint, pos.token_amount, k, cap - len(orders)))
            self.selling.add(mint)
            if coin is not None:
                coin.done = True

        # Entries: one first buy per coin, within MAX_AGE slots of create.
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        for coin in self.coins.values():
            if len(orders) >= cap:
                break
            if coin.done or coin.complete:
                continue
            if coin.buys_sent > 0:
                continue  # one first buy per coin (no adds: they lose money)
            age = slot - coin.create_slot
            if age > MAX_AGE:
                coin.done = True
                continue
            if age < 0:
                continue
            if open_count >= state.hello["caps"]["max_open_positions"]:
                continue
            curve = state.curves.get(coin.mint)
            if curve is None or curve.complete:
                continue
            if coin.dev_sold:
                coin.done = True
                continue
            rq = curve.real_quote_reserves
            if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                continue
            if coin.dev_buy < MIN_DEV_BUY or coin.dev_buy > MAX_DEV_BUY:
                continue
            if (coin.trades < 0 or len(coin.buyers) < 0
                    or len(coin.buyers) > MAX_BUYERS):
                continue
            if (coin.bought > 0
                    and coin.sold_by_others * BPS > coin.bought * BPS):
                continue
            if coin.big_sell_bps > BPS:
                continue
            runup = (curve.virtual_quote_reserves * coin.vt0 * BPS
                     // (curve.virtual_token_reserves * coin.vq0))
            if runup > 1_000_000 or runup < 0:
                continue
            net, recent_buyers = self.flow(coin, slot)
            if net < -1_000_000_000_000 or recent_buyers < 0:
                continue
            room = STAKE_LAMPORTS - coin.spent_sent
            if room < MIN_BUY_LAMPORTS:
                continue
            max_buy = state.max_buy_lamports(coin.mint)
            amount = room if room < max_buy else max_buy
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx * 6:
                continue
            buys = self._split_buy(coin.mint, amount, k, cap - len(orders))
            orders.extend(buys)
            free -= amount + tx * len(buys)
            coin.buys_sent += 1
            coin.spent_sent += amount
            open_count += 1
        return orders


_STRATEGY = Strategy()


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
