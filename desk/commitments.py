"""Commitment / quote lifecycle for the risk trader.

A *commitment* is the first-class object the desk tracks by number. It carries
an append-only event stream, the immutable surface version + patch hash and a
full band snapshot from the moment the quote was issued. Lifecycle:

    inquiry -> FIRM_QUOTED --customer confirm--> FILLED
                          \\--validity end-----> EXPIRED
            -> CONDITIONAL_SUSPENDED (quota blocked; reserves nothing)
            -> INTENT (intent only; reserves nothing)

Every acceptance / creation may carry an idempotency key; a repeated command
returns the FIRST booking state instead of creating a second commitment.
Quantity amendments append events and adjust the occupation; the original
booking snapshot is always retained.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from .market import MarketService, patch_core, verify_patch
from .model import (CommitmentState, JsonStore, ReceiptKind, canonical_json,
                    iso, new_id, parse_ts, sha256_text)
from .risk import RiskError, RiskService


class CommitmentError(Exception):
    pass


class CommitmentService:
    def __init__(self, store: JsonStore, market: MarketService, risk: RiskService):
        self.store = store
        self.market = market
        self.risk = risk

    # ------------------------------------------------------------------ #
    # Inquiries
    # ------------------------------------------------------------------ #

    def record_inquiry(self, *, customer_id: str, customer_name: str,
                       group: str, expiry: str, strike: float,
                       qty: float = 1.0, at: str,
                       surface_version_id: str | None = None,
                       multiplier: float = 1.0,
                       idem_key: str | None = None,
                       lineage_id: str | None = None,
                       note: str = "") -> dict:
        if idem_key and self._find_inquiry_by_idem(idem_key):
            return self._find_inquiry_by_idem(idem_key)  # type: ignore[return-value]
        valuation = self.market.valuation(
            expiry=expiry, strike=strike, qty=qty, multiplier=multiplier,
            version_id=surface_version_id, at=at)
        n = self.store.next_seq("inquiry")
        inquiry_id = f"INQ-{parse_ts(at).strftime('%Y%m%d')}-{n:04d}"
        row = {
            "inquiry_id": inquiry_id,
            "lineage_id": lineage_id or inquiry_id,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "group": group,
            "contract": valuation["contract"],
            "market_time": valuation["market_time"],
            "surface_version_id": valuation["surface_version_id"],
            "patch_hash": valuation["patch_hash"],
            "band": valuation,
            "status": "RECORDED",
            "idem_key": idem_key,
            "note": note,
            "related_commitment_ids": [],
            "created_at": iso(parse_ts(at)),
            "events": [{"at": iso(parse_ts(at)), "type": "INQUIRY_RECORDED",
                        "detail": {"strike": strike, "expiry": expiry,
                                   "band_unit": valuation["band_unit"],
                                   "surface_version_id": valuation["surface_version_id"]}}],
        }
        self.store.append("inquiries", row)
        return row

    def _find_inquiry_by_idem(self, key: str) -> dict | None:
        for r in self.store.load_list("inquiries"):
            if r.get("idem_key") == key:
                return r
        return None

    def get_inquiry(self, inquiry_id: str) -> dict:
        for r in self.store.load_list("inquiries"):
            if r["inquiry_id"] == inquiry_id:
                return r
        raise KeyError(f"inquiry not found: {inquiry_id}")

    def renew_inquiry(self, old_inquiry_id: str, *, at: str,
                       note: str = "customer returns before deadline") -> dict:
        """An old inquiry comes back.

        Resolves the whole lineage: the first inquiry state, any commitment
        born from it (and its state/locked terms), and a fresh valuation on
        the then-current surface. The old band/patch evidence is never
        rewritten.
        """
        old = self.get_inquiry(old_inquiry_id)
        now = parse_ts(at)
        # Mark the old inquiry as renewed (append-only event).
        old = self.store.update("inquiries", "inquiry_id", old_inquiry_id, {
            "status": "RENEWED"})
        self._append_inquiry_event(old_inquiry_id, {
            "at": iso(now), "type": "INQUIRY_RENEWED",
            "detail": {"note": note}})
        # Current-surface basis check (may fail by design -> no wing guess).
        contracts = old["contract"]
        try:
            current = self.market.valuation(
                expiry=contracts["expiry"], strike=contracts["strike"],
                qty=contracts["qty"], at=at,
                multiplier=contracts.get("multiplier", 1.0))
            current_basis = {"ok": True, "valuation": current}
            # Fresh inquiry record in the same lineage, carrying the live band.
            renewed = self.record_inquiry(
                customer_id=old["customer_id"], customer_name=old["customer_name"],
                group=old["group"], expiry=contracts["expiry"], strike=contracts["strike"],
                qty=contracts["qty"], at=at, multiplier=contracts.get("multiplier", 1.0),
                surface_version_id=current["surface_version_id"],
                lineage_id=old["lineage_id"],
                note=f"renewal of {old_inquiry_id}: {note}")
        except Exception as exc:  # DomainError expected: wing lost its basis
            current_basis = {"ok": False, "error": type(exc).__name__,
                             "message": str(exc)}
            renewed = self._record_renewal_shell(old, at=at, note=note,
                                                   rejection=current_basis)
        # What rights does the old inquiry retain?
        linked = [c for c in self.store.load_list("commitments")
                  if c.get("source_inquiry_id") == old_inquiry_id
                  or c.get("lineage_id") == old["lineage_id"]]
        # The ordinary inquiry recheck is itself a lifecycle entry: a firm
        # quote whose validity window has closed must END HERE — transition to
        # EXPIRED and release its slot/risk through the same expiry path —
        # rather than leaving a stale FIRM_QUOTED snapshot that still occupies
        # the seat. An on-time return (at <= valid_until) is never touched and
        # keeps its locked price protection.
        closed_at_entry: list[str] = []
        for c in linked:
            if c["state"] == CommitmentState.FIRM_QUOTED and c.get("valid_until") \
                    and parse_ts(c["valid_until"]) <= now:
                closed = self.expire_one(
                    c["commitment_id"], at=at,
                    reason=f"validity ended {c['valid_until']}; closed at the "
                           f"normal inquiry recheck {at}")
                closed_at_entry.append(closed["commitment_id"])
        if closed_at_entry:
            linked = [c for c in self.store.load_list("commitments")
                      if c.get("source_inquiry_id") == old_inquiry_id
                      or c.get("lineage_id") == old["lineage_id"]]
        rights: dict[str, Any] = {
            "lineage_id": old["lineage_id"],
            "first_inquiry_id": old_inquiry_id,
            "first_recorded_at": old["created_at"],
            "closed_at_recheck": closed_at_entry,
            "archived_surface_version_id": old["surface_version_id"],
            "archived_patch_hash": old["patch_hash"],
            "archived_band_unit": old["band"]["band_unit"],
            "linked_commitments": [
                {"commitment_id": c["commitment_id"], "state": c["state"],
                 "quoted_price": c.get("quoted_price"),
                 "price_side": c.get("price_side"),
                 "valid_from": c.get("valid_from"), "valid_until": c.get("valid_until"),
                 "surface_version_id": c["surface_version_id"]}
                for c in linked],
        }
        live_firm = next((c for c in linked
                          if c["state"] == CommitmentState.FIRM_QUOTED), None)
        if live_firm:
            vu = parse_ts(live_firm["valid_until"])
            rights["price_protection"] = {
                "kind": "LOCKED_FIRM_QUOTE",
                "commitment_id": live_firm["commitment_id"],
                "locked_price": live_firm["quoted_price"],
                "surface_version_id": live_firm["surface_version_id"],
                "valid_until": live_firm["valid_until"],
                "seconds_remaining": max(0, int((vu - now).total_seconds())),
                "rule": "returning customer accepts the ORIGINAL locked price; "
                        "current recomputation cannot change it",
            }
        elif any(c["state"] == CommitmentState.EXPIRED for c in linked):
            rights["price_protection"] = {
                "kind": "EXPIRED_QUOTE_ARCHIVE_ONLY",
                "rule": "firm quote lapsed at valid_until; the morning basis is "
                        "retained as evidence but no price is protected; a new "
                        "quote needs a calibratable band on the current surface",
            }
        else:
            rights["price_protection"] = {
                "kind": "INTENT_OR_INDICATIVE_ONLY",
                "rule": "no firm price was locked; the first intent and its band "
                        "snapshot are retained with lineage priority; signing is "
                        "only possible where the then-current surface calibrates",
            }
        result = {"old_inquiry": old, "renewed_inquiry": renewed,
                  "rights": rights, "current_basis": current_basis}
        receipt = self._emit_receipt(
            kind=ReceiptKind.REINQUIRY, at=at,
            customer_id=old["customer_id"], customer_name=old["customer_name"],
            inquiry_id=old_inquiry_id,
            title=f"旧询价重来回单 {old_inquiry_id} -> {renewed['inquiry_id']}",
            fields=result)
        result["receipt"] = receipt
        return result

    def _append_inquiry_event(self, inquiry_id: str, event: dict) -> None:
        rows = self.store.load_list("inquiries")
        for r in rows:
            if r["inquiry_id"] == inquiry_id:
                r.setdefault("events", []).append(event)
                self.store.save_list("inquiries", rows)
                return

    def _record_renewal_shell(self, old: dict, *, at: str, note: str,
                              rejection: dict) -> dict:
        """Persist the return of an inquiry whose strike is uncalibratable now."""
        n = self.store.next_seq("inquiry")
        now = parse_ts(at)
        row = {
            "inquiry_id": f"INQ-{now.strftime('%Y%m%d')}-{n:04d}",
            "lineage_id": old["lineage_id"],
            "customer_id": old["customer_id"],
            "customer_name": old["customer_name"],
            "group": old["group"],
            "contract": old["contract"],
            "market_time": iso(now),
            "surface_version_id": None,
            "patch_hash": None,
            "band": None,
            "current_basis_rejection": rejection,
            "status": "RENEWED_UNCALIBRATABLE",
            "idem_key": None,
            "note": f"renewal shell of {old['inquiry_id']}: {note}",
            "related_commitment_ids": [],
            "created_at": iso(now),
            "events": [{"at": iso(now), "type": "INQUIRY_RENEWED_UNCALIBRATABLE",
                        "detail": {"rejection": rejection}}],
        }
        self.store.append("inquiries", row)
        return row

    # ------------------------------------------------------------------ #
    # Quote issuance / booking
    # ------------------------------------------------------------------ #

    def _commitment_by_idem(self, key: str) -> dict | None:
        for c in self.store.load_list("commitments"):
            if c.get("idem_key") == key:
                return c
        return None

    def issue_firm_quote(self, *, inquiry_id: str, risk_line_id: str,
                         valid_until: str, at: str,
                         price_side: str = "ask",
                         surface_version_id: str | None = None,
                         idem_key: str | None = None,
                         note: str = "") -> dict:
        """Issue a time-limited FIRM quote pinned to a surface patch.

        Reserves risk + slot immediately. Idempotent on `idem_key`.
        """
        if idem_key and self._commitment_by_idem(idem_key):
            c = self._commitment_by_idem(idem_key)
            c["_duplicate"] = True
            return c
        inq = self.get_inquiry(inquiry_id)
        vid = surface_version_id or inq["surface_version_id"]
        val = self.market.valuation(
            expiry=inq["contract"]["expiry"], strike=inq["contract"]["strike"],
            qty=inq["contract"]["qty"],
            multiplier=inq["contract"].get("multiplier", 1.0),
            version_id=vid, at=at)
        price = val["band_unit"][price_side]
        if price is None:
            raise CommitmentError(f"unknown price_side {price_side}")
        n = self.store.next_seq("commitment")
        cid = f"CMT-{parse_ts(at).strftime('%Y%m%d')}-{n:04d}"
        occ = self.risk.reserve(
            line_id=risk_line_id, commitment_id=cid,
            risk_units=val["impact_usage"]["risk_units"],
            at=at, valid_until=valid_until, kind="FIRM_QUOTE")
        now = parse_ts(at)
        vu = parse_ts(valid_until)
        if vu <= now:
            self.risk.release(occ["occupation_id"], at=at, reason="validity window already closed")
            raise CommitmentError("valid_until must be after issuance time")
        booking_snapshot = {
            "commitment_id": cid,
            "state": CommitmentState.FIRM_QUOTED,
            "customer_id": inq["customer_id"],
            "customer_name": inq["customer_name"],
            "group": inq["group"],
            "contract": inq["contract"],
            "quoted_price": price,
            "price_side": price_side,
            "band_unit": val["band_unit"],
            "surface_version_id": vid,
            "patch_hash": val["patch_hash"],
            "risk_line_id": risk_line_id,
            "occupation_id": occ["occupation_id"],
            "issued_at": iso(now),
            "valid_from": iso(now),
            "valid_until": iso(vu),
        }
        c = {
            **booking_snapshot,
            "kind": "FIRM_QUOTE",
            "service_mode": "FIRM_TIME_LIMITED",
            "state": CommitmentState.FIRM_QUOTED,
            "source_inquiry_id": inquiry_id,
            "lineage_id": inq["lineage_id"],
            "idem_key": idem_key,
            "band_snapshot": val,
            "current_qty": inq["contract"]["qty"],
            "receipt_ids": [],
            "amendments": [],
            "original_booking": booking_snapshot,
            "created_at": iso(now),
            "updated_at": iso(now),
            "events": [
                {"at": iso(now), "type": "QUOTE_ISSUED",
                 "detail": {"price": price, "price_side": price_side,
                            "surface_version_id": vid, "patch_hash": val["patch_hash"],
                            "valid_until": iso(vu),
                            "occupation_id": occ["occupation_id"],
                            "risk_units": val["impact_usage"]["risk_units"],
                            "note": note}},
            ],
        }
        self.store.append("commitments", c)
        self._link_inquiry(inquiry_id, cid)
        receipt = self._emit_receipt(
            kind=ReceiptKind.FIRM_QUOTE, at=at,
            customer_id=inq["customer_id"], customer_name=inq["customer_name"],
            inquiry_id=inquiry_id, commitment_id=cid,
            title=f"确定报价回单 {cid}（{inq['customer_name']} {inq['contract']['strike']}CALL）",
            fields=self._receipt_fields(c, extra={
                "protection": "FIRM_PRICE_LOCKED",
                "occupation_window": {"from": iso(now), "until": iso(vu),
                                      "minutes": int((vu - now).total_seconds() / 60)},
                "risk_line": risk_line_id,
                "occupation": occ,
                "rights_note": "报价在有效期内对客户锁定曲面版本与价格；发行即占用名额与风险；"
                               "客户确认则转成交，到期未确认则失效并释放占用。",
            }))
        self._attach_receipt(cid, receipt["receipt_id"])
        c["receipt_ids"].append(receipt["receipt_id"])
        c["_receipt"] = receipt
        return c

    def issue_conditional_suspended(self, *, inquiry_id: str, risk_line_id: str,
                                   at: str, blocked_by: str | None = None,
                                   reason: str = "quota occupied by another live commitment",
                                   idem_key: str | None = None) -> dict:
        """A conditional quote that cannot be committed yet -> 挂起.

        No risk occupation is taken; the band emitted by the smile module is
        snapshotted so the quote is checkable later.
        """
        if idem_key and self._commitment_by_idem(idem_key):
            c = self._commitment_by_idem(idem_key)
            c["_duplicate"] = True
            return c
        inq = self.get_inquiry(inquiry_id)
        val = inq["band"]
        gate = self.risk.check_capacity(risk_line_id, val["impact_usage"]["risk_units"])
        n = self.store.next_seq("commitment")
        cid = f"CMT-{parse_ts(at).strftime('%Y%m%d')}-{n:04d}"
        c = {
            "commitment_id": cid,
            "kind": "CONDITIONAL_QUOTE",
            "service_mode": "CONDITIONAL_QUEUE",
            "state": CommitmentState.CONDITIONAL_SUSPENDED,
            "customer_id": inq["customer_id"],
            "customer_name": inq["customer_name"],
            "group": inq["group"],
            "contract": inq["contract"],
            "current_qty": inq["contract"]["qty"],
            "quoted_price": val["band_unit"]["ask"],
            "price_side": "ask",
            "band_snapshot": val,
            "surface_version_id": val["surface_version_id"],
            "patch_hash": val["patch_hash"],
            "risk_line_id": risk_line_id,
            "occupation_id": None,
            "source_inquiry_id": inquiry_id,
            "lineage_id": inq["lineage_id"],
            "blocked_by": blocked_by,
            "block_reason": reason,
            "capacity_gate": gate,
            "idem_key": idem_key,
            "receipt_ids": [],
            "amendments": [],
            "original_booking": None,
            "valid_from": iso(parse_ts(at)),
            "valid_until": None,
            "created_at": iso(parse_ts(at)),
            "updated_at": iso(parse_ts(at)),
            "events": [
                {"at": iso(parse_ts(at)), "type": "CONDITIONAL_QUOTE_SUSPENDED",
                 "detail": {"band_unit": val["band_unit"],
                            "surface_version_id": val["surface_version_id"],
                            "blocked_by": blocked_by, "reason": reason,
                            "gate_ok": gate["ok"], "gate_reasons": gate["reasons"]}},
            ],
        }
        self.store.append("commitments", c)
        self._link_inquiry(inquiry_id, cid)
        receipt = self._emit_receipt(
            kind=ReceiptKind.CONDITIONAL_QUOTE, at=at,
            customer_id=inq["customer_id"], customer_name=inq["customer_name"],
            inquiry_id=inquiry_id, commitment_id=cid,
            title=f"带条件报价/挂起回单 {cid}（{inq['customer_name']} {inq['contract']['strike']}CALL）",
            fields=self._receipt_fields(c, extra={
                "protection": "INDICATIVE_BAND_ONLY_NO_PRICE_LOCK",
                "occupation": None,
                "blocked_by": blocked_by,
                "block_reason": reason,
                "capacity_gate": {"ok": gate["ok"], "reasons": gate["reasons"]},
                "queue_rights": "保留询价序号与当时曲面带；待占用释放或新风险线可用时，"
                                "可凭本回单/原询价按当时或锁定规则转确定报价并确认。",
            }))
        self._attach_receipt(cid, receipt["receipt_id"])
        c["receipt_ids"].append(receipt["receipt_id"])
        c["_receipt"] = receipt
        return c

    def record_intent(self, *, inquiry_id: str, at: str,
                      idem_key: str | None = None, note: str = "") -> dict:
        """Path 2 service: collect intent only; no quote lock, no occupation."""
        if idem_key and self._commitment_by_idem(idem_key):
            c = self._commitment_by_idem(idem_key)
            c["_duplicate"] = True
            return c
        inq = self.get_inquiry(inquiry_id)
        val = inq["band"]
        n = self.store.next_seq("commitment")
        cid = f"INT-{parse_ts(at).strftime('%Y%m%d')}-{n:04d}"
        c = {
            "commitment_id": cid,
            "kind": "INTENT",
            "service_mode": "INTENT_FIRST",
            "state": CommitmentState.INTENT,
            "customer_id": inq["customer_id"],
            "customer_name": inq["customer_name"],
            "group": inq["group"],
            "contract": inq["contract"],
            "current_qty": inq["contract"]["qty"],
            "quoted_price": None,
            "price_side": None,
            "band_snapshot": val,
            "surface_version_id": val["surface_version_id"],
            "patch_hash": val["patch_hash"],
            "risk_line_id": None,
            "occupation_id": None,
            "source_inquiry_id": inquiry_id,
            "lineage_id": inq["lineage_id"],
            "idem_key": idem_key,
            "receipt_ids": [],
            "amendments": [],
            "original_booking": None,
            "valid_from": iso(parse_ts(at)),
            "valid_until": None,
            "created_at": iso(parse_ts(at)),
            "updated_at": iso(parse_ts(at)),
            "events": [{"at": iso(parse_ts(at)), "type": "INTENT_RECORDED",
                         "detail": {"band_unit_seen": val["band_unit"],
                                     "surface_version_id": val["surface_version_id"],
                                     "note": note}}],
        }
        self.store.append("commitments", c)
        self._link_inquiry(inquiry_id, cid)
        receipt = self._emit_receipt(
            kind=ReceiptKind.INTENT, at=at,
            customer_id=inq["customer_id"], customer_name=inq["customer_name"],
            inquiry_id=inquiry_id, commitment_id=cid,
            title=f"意向回单 {cid}（{inq['customer_name']} {inq['contract']['strike']}CALL）",
            fields=self._receipt_fields(c, extra={
                "protection": "NONE_INTENT_ONLY",
                "occupation": None,
                "rights_note": "留存首次意向与当时曲面片；等当前曲面对该档有据时再签成交；"
                               "翼外不补猜。",
            }))
        self._attach_receipt(cid, receipt["receipt_id"])
        c["receipt_ids"].append(receipt["receipt_id"])
        c["_receipt"] = receipt
        return c

    # ------------------------------------------------------------------ #
    # Confirm / amend / expiry / booking command
    # ------------------------------------------------------------------ #

    def accept(self, commitment_id: str, *, at: str,
               idem_key: str, confirmed_by: str | None = None) -> dict:
        """Customer confirmation of a firm quote -> FILLED.

        Repeated acceptance with the same idempotency key returns the first
        booking state (no second fill, no double occupation).
        """
        c = self.get_commitment(commitment_id)
        for ev in c["events"]:
            if ev["type"] == "CUSTOMER_CONFIRMED" and ev.get("idem_key") == idem_key:
                c["_duplicate"] = True
                c["_replay_event"] = ev
                return c
        if c["state"] == CommitmentState.FILLED:
            # Same commitment already filled via another key: still return the
            # first booking state rather than creating anything new.
            c["_duplicate"] = True
            return c
        if c["state"] != CommitmentState.FIRM_QUOTED:
            raise CommitmentError(
                f"commitment {commitment_id} state {c['state']} cannot be confirmed")
        now = iso(parse_ts(at))
        if c.get("valid_until") and parse_ts(c["valid_until"]) < parse_ts(at):
            # Late acceptance: the quote should have expired first.
            self.expire_one(commitment_id, at=at, reason="accepted after validity")
            raise CommitmentError(
                f"quote {commitment_id} expired at {c['valid_until']}; acceptance at {now} rejected")
        if c.get("occupation_id"):
            self.risk.convert_to_trade(c["occupation_id"], at=at)
        ev = {"at": now, "type": "CUSTOMER_CONFIRMED", "idem_key": idem_key,
              "detail": {"confirmed_by": confirmed_by or c["customer_name"],
                         "accepted_price": c["quoted_price"],
                         "surface_version_id": c["surface_version_id"],
                         "note": "客户确认，签成成交"}}
        c = self._append_event(commitment_id, ev, state=CommitmentState.FILLED,
                               updated_at=now)
        receipt = self._emit_receipt(
            kind=ReceiptKind.FILL, at=at,
            customer_id=c["customer_id"], customer_name=c["customer_name"],
            inquiry_id=c.get("source_inquiry_id"), commitment_id=commitment_id,
            title=f"成交回单 {commitment_id}（{c['customer_name']} 确认）",
            fields=self._receipt_fields(c, extra={
                "fill_price": c["quoted_price"],
                "fill_total": round(c["quoted_price"] * c["current_qty"]
                                    * c["contract"].get("multiplier", 1.0), 4),
                "occupation_status": "CONVERTED_TO_TRADE_CHARGE" if c.get("occupation_id") else None,
                "idem_key": idem_key,
            }))
        self._attach_receipt(commitment_id, receipt["receipt_id"])
        c["receipt_ids"].append(receipt["receipt_id"])
        c["_receipt"] = receipt
        return c

    def amend_qty(self, commitment_id: str, new_qty: float, *, at: str,
                  reason: str = "客户改量", idem_key: str | None = None) -> dict:
        """Amend quantity; the first booking state remains findable."""
        c = self.get_commitment(commitment_id)
        if c["state"] not in (CommitmentState.FILLED, CommitmentState.FIRM_QUOTED):
            raise CommitmentError(f"state {c['state']} cannot be amended")
        old_qty = float(c["current_qty"])
        new_qty = float(new_qty)
        if new_qty <= 0:
            raise CommitmentError("qty must be positive")
        scale = new_qty / old_qty
        old_risk = c["band_snapshot"]["impact_usage"]["risk_units"]
        new_risk = round(old_risk * scale, 4)
        if c.get("occupation_id"):
            self.risk.adjust(c["occupation_id"], new_risk, at=at)
        unit = c["band_snapshot"]["band_unit"]
        new_totals = {side: round(px * new_qty * c["contract"].get("multiplier", 1.0), 4)
                      for side, px in unit.items()}
        amendment = {
            "amendment_id": f"AMD-{self.store.next_seq('amendment'):04d}",
            "at": iso(parse_ts(at)), "reason": reason,
            "old_qty": old_qty, "new_qty": new_qty,
            "unit_price_locked": c["quoted_price"],
            "new_total_band": new_totals,
            "old_risk_units": old_risk, "new_risk_units": new_risk,
            "idem_key": idem_key,
        }
        ev = {"at": iso(parse_ts(at)), "type": "QTY_AMENDED",
              "idem_key": idem_key, "detail": amendment}
        c = self._append_event(commitment_id, ev, updated_at=iso(parse_ts(at)),
                               current_qty=new_qty)
        rows = self.store.load_list("commitments")
        for r in rows:
            if r["commitment_id"] == commitment_id:
                r.setdefault("amendments", []).append(amendment)
                self.store.save_list("commitments", rows)
                c = r
                break
        return c

    def expire_due(self, *, at: str) -> list[dict]:
        """Expire every live firm quote whose validity window has closed."""
        out = []
        now = parse_ts(at)
        for c in self.store.load_list("commitments"):
            if c["state"] == CommitmentState.FIRM_QUOTED and c.get("valid_until") \
                    and parse_ts(c["valid_until"]) <= now:
                out.append(self.expire_one(c["commitment_id"], at=at,
                                           reason="validity window elapsed"))
        return out

    def expire_one(self, commitment_id: str, *, at: str, reason: str) -> dict:
        c = self.get_commitment(commitment_id)
        if c["state"] != CommitmentState.FIRM_QUOTED:
            return c
        if c.get("occupation_id"):
            self.risk.release(c["occupation_id"], at=at, reason=reason)
        ev = {"at": iso(parse_ts(at)), "type": "QUOTE_EXPIRED",
              "detail": {"reason": reason, "valid_until": c.get("valid_until"),
                         "occupation_released": c.get("occupation_id")}}
        c = self._append_event(commitment_id, ev, state=CommitmentState.EXPIRED,
                                updated_at=iso(parse_ts(at)))
        receipt = self._emit_receipt(
            kind=ReceiptKind.EXPIRY, at=at,
            customer_id=c["customer_id"], customer_name=c["customer_name"],
            inquiry_id=c.get("source_inquiry_id"), commitment_id=commitment_id,
            title=f"失效回单 {commitment_id}",
            fields=self._receipt_fields(c, extra={"reason": reason,
                                                  "occupation_released": c.get("occupation_id")}))
        self._attach_receipt(commitment_id, receipt["receipt_id"])
        c["receipt_ids"].append(receipt["receipt_id"])
        c["_receipt"] = receipt
        return c

    def book_confirmed_command(self, *, customer_id: str, customer_name: str,
                               group: str, expiry: str, strike: float, qty: float,
                               risk_line_id: str, at: str, confirm_at: str | None = None,
                               confirmed_by: str | None = None,
                               surface_version_id: str | None = None,
                               multiplier: float = 1.0,
                               idem_key: str,
                               source_inquiry_id: str | None = None,
                               valid_minutes: int = 120,
                               note: str = "single entry+confirmation command") -> dict:
        """The mandated one-command flow: enter with a (new) expiry and complete
        customer confirmation in a single invocation. Idempotent by key.
        """
        existing = self._commitment_by_idem(idem_key)
        if existing:
            existing["_duplicate"] = True
            return existing
        cmd_at = parse_ts(at)
        c_at = parse_ts(confirm_at) if confirm_at else cmd_at
        if c_at < cmd_at:
            raise CommitmentError("confirm_at before entry at")
        # Ensure an inquiry exists for lineage (reuse the source inquiry if given).
        if source_inquiry_id:
            inq = self.get_inquiry(source_inquiry_id)
        else:
            inq = self.record_inquiry(
                customer_id=customer_id, customer_name=customer_name, group=group,
                expiry=expiry, strike=strike, qty=qty, at=at,
                surface_version_id=surface_version_id, multiplier=multiplier,
                idem_key=f"{idem_key}:inquiry")
        vu = iso(cmd_at + dt.timedelta(minutes=valid_minutes))
        c = self.issue_firm_quote(
            inquiry_id=inq["inquiry_id"], risk_line_id=risk_line_id,
            valid_until=vu, at=at, price_side="ask",
            surface_version_id=surface_version_id, idem_key=idem_key, note=note)
        if c.get("_duplicate"):
            return c
        confirmed = self.accept(c["commitment_id"], at=iso(c_at),
                                idem_key=f"{idem_key}:accept",
                                confirmed_by=confirmed_by or customer_name)
        confirmed["command"] = {
            "command": "desk commitment book",
            "entry_at": iso(cmd_at), "confirm_at": iso(c_at),
            "expiry": expiry, "strike": strike, "qty": qty,
            "idem_key": idem_key, "note": note,
        }
        return confirmed

    # ------------------------------------------------------------------ #
    # Queries
    # ------------------------------------------------------------------ #

    def get_commitment(self, commitment_id: str) -> dict:
        for c in self.store.load_list("commitments"):
            if c["commitment_id"] == commitment_id:
                return c
        raise KeyError(f"commitment not found: {commitment_id}")

    def list_commitments(self) -> list[dict]:
        return self.store.load_list("commitments")

    def history(self, commitment_id: str) -> dict:
        c = self.get_commitment(commitment_id)
        return {
            "commitment_id": commitment_id,
            "state": c["state"],
            "first_booking": c.get("original_booking"),
            "events": c["events"],
            "amendments": c.get("amendments", []),
            "receipt_ids": c.get("receipt_ids", []),
        }

    def version_lookup(self, commitment_id: str) -> dict:
        """Query the surface VERSION behind a commitment number."""
        c = self.get_commitment(commitment_id)
        version = self.market.get_version(c["surface_version_id"])
        core = patch_core(version)
        recomputed = sha256_text(canonical_json(core))
        verified = (version["patch_hash"] == "PATCH-" + recomputed[:12].upper()
                    and version["canonical_sha256"] == recomputed)
        return {
            "commitment_id": commitment_id,
            "customer": {"id": c["customer_id"], "name": c["customer_name"],
                         "group": c["group"]},
            "state": c["state"],
            "contract": c["contract"],
            "quoted_price": c.get("quoted_price"),
            "price_side": c.get("price_side"),
            "surface_version": {
                "version_id": version["version_id"],
                "expiry": version["expiry"],
                "forward": version["forward"],
                "published_at": version["published_at"],
                "source": version["source"],
                "status": version["status"],
                "patch_hash": version["patch_hash"],
                "hash_verified": verified,
                "anchor_strikes": [a["strike"] for a in version["anchors"]],
                "anchors": version["anchors"],
                "rate": version.get("rate"),
                "day_count": version.get("day_count"),
            },
            "band_snapshot": c.get("band_snapshot"),
            "risk": {"line_id": c.get("risk_line_id"),
                     "occupation_id": c.get("occupation_id")},
            "lineage_id": c.get("lineage_id"),
            "source_inquiry_id": c.get("source_inquiry_id"),
        }

    def receipts(self) -> list[dict]:
        return self.store.load_list("receipts")

    def get_receipt(self, receipt_id: str) -> dict:
        for r in self.store.load_list("receipts"):
            if r["receipt_id"] == receipt_id:
                return r
        raise KeyError(f"receipt not found: {receipt_id}")

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    def _link_inquiry(self, inquiry_id: str, commitment_id: str) -> None:
        rows = self.store.load_list("inquiries")
        for r in rows:
            if r["inquiry_id"] == inquiry_id:
                ids = r.setdefault("related_commitment_ids", [])
                if commitment_id not in ids:
                    ids.append(commitment_id)
                r["status"] = "QUOTED"
                self.store.save_list("inquiries", rows)
                return

    def _append_event(self, commitment_id: str, event: dict, **patch) -> dict:
        rows = self.store.load_list("commitments")
        for c in rows:
            if c["commitment_id"] == commitment_id:
                c.setdefault("events", []).append(event)
                c.update(patch)
                self.store.save_list("commitments", rows)
                return c
        raise KeyError(commitment_id)

    def _attach_receipt(self, commitment_id: str, receipt_id: str) -> None:
        rows = self.store.load_list("commitments")
        for c in rows:
            if c["commitment_id"] == commitment_id:
                c.setdefault("receipt_ids", []).append(receipt_id)
                self.store.save_list("commitments", rows)
                return

    def _receipt_fields(self, c: dict, extra: dict) -> dict:
        return {
            "commitment_id": c["commitment_id"],
            "service_mode": c.get("service_mode"),
            "state": c["state"],
            "customer": {"id": c["customer_id"], "name": c["customer_name"],
                         "group": c["group"]},
            "contract": c["contract"],
            "quoted_price": c.get("quoted_price"),
            "price_side": c.get("price_side"),
            "band_unit": c.get("band_snapshot", {}).get("band_unit") if c.get("band_snapshot") else None,
            "surface_version_id": c["surface_version_id"],
            "patch_hash": c["patch_hash"],
            "valid_from": c.get("valid_from"),
            "valid_until": c.get("valid_until"),
            **extra,
        }

    def _emit_receipt(self, *, kind: str, at: str, customer_id: str,
                      customer_name: str, title: str, fields: dict,
                      inquiry_id: str | None = None,
                      commitment_id: str | None = None) -> dict:
        n = self.store.next_seq("receipt")
        rid = f"RCPT-{parse_ts(at).strftime('%Y%m%d')}-{n:04d}"
        body = {
            "receipt_id": rid,
            "kind": kind,
            "issued_at": iso(parse_ts(at)),
            "customer_id": customer_id,
            "customer_name": customer_name,
            "inquiry_id": inquiry_id,
            "commitment_id": commitment_id or fields.get("commitment_id"),
            "title": title,
            "fields": fields,
        }
        digest = sha256_text(canonical_json(
            {k: v for k, v in body.items() if k != "receipt_hash"}))
        body["receipt_hash"] = "RCPT-" + digest[:16]
        self.store.append("receipts", body)
        return body
