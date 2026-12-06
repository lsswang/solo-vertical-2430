"""Conventional call valuation (Black-76 on forwards), pure stdlib.

The market publishes forwards per expiry and two-sided implied vols per
anchor strike, so the natural conventional formula is Black-76:

    C = exp(-r T) * (F * N(d1) - K * N(d2))
    d1 = (ln(F/K) + 0.5 * sigma^2 * T) / (sigma * sqrt(T))
    d2 = d1 - sigma * sqrt(T)

Every number returned here is checkable: the caller records F, K, sigma,
T, r and the resulting greeks alongside the band.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


def norm_cdf(x: float) -> float:
    """Standard normal CDF via erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


@dataclass(frozen=True)
class CallQuote:
    price: float
    delta: float
    gamma: float
    vega: float  # per 1.00 (100 vol points) change in sigma
    d1: float
    d2: float
    t_years: float
    sigma: float
    forward: float
    strike: float
    rate: float

    def as_dict(self) -> dict:
        return {
            "price": round(self.price, 6),
            "delta": round(self.delta, 6),
            "gamma": round(self.gamma, 8),
            "vega": round(self.vega, 6),
            "d1": round(self.d1, 6),
            "d2": round(self.d2, 6),
            "t_years": round(self.t_years, 9),
            "sigma": self.sigma,
            "forward": self.forward,
            "strike": self.strike,
            "rate": self.rate,
        }


def year_fraction(valuation_dt, expiry_date, day_count: str = "ACT/365") -> float:
    """Year fraction between a timezone-aware datetime and an expiry date.

    Expiry is treated as 15:00 local (close) on the expiry date, matching
    listed-option expiry convention.
    """
    import datetime as _dt

    if isinstance(expiry_date, str):
        expiry_date = _dt.date.fromisoformat(expiry_date)
    expiry_dt = _dt.datetime.combine(expiry_date, _dt.time(15, 0),
                                    tzinfo=valuation_dt.tzinfo)
    seconds = (expiry_dt - valuation_dt).total_seconds()
    if seconds < 0:
        raise ValueError(f"valuation time {valuation_dt.isoformat()} is after expiry {expiry_date}")
    if day_count == "ACT/365":
        return seconds / (365.0 * 24.0 * 3600.0)
    if day_count == "ACT/365F":
        return seconds / (365.0 * 24.0 * 3600.0)
    raise ValueError(f"unsupported day count {day_count}")


def black76_call(forward: float, strike: float, sigma: float, t_years: float,
                 rate: float = 0.02) -> CallQuote:
    """Price a European call on a forward. sigma is a decimal vol (0.20 = 20%)."""
    if forward <= 0 or strike <= 0:
        raise ValueError("forward and strike must be positive")
    if sigma <= 0:
        raise ValueError("sigma must be positive")
    if t_years <= 0:
        # At/after expiry the call payoff is intrinsic, discounted not needed.
        intrinsic = max(forward - strike, 0.0)
        return CallQuote(price=intrinsic, delta=1.0 if forward > strike else 0.0,
                         gamma=0.0, vega=0.0, d1=float("inf") if forward > strike else -float("inf"),
                         d2=float("inf") if forward > strike else -float("inf"),
                         t_years=0.0, sigma=sigma, forward=forward, strike=strike, rate=rate)

    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(forward / strike) + 0.5 * sigma * sigma * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t_years)
    nd1 = norm_cdf(d1)
    nd2 = norm_cdf(d2)
    price = disc * (forward * nd1 - strike * nd2)
    # Black-76 greeks (with discount factor; delta wrt forward)
    delta = disc * nd1
    gamma = disc * norm_pdf(d1) / (forward * sigma * sqrt_t)
    vega = disc * forward * norm_pdf(d1) * sqrt_t  # per unit sigma
    return CallQuote(price=price, delta=delta, gamma=gamma, vega=vega,
                     d1=d1, d2=d2, t_years=t_years, sigma=sigma,
                     forward=forward, strike=strike, rate=rate)


def interpolate_vol(anchors: list[dict], strike: float, side: str) -> tuple[float, str, tuple[float, float] | None]:
    """Linear interpolation of a vol leg between calibratable anchors.

    `anchors` is sorted by strike; each row has bid_vol/ask_vol (decimals).
    Returns (vol, basis, segment). Exact anchor hits are marked 'anchor'.
    No extrapolation: callers must enforce the domain first.
    """
    key = f"{side}_vol"
    strikes = [a["strike"] for a in anchors]
    if strike in strikes:
        row = anchors[strikes.index(strike)]
        return float(row[key]), "anchor", (strike, strike)
    for i in range(len(anchors) - 1):
        k0, k1 = strikes[i], strikes[i + 1]
        if k0 < strike < k1:
            v0 = float(anchors[i][key])
            v1 = float(anchors[i + 1][key])
            w = (strike - k0) / (k1 - k0)
            return v0 + w * (v1 - v0), "interpolated", (k0, k1)
    raise DomainError(f"strike {strike} outside anchor domain [{strikes[0]}, {strikes[-1]}]")


class DomainError(ValueError):
    """Raised when a strike/contract is not inside a calibratable patch."""
