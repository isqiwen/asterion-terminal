"""Band reversion on one contract or dominant series."""
import math

from asterion_strategy import Strategy, price_units, side_lots


# Bollinger (2001), "Bollinger on Bollinger Bands", McGraw-Hill.
# Adaptation: enter against population-standard-deviation band breaches and exit on returning to the trailing mean.
class Reversion(Strategy):
    """Short from a close more than `width` standard deviations above the mean
    of the last `window` closes, long from one as far below it; the side is
    given up when a close returns to the mean."""
    params = {"window": 20, "width": 2.0, "lots": 1, "sides": "both"}

    def __init__(self, **values):
        super().__init__(**values)
        if self.params["window"] >= 1:
            self.history_limit = max(2, self.params["window"])
        self.side = {}

    def ready(self, ctx):
        need = self.params["window"]
        return all(len(ctx.history(symbol, "close", need)) == need for symbol in ctx.symbols)

    def on_bar(self, ctx, bar):
        p = self.params
        window, width = p["window"], p["width"]
        if window < 2 or width <= 0:
            raise ValueError("a band needs a window of two bars or more and a positive width")
        closes = price_units(ctx.history(bar.symbol, "close", window))
        if len(closes) < window:
            return
        # Statistics of the window relative to its first close, so that large
        # prices keep their small changes.
        values = [float(close - closes[0]) for close in closes]
        mean = sum(values) / window
        deviation = math.sqrt(max(sum(value * value for value in values) / window - mean * mean, 0.0))
        distance = values[-1] - mean
        side = self.side.get(bar.symbol, 0)
        if distance > width * deviation:
            side = -1
        elif distance < -width * deviation:
            side = 1
        elif (side > 0 and distance >= 0) or (side < 0 and distance <= 0):
            side = 0
        self.side[bar.symbol] = side
        ctx.target(bar.symbol, side_lots(side, p["lots"], p["sides"]))
