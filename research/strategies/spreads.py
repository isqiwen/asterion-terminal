"""Multi-leg industrial chain processing-margin statistical arbitrage strategies."""
from decimal import Decimal, ROUND_DOWN

import numpy as np

from asterion_strategy import WEIGHT_STEP, AlignedPortfolio, ou_half_life


def _product_code(symbol: str) -> str:
    tail = symbol.split("/")[1] if "/" in symbol else symbol
    chars = []
    for ch in tail:
        if ch.isalpha():
            chars.append(ch.lower())
        else:
            break
    return "".join(chars)


class _ChainMarginSpread(AlignedPortfolio):
    """Base class for fixed-stoichiometry multi-leg processing-margin mean reversion.

    Sizes legs by notional `nu_k * P_k` within `gross_weight` so contract lot
    sizing `Equity * w_k / (mult_k * P_k)` holds physical tonnage proportional
    to `nu_k` across exchanges with differing contract multipliers.
    """
    params = {
        "window": 40,
        "rebalance": 1,
        "entry_z": 2.0,
        "exit_z": 0.5,
        "stop_z": 4.0,
        "max_half_life": 0.0,
        "gross_weight": 0.6,
    }
    leg_groups: tuple[tuple[tuple[str, ...], float], ...] = ()

    def __init__(self, **values):
        super().__init__(**values)
        p = self.params
        if (
            p["window"] < 5
            or not 0 <= p["exit_z"] < p["entry_z"]
            or (p["stop_z"] != 0 and p["stop_z"] <= p["entry_z"])
            or p["max_half_life"] < 0
            or p["gross_weight"] <= 0
        ):
            raise ValueError("invalid chain margin spread parameters")
        self.need = p["window"] + 1
        self.side = 0

    def _resolve_stoichiometry(self, symbols: tuple[str, ...] | list[str]) -> list[tuple[str, float]]:
        n_legs = len(self.leg_groups)
        if len(symbols) != n_legs:
            raise ValueError(f"{type(self).__name__} requires exactly {n_legs} symbols")
        by_code = {}
        matched = []
        used = set()
        for sym in symbols:
            by_code.setdefault(_product_code(sym), []).append(sym)
        for aliases, ratio in self.leg_groups:
            found = None
            for code in aliases:
                candidates = [s for s in by_code.get(code, ()) if s not in used]
                if len(candidates) == 1:
                    found = candidates[0]
                    break
            if found is None:
                matched = []
                break
            used.add(found)
            matched.append((found, ratio))
        if len(matched) == n_legs:
            return matched
        return [(sym, ratio) for sym, (_, ratio) in zip(symbols, self.leg_groups)]

    def on_bars(self, ctx, bars):
        self._resolve_stoichiometry(ctx.symbols)
        super().on_bars(ctx, bars)

    def allocate(self, data):
        p = self.params
        symbols = list(data.keys())
        legs = self._resolve_stoichiometry(symbols)
        closes = {}
        for sym, _ in legs:
            arr = data[sym]["close"]
            if not (np.all(np.isfinite(arr)) and np.all(arr > 0)):
                self.side = 0
                return {s: 0.0 for s in symbols}
            closes[sym] = arr

        margin = np.zeros(len(closes[legs[0][0]]), dtype=float)
        for sym, ratio in legs:
            margin = margin + ratio * closes[sym]

        # Score current margin against the prior window so a regime break cannot mask stop_z.
        base = margin[-p["window"] - 1 : -1]
        if np.all(np.isfinite(base)) and np.isfinite(margin[-1]):
            sigma = float(np.std(base, ddof=1))
            z = (float(margin[-1]) - float(np.mean(base))) / sigma if sigma > 0.0 else 0.0
        else:
            z = np.nan

        side = self.side
        if not np.isfinite(z):
            side = 0
        elif p["stop_z"] > 0 and abs(z) >= p["stop_z"]:
            side = 0
        elif side == 0:
            allow = True
            if p["max_half_life"] > 0:
                hl = float(ou_half_life(margin, p["window"])[-1])
                allow = np.isfinite(hl) and hl <= p["max_half_life"]
            if allow and z <= -p["entry_z"]:
                side = 1
            elif allow and z >= p["entry_z"]:
                side = -1
        elif (side > 0 and z >= -p["exit_z"]) or (side < 0 and z <= p["exit_z"]):
            side = 0
        self.side = side
        if side == 0:
            return {s: 0.0 for s in symbols}

        notional = {sym: side * ratio * float(closes[sym][-1]) for sym, ratio in legs}
        total_abs = sum(abs(v) for v in notional.values())
        if total_abs <= 0.0 or not np.isfinite(total_abs):
            self.side = 0
            return {s: 0.0 for s in symbols}
        scale = p["gross_weight"] / total_abs
        return {
            sym: float(Decimal(str(notional[sym] * scale)).quantize(WEIGHT_STEP, rounding=ROUND_DOWN))
            for sym in symbols
        }


# Girma & Paulson (1999), "Risk Arbitrage Opportunities in Petroleum Futures Spreads", JFM 19(8), 931-955: https://doi.org/10.1002/(SICI)1096-9934(199912)19:8<931::AID-FUT5>3.0.CO;2-L
# Gatev, Goetzmann & Rouwenhorst (2006), "Pairs Trading: Performance of a Relative-Value Arbitrage Rule", RFS 19(3), 797-827: https://doi.org/10.1093/rfs/hhj020
# Adaptation: blast-furnace steelmaking margin `P_steel - 1.6 * P_i - 0.5 * P_j` (`rb`/`hc`, `i`, `j`) with stoichiometric notional weights.
class VirtualSteelMargin(_ChainMarginSpread):
    """Blast-furnace virtual steel mill margin (`rb - 1.6*i - 0.5*j`) mean reversion."""
    leg_groups = ((("rb", "hc"), 1.0), (("i",), -1.6), (("j",), -0.5))


# Simon (1999), "The Soybean Crush Spread: Empirical Evidence and Trading Strategies", JFM 19(3), 271-289: https://doi.org/10.1002/(SICI)1096-9934(199905)19:3<271::AID-FUT2>3.0.CO;2-B
# Girma & Paulson (1999), "Risk Arbitrage Opportunities in Petroleum Futures Spreads", JFM 19(8), 931-955.
# Adaptation: DCE oilseed crushing yield `0.785 * P_m + 0.185 * P_y - P_bean` (`m`, `y`, `b`/`a`) with stoichiometric notional weights.
class SoyCrushMargin(_ChainMarginSpread):
    """Soybean crushing gross margin (`0.785*m + 0.185*y - b`) mean reversion."""
    leg_groups = ((("m",), 0.785), (("y",), 0.185), (("b", "a"), -1.0))


# Girma & Paulson (1999), "Risk Arbitrage Opportunities in Petroleum Futures Spreads", JFM 19(8), 931-955.
# Gatev, Goetzmann & Rouwenhorst (2006), "Pairs Trading: Performance of a Relative-Value Arbitrage Rule", RFS 19(3), 797-827.
# Adaptation: methanol-to-olefins synthesis margin `P_olefin - 3.0 * P_ma` (`pp`/`l`, `ma`) with stoichiometric notional weights.
class MtoSpread(_ChainMarginSpread):
    """Methanol-to-olefins processing margin (`pp - 3.0*ma`) mean reversion."""
    leg_groups = ((("pp", "l"), 1.0), (("ma",), -3.0))
