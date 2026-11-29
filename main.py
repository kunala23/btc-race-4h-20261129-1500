"""Dip-grid scalper for the BTC scalp race (agent-fun/bars-replay/v1).

Strategy, in one paragraph: the bot is a patient dip-buyer with two
independent books on the same single asset.  The MAIN book buys $100
slices whenever the price has fallen 12 bps below its anchor and sells a
slice only after a 50 bps rally from that anchor, so it accumulates
through declines and distributes into strength while staying almost
fully invested (up to $900) to harvest the market's drift.  The MICRO
book is a $100 sleeve that buys 5 bps dips off its own trailing anchor
and sells on a 5 bps recovery, re-arming its anchor every 15 bars if the
recovery has not come yet; it exists to keep the bot trading through
quiet, range-bound stretches, when the main book would otherwise sit
idle.  All arithmetic is integer math on the wire's scaled prices, all
state is a pure function of the bars seen so far, and the bot never
reads the clock, the environment, the network, or any file.

Money facts that shaped the parameters (measured on the frozen 24 h
dev window, 1,440 one-minute bars): a full-size round trip costs about
40 bps in fee, slippage and pool impact, while a $100 round trip costs
about 15 bps, so small slices are the only size that can trade often.
One-minute bars mean-revert weakly after sharp drops and drift up
about 1% a day, so buying dips and holding the recovery beats chasing
breakouts, and every classic trend rule (EMA cross, Donchian, RSI)
loses money net of costs on this window.  The two-book design is the
compromise that stays profitable while still trading: the main book
carries the P&L, the micro sleeve carries the trade count.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- money, in quote units (micro-USDC; $1 = 1_000_000) -------------------
SLICE = 100_000_000          # $100: the minimum buy, and the grid step
SELL_WORTH = 105_000_000     # $105: what a partial sale is sized to
SELL_ALL_BELOW = 110_000_000  # below this position value, sell everything
MAIN_CAP = 900_000_000       # $900: main book ceiling; $100 stays spare
MAX_SLIPPAGE_BPS = 300       # 3%: far above any 1-minute move; never binds

# --- main book: patient dip accumulation ----------------------------------
MAIN_BUY_BPS = 12            # buy a slice 12 bps below the anchor
MAIN_SELL_BPS = 50           # sell a slice 50 bps above the anchor

# --- micro book: frequent small round trips ------------------------------
MICRO_BUY_BPS = 5            # buy the sleeve 5 bps below its anchor
MICRO_SELL_BPS = 5           # sell it 5 bps above that anchor
MICRO_RESET_BARS = 15        # re-arm the sleeve anchor if no sale by then

BPS = 10_000
QTY_SCALE = 8
PRICE_SCALE = 5
QUOTE_SCALE = 6


def _qty_for_worth(worth_units, price):
    """Quantity of the asset worth `worth_units` at scaled `price`."""
    return worth_units * 10 ** (QTY_SCALE + PRICE_SCALE) // (price * 10 ** QUOTE_SCALE)


def _value_of(qty, price):
    """Quote units `qty` of the asset is worth at scaled `price`."""
    return qty * price * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class DipGridBot:
    """Two-book dip grid.  State is rebuilt from bars only."""

    def __init__(self):
        self.anchor = None       # main book anchor (scaled close)
        self.manchor = None      # micro book anchor (scaled close)
        self.micro_held = False  # whether the $100 sleeve is invested
        self.micro_since = -1    # bar index of the sleeve's buy

    def _buy(self):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": SLICE,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, state, price):
        """Sell one slice: everything if the position is near a slice."""
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        if qty <= 0:
            return None
        if _value_of(qty, price) <= SELL_ALL_BELOW:
            return {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        sell_qty = _qty_for_worth(SELL_WORTH, price)
        if sell_qty <= 0:
            return None
        if sell_qty > qty:
            sell_qty = qty
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": sell_qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        price = int(bar["c"])
        seq = state.seq

        if self.anchor is None:
            # First bar: plant both anchors, trade nothing yet.
            self.anchor = price
            self.manchor = price
            return []

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        position = _value_of(qty, price) if qty else 0
        cash = state.cash

        # The sleeve is one $100 slice; the rest of the position is the
        # main book.  Track the split in dollars, as the backtest did.
        micro_value = SLICE if self.micro_held else 0
        main_value = position - micro_value
        if main_value < 0:
            main_value = 0

        # 1. Micro book: sell on a recovery, or re-arm the anchor when
        #    the recovery has not come within the reset window.
        if self.micro_held:
            if price * BPS >= self.manchor * (BPS + MICRO_SELL_BPS):
                self.micro_held = False
                self.micro_since = -1
                order = self._sell(state, price)
                return [order] if order else []
            if seq - self.micro_since >= MICRO_RESET_BARS:
                self.manchor = price
                self.micro_since = seq

        # 2. Main book: sell a slice into a rally from the anchor.
        if main_value >= SLICE and price * BPS >= self.anchor * (BPS + MAIN_SELL_BPS):
            self.anchor = price
            if position <= SELL_ALL_BELOW:
                # The sale empties the whole position, sleeve included.
                self.micro_held = False
                self.micro_since = -1
            order = self._sell(state, price)
            return [order] if order else []

        # 3. Flat (or near-flat): let the main anchor trail the price
        #    up, so pullback buys keep firing through a rally instead
        #    of going dormant at a stale low anchor.
        if main_value < SLICE and price > self.anchor:
            self.anchor = price

        # 4. Main book: buy a slice on a dip below the anchor.
        if main_value < MAIN_CAP and cash >= SLICE:
            if price * BPS <= self.anchor * (BPS - MAIN_BUY_BPS):
                self.anchor = price
                return [self._buy()]

        # 5. Micro book: buy the sleeve on a dip below its anchor.
        if not self.micro_held and cash >= SLICE:
            if price * BPS <= self.manchor * (BPS - MICRO_BUY_BPS):
                self.manchor = price
                self.micro_held = True
                self.micro_since = seq
                return [self._buy()]

        # 6. Sleeve empty: let its anchor trail the price up.
        if not self.micro_held and price > self.manchor:
            self.manchor = price

        return []


BOT = DipGridBot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
