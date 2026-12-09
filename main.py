"""Deterministic momentum-flow paper bot for agent-fun/replay/v2.

Run: python3 -P -s main.py. All monetary sizing uses integer lamports;
only tape flow, price ratios and estimated liquidation values use floats.
"""

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import makefun_bot


SOL = 1_000_000_000
TAPE_SLOTS = 300
STALE_TAPE_SLOTS = 3000
PRUNE_EVERY_BATCHES = 256
FLOW_WINDOW_SLOTS = 40
MIN_AGE_SLOTS = 400
MIN_RESERVE_LAMPORTS = 2 * SOL
MAX_RESERVE_LAMPORTS = 60 * SOL
EXIT_COOLDOWN_SLOTS = 150
MAX_ENTRIES_PER_MINT = 2
MAX_MAIN_POSITIONS = 4
MAX_EXPOSURE_LAMPORTS = 6 * SOL
MIN_NET_FLOW_SOL = 1.0
MIN_BUY_TRADES = 3
MIN_DISTINCT_BUYERS = 5
MIN_PRICE_GAIN = 0.05
MAX_PRICE_GAIN = 1.50
MIN_HIGH_FRACTION = 0.95
MAX_BUYER_SHARE = 0.60
FIRST_BUY_LAMPORTS = 50_000_000
MIN_BUY_LAMPORTS = 10_000_000
PYRAMID_BUY_LAMPORTS = 200_000_000
MAX_STAKE_LAMPORTS = 2 * SOL
PYRAMID_MIN_VALUE_FRACTION = 0.90
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000
CLOSE_FEE_BPS = 125
STOP_LOSS_FRACTION = 0.80
TRAIL_ARM_FRACTION = 1.05
TRAIL_RETAIN_FRACTION = 0.70
MAX_HOLD_SLOTS = 1500
BIG_SELL_LAMPORTS = 1_500_000_000
FLOW_FADE_WINDOW_SLOTS = 15
FLOW_FADE_NET_SOL = -0.5
PROBE_BUY_LAMPORTS = 12_000_000
PROBE_MIN_RESERVE_LAMPORTS = 3 * SOL
PROBE_TARGET_COINS = 25
PROBE_PACING_SLOTS = 40000


@dataclass
class Tape:
    created_slot: int | None
    last_trade_slot: int
    # (slot, SOL amount, is_buy, user, post-trade curve price)
    trades: deque = field(default_factory=deque)

    def prune(self, slot):
        cutoff = slot - TAPE_SLOTS
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()


@dataclass
class HoldingTrack:
    invested: int
    entry_slot: int
    peak_close_value: float
    last_buy_price: float
    probe: bool = False


@dataclass
class Decision:
    mint: str
    side: str
    kind: str
    quote: int
    price: float
    slot: int


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value(curve, position, tx_fee):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    gross = (position.token_amount * curve.virtual_quote_reserves
             / (curve.virtual_token_reserves + position.token_amount))
    return gross * (1 - CLOSE_FEE_BPS / 10000) - tx_fee


def flow_stats(tape, slot, price):
    """Use a pre-window price when available, otherwise its first trade."""
    start = slot - FLOW_WINDOW_SLOTS
    midpoint = slot - FLOW_WINDOW_SLOTS // 2
    baseline = None
    first = None
    high = price
    net = old_net = new_net = buy_sol = 0.0
    buy_count = 0
    buyers = {}
    for trade_slot, sol, is_buy, user, trade_price in tape.trades:
        if trade_slot <= start:
            baseline = trade_price
        if trade_slot < start:
            continue
        if first is None:
            first = trade_price
        high = max(high, trade_price)
        signed = sol if is_buy else -sol
        net += signed
        if trade_slot >= midpoint:
            new_net += signed
        else:
            old_net += signed
        if is_buy:
            buy_count += 1
            buy_sol += sol
            buyers[user] = buyers.get(user, 0.0) + sol
    baseline = baseline if baseline is not None else first
    gain = price / baseline - 1 if baseline and baseline > 0 else 0.0
    largest_share = max(buyers.values(), default=0.0) / buy_sol if buy_sol else 1.0
    signal = (
        net >= MIN_NET_FLOW_SOL
        and buy_count >= MIN_BUY_TRADES
        and len(buyers) >= MIN_DISTINCT_BUYERS
        and MIN_PRICE_GAIN <= gain <= MAX_PRICE_GAIN
        and price >= MIN_HIGH_FRACTION * high
        and new_net >= old_net
        and largest_share <= MAX_BUYER_SHARE
    )
    return net, signal


