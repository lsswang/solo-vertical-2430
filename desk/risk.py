"""Risk trader side: customer groups are managed elsewhere; here are the
posted in-book risk lines (盘内风险额度) and holding slots (持有名额).

A firm quote reserves both risk units and one holding slot at issuance.
Confirmation converts the reservation into a booked-trade charge; expiry or
cancellation releases it. A conditional/suspended quote reserves nothing.
"""
from __future__ import annotations

from typing import Any

from .model import (JsonStore, OccStatus, iso, parse_ts)


class RiskError(Exception):
    pass


class RiskService:
    def __init__(self, store: JsonStore):
        self.store = store

    # -- lines -------------------------------------------------------------

    def create_line(self, *, line_id: str, name: str, customer_group: str,
                    risk_capacity: float, slot_capacity: int,
                    at: str, note: str = "") -> dict:
        if any(r["line_id"] == line_id for r in self.store.load_list("risk_lines")):
            raise RiskError(f"risk line exists: {line_id}")
        row = {
            "line_id": line_id,
            "name": name,
            "customer_group": customer_group,
            "risk_capacity": float(risk_capacity),
            "risk_remaining": float(risk_capacity),
            "slot_capacity": int(slot_capacity),
            "slot_used": 0,
            "created_at": iso(parse_ts(at)),
            "note": note,
        }
        self.store.append("risk_lines", row)
        return row

    def get_line(self, line_id: str) -> dict:
        for r in self.store.load_list("risk_lines"):
            if r["line_id"] == line_id:
                return r
        raise KeyError(f"risk line not found: {line_id}")

    def lines(self) -> list[dict]:
        return self.store.load_list("risk_lines")

    def set_balance(self, line_id: str, *, risk_remaining: float | None = None,
                    risk_capacity: float | None = None,
                    slot_capacity: int | None = None) -> dict:
        """Admin correction: change ONLY the risk balance (or capacity/slots)."""
        patch: dict[str, Any] = {}
        if risk_remaining is not None:
            patch["risk_remaining"] = float(risk_remaining)
        if risk_capacity is not None:
            patch["risk_capacity"] = float(risk_capacity)
        if slot_capacity is not None:
            patch["slot_capacity"] = int(slot_capacity)
        if not patch:
            raise RiskError("nothing to update")
        return self.store.update("risk_lines", "line_id", line_id, patch)

    # -- occupations --------------------------------------------------------

    def _occupations_for(self, line_id: str, status: str | None = None) -> list[dict]:
        rows = [o for o in self.store.load_list("occupations")
                if o["line_id"] == line_id]
        if status:
            rows = [o for o in rows if o["status"] == status]
        return rows

    def check_capacity(self, line_id: str, risk_units: float) -> dict:
        line = self.get_line(line_id)
        held = self._occupations_for(line_id, OccStatus.HELD)
        held_risk = round(sum(o["risk_units"] for o in held), 6)
        slots_used = len(held)
        reasons = []
        if line["risk_remaining"] < risk_units - 1e-9 or held_risk + risk_units > line["risk_capacity"] + 1e-9:
            reasons.append(
                f"RISK_BUDGET_EXHAUSTED: need {risk_units} risk units, "
                f"remaining {line['risk_remaining']} "
                f"(capacity {line['risk_capacity']}, held {held_risk})")
        if slots_used >= line["slot_capacity"]:
            reasons.append(
                f"SLOT_FULL: holding slots {slots_used}/{line['slot_capacity']} "
                f"already occupied by live commitments")
        return {
            "ok": not reasons,
            "reasons": reasons,
            "line": line,
            "held_risk": held_risk,
            "slots_used": slots_used,
            "need_risk": risk_units,
        }

    def reserve(self, *, line_id: str, commitment_id: str, risk_units: float,
                at: str, valid_until: str, kind: str = "FIRM_QUOTE") -> dict:
        """Atomically gate + create an occupation and bump line counters."""
        gate = self.check_capacity(line_id, risk_units)
        if not gate["ok"]:
            raise RiskError("; ".join(gate["reasons"]))
        n = self.store.next_seq("occupation")
        occ = {
            "occupation_id": f"OCC-{n:04d}",
            "line_id": line_id,
            "commitment_id": commitment_id,
            "kind": kind,
            "risk_units": float(risk_units),
            "status": OccStatus.HELD,
            "reserved_at": iso(parse_ts(at)),
            "expires_at": iso(parse_ts(valid_until)),
            "released_at": None,
            "release_reason": None,
        }
        self.store.append("occupations", occ)
        line = self.get_line(line_id)
        self.store.update("risk_lines", "line_id", line_id, {
            "risk_remaining": round(line["risk_remaining"] - float(risk_units), 6),
            "slot_used": line["slot_used"] + 1,
        })
        return occ

    def release(self, occupation_id: str, *, at: str, reason: str) -> dict:
        occ = self._find_occ(occupation_id)
        if occ["status"] != OccStatus.HELD:
            return occ
        self.store.update("occupations", "occupation_id", occupation_id, {
            "status": OccStatus.RELEASED,
            "released_at": iso(parse_ts(at)),
            "release_reason": reason,
        })
        line = self.get_line(occ["line_id"])
        self.store.update("risk_lines", "line_id", occ["line_id"], {
            "risk_remaining": round(line["risk_remaining"] + occ["risk_units"], 6),
            "slot_used": max(0, line["slot_used"] - 1),
        })
        return self._find_occ(occupation_id)

    def convert_to_trade(self, occupation_id: str, *, at: str) -> dict:
        """Confirmation: reservation becomes the charge backing a booked trade.

        Capacity is NOT returned (the trade keeps consuming the risk line);
        the occupation is relabelled CONVERTED while still counting as held
        for slot accounting? We keep slot_used as-is (one holding slot now
        backs a position rather than a live quote).
        """
        occ = self._find_occ(occupation_id)
        if occ["status"] != OccStatus.HELD:
            return occ
        return self.store.update("occupations", "occupation_id", occupation_id, {
            "status": OccStatus.CONVERTED,
            "converted_at": iso(parse_ts(at)),
        })

    def adjust(self, occupation_id: str, new_risk_units: float, *, at: str) -> dict:
        """Amend quantity: move the occupation's risk charge to the new size."""
        occ = self._find_occ(occupation_id)
        old = occ["risk_units"]
        delta = round(float(new_risk_units) - old, 6)
        line = self.get_line(occ["line_id"])
        if delta > 0 and line["risk_remaining"] < delta - 1e-9:
            raise RiskError(
                f"RISK_BUDGET_EXHAUSTED on amend: need +{delta}, remaining {line['risk_remaining']}")
        self.store.update("occupations", "occupation_id", occupation_id,
                          {"risk_units": float(new_risk_units)})
        self.store.update("risk_lines", "line_id", occ["line_id"], {
            "risk_remaining": round(line["risk_remaining"] - delta, 6),
        })
        return self._find_occ(occupation_id)

    def _find_occ(self, occupation_id: str) -> dict:
        for o in self.store.load_list("occupations"):
            if o["occupation_id"] == occupation_id:
                return o
        raise KeyError(f"occupation not found: {occupation_id}")

    def occupations_for_commitment(self, commitment_id: str) -> list[dict]:
        return [o for o in self.store.load_list("occupations")
                if o["commitment_id"] == commitment_id]

    def ledger(self, line_id: str | None = None) -> list[dict]:
        rows = self.store.load_list("occupations")
        if line_id:
            rows = [o for o in rows if o["line_id"] == line_id]
        return sorted(rows, key=lambda o: o["reserved_at"])
