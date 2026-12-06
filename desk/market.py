"""Smile valuation module.

Publishes immutable *surface patches* per expiry: a forward, valuation
conventions, and per-anchor strike two-sided implied vols (each row carrying
its own effective time and source). The module emits, for a contract and a
market time:

  * usable domain  (calibratable strike interval; anchors inclusive)
  * price band     (bid/mid/ask call prices from the two vol legs)
  * impact usage   (separate risk-consumption numbers + greeks)

Quotes are only produced between calibratable anchors. Outside the domain the
module raises :class:`DomainError`; it never guesses a wing.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from .model import (CST, JsonStore, SurfaceStatus, canonical_json, iso,
                    parse_ts, patch_hash, sha256_text)
from .pricing import (DomainError, black76_call, interpolate_vol,
                      year_fraction)


class MarketService:
    def __init__(self, store: JsonStore):
        self.store = store

    # -- publication -------------------------------------------------------

    def publish_surface(self, *, expiry: str, forward: float,
                        anchors: list[dict], published_at: str | dt.datetime,
                        source: str, rate: float = 0.02,
                        day_count: str = "ACT/365",
                        version_id: str | None = None,
                        note: str = "") -> dict:
        """Append a new immutable surface version for an expiry.

        anchors: [{"strike": 90, "bid_vol": 0.235, "ask_vol": 0.255,
                   "effective_at": iso, "tier": "low"}, ...] sorted.
        """
        when = parse_ts(published_at)
        raw = sorted(anchors, key=lambda r: r["strike"])
        strikes = [r["strike"] for r in raw]
        if len(strikes) < 2:
            raise ValueError("a smile patch needs at least two anchors")
        if len(set(strikes)) != len(strikes):
            raise ValueError("duplicate anchor strikes")
        norm_anchors: list[dict] = []
        for r in raw:
            row = dict(r)
            row["effective_at"] = iso(parse_ts(row.get("effective_at") or when))
            if not (0 < row["bid_vol"] < 1 and 0 < row["ask_vol"] < 1):
                raise ValueError(f"vols must be decimals in (0,1): {row}")
            if row["bid_vol"] > row["ask_vol"]:
                raise ValueError(f"bid_vol must be <= ask_vol at K={row['strike']}")
            norm_anchors.append(row)
        seq = self.store.next_seq(f"surface:{expiry}")
        vid = version_id or f"SV-{expiry.replace('-', '')}-V{seq}"
        # Mark prior versions of this expiry superseded for *active* lookup;
        # rows themselves are never mutated.
        for row in self.store.load_list("market_versions"):
            if row["expiry"] == expiry and row["version_id"] != vid \
                    and row.get("status") == SurfaceStatus.ACTIVE:
                self.store.update("market_versions", "version_id",
                                   row["version_id"],
                                   {"status": SurfaceStatus.SUPERSEDED})
        core = {
            "version_id": vid,
            "expiry": expiry,
            "forward": forward,
            "rate": rate,
            "day_count": day_count,
            "anchors": norm_anchors,
            "published_at": iso(when),
            "source": source,
            "note": note,
        }
        digest = sha256_text(canonical_json(core))
        payload = dict(core)
        payload["patch_hash"] = "PATCH-" + digest[:12].upper()
        payload["canonical_sha256"] = digest
        payload["status"] = SurfaceStatus.ACTIVE
        self.store.append("market_versions", payload)
        return payload

    def versions(self, expiry: str | None = None) -> list[dict]:
        rows = self.store.load_list("market_versions")
        if expiry:
            rows = [r for r in rows if r["expiry"] == expiry]
        return sorted(rows, key=lambda r: (r["expiry"], r["published_at"], r["version_id"]))

    def get_version(self, version_id: str) -> dict:
        for r in self.store.load_list("market_versions"):
            if r["version_id"] == version_id:
                return r
        raise KeyError(f"surface version not found: {version_id}")

    def active_version(self, expiry: str, at: str | dt.datetime | None = None) -> dict:
        """Latest published version for expiry that is effective at `at`."""
        when = parse_ts(at) if at is not None else None
        candidates = [r for r in self.versions(expiry)
                      if when is None or parse_ts(r["published_at"]) <= when]
        if not candidates:
            raise KeyError(f"no surface for expiry {expiry} at {at}")
        return candidates[-1]

    # -- domain + valuation ------------------------------------------------

    def domain(self, version: dict, at: str | dt.datetime | None = None) -> dict:
        """Usable calibratable domain of a patch at a market time.

        Only anchor rows whose own effective time has arrived are live.
        """
        when = parse_ts(at) if at is not None else None
        live = [a for a in version["anchors"]
                if when is None or parse_ts(a["effective_at"]) <= when]
        if len(live) < 2:
            raise DomainError(
                f"surface {version['version_id']} has <2 effective anchors at {at}")
        strikes = [a["strike"] for a in live]
        return {
            "version_id": version["version_id"],
            "patch_hash": version["patch_hash"],
            "expiry": version["expiry"],
            "forward": version["forward"],
            "min_strike": min(strikes),
            "max_strike": max(strikes),
            "anchor_strikes": strikes,
            "effective_anchor_rows": [
                {"strike": a["strike"], "effective_at": a["effective_at"],
                 "source": a.get("source", version.get("source", ""))}
                for a in sorted(live, key=lambda r: r["strike"])],
            "extrapolation": "FORBIDDEN",
        }

    def _resolve_version(self, *, expiry: str, version_id: str | None,
                         at: str | dt.datetime | None) -> dict:
        if version_id:
            v = self.get_version(version_id)
            if v["expiry"] != expiry:
                raise DomainError(
                    f"SURFACE_EXPIRY_MISMATCH: patch {version_id} is bound to expiry "
                    f"{v['expiry']}, contract asks {expiry}; a patch cannot be moved "
                    f"to another tenor")
            return v
        return self.active_version(expiry, at)

    def valuation(self, *, expiry: str, strike: float,
                   option_type: str = "CALL", qty: float = 1.0,
                   version_id: str | None = None,
                   at: str | dt.datetime | None = None,
                   multiplier: float = 1.0,
                   risk_divisor: float = 1.0) -> dict:
        """Produce the checkable domain, price band and impact usage.

        Returns a dict suitable for embedding in a quote/receipt. Raises
        DomainError when the contract cannot be calibrated on the patch.
        """
        if option_type.upper() != "CALL":
            raise NotImplementedError("this exercise calibrates calls only")
        version = self._resolve_version(expiry=expiry, version_id=version_id, at=at)
        dom = self.domain(version, at)
        k = float(strike)
        if not (dom["min_strike"] <= k <= dom["max_strike"]):
            raise DomainError(
                f"OUTSIDE_CALIBRATION_DOMAIN: strike {k} not in [{dom['min_strike']}, "
                f"{dom['max_strike']}] on {version['version_id']} "
                f"(expiry {expiry}); no wing extrapolation")

        when = parse_ts(at) if at is not None else parse_ts(version["published_at"])
        t = year_fraction(when, expiry, version.get("day_count", "ACT/365"))
        anchors = sorted(version["anchors"], key=lambda r: r["strike"])

        sigma_bid, basis_bid, seg_bid = interpolate_vol(anchors, k, "bid")
        sigma_ask, basis_ask, seg_ask = interpolate_vol(anchors, k, "ask")
        sigma_mid = 0.5 * (sigma_bid + sigma_ask)

        q_bid = black76_call(version["forward"], k, sigma_bid, t, version["rate"])
        q_ask = black76_call(version["forward"], k, sigma_ask, t, version["rate"])
        q_mid = black76_call(version["forward"], k, sigma_mid, t, version["rate"])

        unit_band = {
            "bid": round(q_bid.price, 6),
            "mid": round(q_mid.price, 6),
            "ask": round(q_ask.price, 6),
        }
        total_band = {side: round(px * qty * multiplier, 4)
                      for side, px in unit_band.items()}

        # Separate impact/risk usage: delta-equivalent risk units consumed on
        # the posted in-book risk line (practice convention, fully explicit).
        delta_abs = abs(q_mid.delta)
        risk_units = round(delta_abs * version["forward"] * qty * multiplier
                           / risk_divisor, 4)
        impact = {
            "risk_units": risk_units,
            "delta": round(q_mid.delta, 6),
            "gamma": round(q_mid.gamma, 8),
            "vega_per_vol_point": round(q_mid.vega * 0.01 * qty * multiplier, 6),
            "notional": round(version["forward"] * k * qty * multiplier, 2),
            "convention": "risk_units = |Delta_mid| * F * qty * multiplier "
                          "(delta-equivalent risk charge on the posted line)",
        }

        return {
            "contract": {"expiry": expiry, "strike": k, "option_type": "CALL",
                         "qty": qty, "multiplier": multiplier},
            "market_time": iso(when),
            "surface_version_id": version["version_id"],
            "patch_hash": version["patch_hash"],
            "source": version["source"],
            "domain": dom,
            "pricing_inputs": {"forward": version["forward"], "rate": version["rate"],
                               "day_count": version.get("day_count", "ACT/365"),
                               "t_years": round(t, 9)},
            "vol_legs": {
                "bid_vol": round(sigma_bid, 6), "ask_vol": round(sigma_ask, 6),
                "mid_vol": round(sigma_mid, 6),
                "basis_bid": basis_bid, "basis_ask": basis_ask,
                "interpolation_segment": list(seg_bid) if seg_bid and seg_bid[0] != seg_bid[1] else None,
            },
            "greeks": q_mid.as_dict(),
            "band_unit": unit_band,
            "band_total": total_band,
            "impact_usage": impact,
            "formula": "Black76 CALL: C=e^-rT(F N(d1)-K N(d2)); "
                       "d1=(ln(F/K)+0.5 sigma^2 T)/(sigma sqrt T)",
        }

    def reproduce(self, commitment_or_snapshot: dict, at: str | dt.datetime) -> dict:
        """Re-run valuation pinned to the exact version a quote was issued on."""
        snap = commitment_or_snapshot.get("band_snapshot", commitment_or_snapshot)
        return self.valuation(
            expiry=snap["contract"]["expiry"],
            strike=snap["contract"]["strike"],
            option_type=snap["contract"]["option_type"],
            qty=snap["contract"]["qty"],
            multiplier=snap["contract"].get("multiplier", 1.0),
            version_id=snap["surface_version_id"],
            at=at,
        )


# The exact canonical core that identifies a patch (everything that affects
# valuation). Hash/status bookkeeping fields are excluded.
PATCH_CORE_KEYS = ("version_id", "expiry", "forward", "rate", "day_count",
                   "anchors", "published_at", "source", "note")


def patch_core(version: dict) -> dict:
    return {k: version.get(k) for k in PATCH_CORE_KEYS}


def verify_patch(version: dict) -> bool:
    """Recompute the patch hash and compare with the stored one."""
    from .model import patch_hash as _ph
    return version.get("patch_hash") == _ph(patch_core(version))