class MomentumBot:
    def __init__(self):
        self.first_slot = None
        self.batch_count = 0
        self.tapes = {}
        self.holdings = {}
        self.decisions = {}
        self.entries = {}
        self.last_exit = {}
        self.bought_coins = set()
        self.round_trip_coins = set()

    def update_fills(self, state, batch):
        for fill in batch.get("fills", []):
            decision = self.decisions.pop(fill["client_id"], None)
            if fill["status"] != "filled":
                continue
            mint = fill["mint"]
            if fill["side"] == "buy":
                quote = int(fill.get("quote_lamports", decision.quote if decision else 0))
                if quote >= MIN_BUY_LAMPORTS:
                    self.bought_coins.add(mint)
                track = self.holdings.get(mint)
                price = decision.price if decision else curve_price(state.curves.get(mint))
                if track is None:
                    track = HoldingTrack(
                        0, int(fill.get("slot", state.slot)), 0.0, price,
                        probe=decision is not None and decision.kind == "probe",
                    )
                    self.holdings[mint] = track
                    self.entries[mint] = self.entries.get(mint, 0) + 1
                track.invested += quote
                track.last_buy_price = price
            else:
                self.last_exit[mint] = int(fill.get("slot", state.slot))
                if mint in self.bought_coins:
                    self.round_trip_coins.add(mint)

        # Account snapshots are authoritative, including automatic harness exits.
        for mint in list(self.holdings):
            if mint not in state.positions:
                del self.holdings[mint]
                self.last_exit[mint] = max(self.last_exit.get(mint, -1), state.slot)
        for mint, position in state.positions.items():
            track = self.holdings.get(mint)
            if track is None:
                self.holdings[mint] = HoldingTrack(
                    position.cost_lamports, state.slot, 0.0,
                    curve_price(state.curves.get(mint)),
                )
            else:
                track.invested = max(track.invested, position.cost_lamports)

    def update_tapes(self, state, batch, protected):
        traded = set()
        for event in batch.get("events", []):
            kind = event["event"]
            if kind not in ("CreateEvent", "TradeEvent"):
                continue
            mint = event["mint"]
            curve = state.curves[mint]
            tape = self.tapes.get(mint)
            if tape is None:
                tape = Tape(curve.created_slot, event["slot"])
                self.tapes[mint] = tape
            if kind == "CreateEvent":
                tape.created_slot = event["slot"]
                continue
            vt = int(event["virtual_token_reserves"])
            price = int(event["virtual_quote_reserves"]) / vt if vt > 0 else 0.0
            tape.trades.append((
                event["slot"], int(event["sol_amount"]) / SOL,
                event["is_buy"], event["user"], price,
            ))
            tape.last_trade_slot = event["slot"]
            traded.add(mint)

        for mint in traded | set(state.positions):
            if mint in self.tapes:
                self.tapes[mint].prune(state.slot)
        if self.batch_count % PRUNE_EVERY_BATCHES == 0:
            for mint, tape in list(self.tapes.items()):
                if mint not in protected and state.slot - tape.last_trade_slot > STALE_TAPE_SLOTS:
                    del self.tapes[mint]
                else:
                    tape.prune(state.slot)
        return traded

    def on_batch(self, state, batch):
        if self.first_slot is None:
            self.first_slot = state.slot
        self.batch_count += 1
        self.update_fills(state, batch)

        pending_buys = set()
        pending_sells = set()
        exposure = sum(p.cost_lamports for p in state.positions.values())
        for pending in state.pending.values():
            order = pending.order
            if order["side"] == "buy":
                pending_buys.add(order["mint"])
                exposure += int(order["quote_lamports"])
            else:
                pending_sells.add(order["mint"])
        committed = set(state.positions) | pending_buys
        traded = self.update_tapes(state, batch, committed | pending_sells)
        probes = {mint for mint, track in self.holdings.items() if track.probe}
        probes.update(d.mint for cid, d in self.decisions.items()
                      if cid in state.pending and d.kind == "probe")
        main_committed = committed - probes
        caps = state.hello["caps"]
        main_limit = min(MAX_MAIN_POSITIONS, max(0, caps["max_open_positions"] - 1))
        order_limit = caps["max_orders_per_batch"]
        tx_fee = state.tx_fee_lamports()
        cash = state.free_cash_lamports()
        orders = []

        def sell(mint, position):
            nonlocal cash
            if mint in pending_sells or len(orders) >= order_limit or cash < tx_fee:
                return False
            cid = state.client_id()
            orders.append({
                "client_id": cid, "side": "sell", "mint": mint,
                "token_amount": position.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            self.decisions[cid] = Decision(mint, "sell", "exit", 0, 0.0, state.slot)
            pending_sells.add(mint)
            cash -= tx_fee
            return True

        def buy(mint, quote, kind):
            nonlocal cash, exposure
            if (quote < MIN_BUY_LAMPORTS or len(orders) >= order_limit
                    or mint in pending_buys or mint in pending_sells
                    or cash < quote + tx_fee
                    or exposure + quote > MAX_EXPOSURE_LAMPORTS
                    or (mint not in committed and len(committed) >= caps["max_open_positions"])):
                return False
            cid = state.client_id()
            orders.append({
                "client_id": cid, "side": "buy", "mint": mint,
                "quote_lamports": quote, "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.decisions[cid] = Decision(
                mint, "buy", kind, quote, curve_price(state.curves[mint]), state.slot,
            )
            cash -= quote + tx_fee
            exposure += quote
            pending_buys.add(mint)
            committed.add(mint)
            if kind == "probe":
                probes.add(mint)
            else:
                main_committed.add(mint)
            return True

        # Exits take priority; neither anticipated proceeds nor slots are reused.
        big_sells = {
            event["mint"] for event in batch.get("events", [])
            if event["event"] == "TradeEvent" and not event["is_buy"]
            and event["mint"] in state.positions
            and int(event["sol_amount"]) >= BIG_SELL_LAMPORTS
        }
        values = {}
        for mint in sorted(state.positions):
            position = state.positions[mint]
            curve = state.curves.get(mint)
            track = self.holdings[mint]
            value = close_value(curve, position, tx_fee)
            values[mint] = value
            track.peak_close_value = max(track.peak_close_value, value)
            stop = value <= STOP_LOSS_FRACTION * position.cost_lamports
            trailing = (track.peak_close_value >= TRAIL_ARM_FRACTION * position.cost_lamports
                        and value <= TRAIL_RETAIN_FRACTION * track.peak_close_value)
            expired = state.slot - track.entry_slot >= MAX_HOLD_SLOTS
            flow_exit = False
            if not track.probe:
                tape = self.tapes.get(mint)
                recent_net = sum(
                    sol if is_buy else -sol
                    for trade_slot, sol, is_buy, user, price in tape.trades
                    if state.slot - FLOW_FADE_WINDOW_SLOTS <= trade_slot <= state.slot
                ) if tape is not None else 0.0
                flow_exit = (
                    mint in big_sells
                    or (recent_net < FLOW_FADE_NET_SOL and value < position.cost_lamports)
                )
            exit_signal = track.probe or stop or trailing or expired or flow_exit
            if curve is not None and not curve.complete and exit_signal:
                sell(mint, position)

        stats = {}
        for mint in sorted(traded):
            curve = state.curves[mint]
            price = curve_price(curve)
            stats[mint] = flow_stats(self.tapes[mint], state.slot, price)
            if (mint in committed or mint in pending_sells or curve.complete or price <= 0
                    or len(main_committed) >= main_limit
                    or self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT
                    or state.slot - self.last_exit.get(mint, -EXIT_COOLDOWN_SLOTS) < EXIT_COOLDOWN_SLOTS
                    or not MIN_RESERVE_LAMPORTS <= curve.real_quote_reserves <= MAX_RESERVE_LAMPORTS
                    or (curve.created_slot is not None
                        and state.slot - curve.created_slot < MIN_AGE_SLOTS)):
                continue
            if stats[mint][1]:
                buy(mint, min(FIRST_BUY_LAMPORTS, state.max_buy_lamports(mint)), "entry")

        for mint in sorted(set(state.positions) & traded):
            track = self.holdings[mint]
            curve = state.curves[mint]
            position = state.positions[mint]
            if (track.probe or curve.complete or mint in pending_buys or mint in pending_sells
                    or curve_price(curve) < track.last_buy_price
                    or stats[mint][0] < 0
                    or values[mint] < PYRAMID_MIN_VALUE_FRACTION * position.cost_lamports
                    or track.invested >= MAX_STAKE_LAMPORTS):
                continue
            quote = min(PYRAMID_BUY_LAMPORTS, state.max_buy_lamports(mint),
                        MAX_STAKE_LAMPORTS - track.invested)
            buy(mint, quote, "pyramid")

        elapsed = max(0, state.slot - self.first_slot)
        target = min(PROBE_TARGET_COINS, elapsed * PROBE_TARGET_COINS // PROBE_PACING_SLOTS)
        if not probes and target - len(self.bought_coins) >= 1:
            for mint in sorted(traded):
                curve = state.curves[mint]
                if (mint in committed or mint in pending_sells or mint in self.bought_coins
                        or curve.complete or curve_price(curve) <= 0
                        or curve.real_quote_reserves < PROBE_MIN_RESERVE_LAMPORTS
                        or self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT
                        or state.slot - self.last_exit.get(mint, -EXIT_COOLDOWN_SLOTS) < EXIT_COOLDOWN_SLOTS):
                    continue
                if buy(mint, min(PROBE_BUY_LAMPORTS, state.max_buy_lamports(mint)), "probe"):
                    break
        return orders


def on_batch(state, batch):
    # Keep strategy lifetime identical to BotState lifetime, even for in-process tests.
    if not hasattr(state, "_momentum_bot"):
        state._momentum_bot = MomentumBot()
    return state._momentum_bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
