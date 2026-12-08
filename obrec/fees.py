"""Fee schedules.

Crypto venues charge basis points of notional. Polymarket does not: it charges
a **price-shaped** fee on takers only,

    fee = shares x rate x price^e x (1 - price)^e        (e = 1 today)

and **makers are never charged**. That asymmetry is exactly why a passive
complete-set maker can look free, and why the taker leg you are forced into
when one side of your set fills alone is what actually costs money.

Rates below are published base/retail rates, not your personal tier. Every
value can be overridden on the command line; the backtester prints the
schedule it used so a result can never quietly depend on a stale default.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Published base rates (bps of notional) unless noted.
VENUE_FEES: dict[str, dict] = {
    # spot, retail tier-0, no BNB discount
    "binance": {"maker_bps": 10.0, "taker_bps": 10.0},
    # perpetuals, Lv1 retail
    "okx": {"maker_bps": 2.0, "taker_bps": 5.0},
    # perps, base tier
    "hyperliquid": {"maker_bps": 1.5, "taker_bps": 4.5},
    # prediction market: maker 0, taker price-shaped. 0.00 unless the market
    # is fee-enabled; --poly-fee-rate overrides with the market's own rate.
    "polymarket": {"maker_bps": 0.0, "taker_bps": 0.0, "poly_rate": 0.0},
}


@dataclass
class FeeSchedule:
    venue: str
    maker_bps: float = 0.0
    taker_bps: float = 0.0
    poly_rate: float = 0.0
    poly_exponent: float = 1.0

    @classmethod
    def for_venue(
        cls,
        venue: str,
        *,
        maker_bps: float | None = None,
        taker_bps: float | None = None,
        poly_rate: float | None = None,
        poly_exponent: float | None = None,
    ) -> "FeeSchedule":
        base = dict(VENUE_FEES.get(venue, {"maker_bps": 0.0, "taker_bps": 0.0}))
        return cls(
            venue=venue,
            maker_bps=base["maker_bps"] if maker_bps is None else maker_bps,
            taker_bps=base["taker_bps"] if taker_bps is None else taker_bps,
            poly_rate=base.get("poly_rate", 0.0) if poly_rate is None else poly_rate,
            poly_exponent=1.0 if poly_exponent is None else poly_exponent,
        )

    # -- charging ---------------------------------------------------------- #

    def _poly(self, price: float, size: float, rate: float) -> float:
        p = min(max(price, 0.0), 1.0)
        e = max(0.0, self.poly_exponent)
        return size * rate * (p ** e) * ((1.0 - p) ** e)

    def maker_fee(self, price: float, size: float) -> float:
        if self.venue == "polymarket":
            # Makers are never charged on Polymarket.
            return 0.0
        return price * size * self.maker_bps / 10_000.0

    def taker_fee(self, price: float, size: float) -> float:
        if self.venue == "polymarket":
            return self._poly(price, size, self.poly_rate)
        return price * size * self.taker_bps / 10_000.0

    def fee(self, price: float, size: float, *, maker: bool) -> float:
        return self.maker_fee(price, size) if maker else self.taker_fee(price, size)

    # -- reporting --------------------------------------------------------- #

    def describe(self) -> str:
        if self.venue == "polymarket":
            return (f"polymarket: maker 0 (venue rule), "
                    f"taker = size x {self.poly_rate:g} x p^{self.poly_exponent:g}"
                    f"(1-p)^{self.poly_exponent:g}")
        return f"{self.venue}: maker {self.maker_bps:g} bps, taker {self.taker_bps:g} bps"

    def break_even_complete_set_edge(self, yes_px: float, no_px: float) -> float:
        """Fee cost of doing one complete set entirely as a maker (0 on Poly)."""
        return self.maker_fee(yes_px, 1.0) + self.maker_fee(no_px, 1.0)
