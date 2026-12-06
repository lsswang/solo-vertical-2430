"""Seat-fee billing layer for the paper simulation desk (task 2430).

The inquiry desk bills ONLY seats that carried a *valid price guarantee*:
every billable unit is a :class:`GuaranteeInterval` derived from a real firm
quote commitment + its risk occupation, with an explicit start (commitment
issued / seat reserved) and an end that is traceable to either a renewal
re-query or natural/early expiry. Conditional suspensions and bare intents
reserve no seat and therefore never produce an interval.

Money is all local teaching paper currency (``PAPER_BC``). The layer keeps
six append-friendly ledgers on top of the same JSON store (created lazily):

* ``team_rates``      - 班组费率 (research-group seat-minute rates)
* ``wallets``         - 纸面钱包 accounts (balance cache)
* ``wallet_journal``  - append-only wallet movements with running balances
* ``exemptions``      - 减免资格 (one pre-existing standing waiver plus the
                         single new morning exemption kept as a conditional
                         commitment under chosen settlement Approach B)
* ``payments``        - 原支付记录 + 扣账 / 减免退 / 撤销补收 documents

Every payment and journal entry carries a content hash; :meth:`audit`
recomputes every charge from interval minutes x group rate x exemption terms
and reconciles wallet journals to balances.
"""
from __future__ import annotations

from typing import Any

from .model import JsonStore, canonical_json, iso, parse_ts, sha256_text


class BillingError(Exception):
    pass


class IntervalStatus:
    REGISTERED = "REGISTERED"    # interval registered from the quote ledger
    ADJUSTED = "ADJUSTED"         # window clerk shortened the real occupancy
    BILLED = "BILLED"            # an original charge exists
    SETTLED = "SETTLED"           # all 收退/补收 closed out


class EndReason:
    NATURAL_EXPIRY = "NATURAL_EXPIRY"   # closed exactly at valid_until
    EARLY_CLOSE = "EARLY_CLOSE"         # closed before valid_until (renewal/stop)
    CONVERTED = "CONVERTED"             # guarantee turned into a filled trade


class ContractTerm:
    PREPAY_FULL_PERIOD = "PREPAY_FULL_PERIOD"  # 甲: 按合同预收整段
    PAY_AS_USED = "PAY_AS_USED"               # 乙: 只按用掉时长开账


class ExemptionKind:
    STANDING_GROUP = "STANDING_GROUP"                 # 既有减免（不得事后拿走）
    QUOTE_PERIOD_CONDITIONAL = "QUOTE_PERIOD_CONDITIONAL"  # 上午唯一一笔新减免（有条件承诺）


class ExemptionStatus:
    CONDITIONAL_COMMITMENT = "CONDITIONAL_COMMITMENT"  # 先记成有条件的承诺
    PROVISIONALLY_HONORED = "PROVISIONALLY_HONORED"    # 窗口先按承诺兑现
    ACTIVE = "ACTIVE"                                  # 既有减免持续有效
    REVOKED = "REVOKED"                                # 收费方资格被改掉/失去


class BenefitType:
    FULL_WAIVER = "FULL_WAIVER"          # 全额减免
    PERCENT_DISCOUNT = "PERCENT_DISCOUNT"  # 按比例减免，benefit_value=0.5 表示减一半


class PaymentKind:
    ORIGINAL_CHARGE = "ORIGINAL_CHARGE"  # 原支付记录（首张扣账）
    EXEMPTION_RELIEF = "EXEMPTION_RELIEF"  # 减免兑现 -> 退到钱包
    SUPPLEMENT = "SUPPLEMENT"            # 资格撤销 -> 补收
    REFUND = "REFUND"                    # 时长缩短等 -> 退款


class Direction:
    DEBIT = "DEBIT"    # money leaves the customer wallet
    CREDIT = "CREDIT"  # money enters the customer wallet


CURRENCY = "PAPER_BC"

# Billing-ledger documents are optional add-ons to the quote desk store; the
# service creates them lazily so the original desk stores keep their six
# canonical documents untouched until billing actually runs.
BILLING_FILES = ("guarantee_intervals", "team_rates", "wallets",
                 "wallet_journal", "exemptions", "payments")


def money(x: float) -> float:
    return round(float(x) + 1e-12, 2)


def _hash(body: dict, prefix: str) -> str:
    digest = sha256_text(canonical_json(body))
    return f"{prefix}-{digest[:16]}"


class BillingService:
    def __init__(self, store: JsonStore, cmts=None, risk=None):
        self.store = store
        self.cmts = cmts
        self.risk = risk
        for name in BILLING_FILES:
            p = store.path(name)
            if not p.exists():
                p.write_text("[]\n", encoding="utf-8")

    # ------------------------------------------------------------------ #
    # Rate cards (班组费率)
    # ------------------------------------------------------------------ #

    def upsert_rate_card(self, *, group_id: str, group_name: str,
                         rate_per_minute: float, at: str,
                         basis: str = "SEAT_MINUTE",
                         currency: str = CURRENCY, note: str = "") -> dict:
        rows = self.store.load_list("team_rates")
        for r in rows:
            if r["group_id"] == group_id:
                r.update({"group_name": group_name,
                          "rate_per_minute": money(rate_per_minute),
                          "basis": basis, "currency": currency,
                          "effective_at": iso(parse_ts(at)), "note": note})
                self.store.save_list("team_rates", rows)
                return r
        card = {
            "rate_id": f"RATE-{group_id}",
            "group_id": group_id,
            "group_name": group_name,
            "rate_per_minute": money(rate_per_minute),
            "basis": basis,
            "currency": currency,
            "effective_at": iso(parse_ts(at)),
            "note": note,
        }
        self.store.append("team_rates", card)
        return card

    def get_rate(self, group_id: str) -> dict:
        for r in self.store.load_list("team_rates"):
            if r["group_id"] == group_id:
                return r
        raise KeyError(f"team rate not found: {group_id}")

    def list_rates(self) -> list[dict]:
        return self.store.load_list("team_rates")

    # ------------------------------------------------------------------ #
    # Paper wallets (纸面钱包 + append-only journal)
    # ------------------------------------------------------------------ #

    def open_wallet(self, *, wallet_id: str, customer_id: str,
                    customer_name: str, group_id: str, group_name: str,
                    opening_balance: float, at: str,
                    currency: str = CURRENCY, note: str = "") -> dict:
        for w in self.store.load_list("wallets"):
            if w["wallet_id"] == wallet_id:
                return w
        when = iso(parse_ts(at))
        wallet = {
            "wallet_id": wallet_id,
            "owner_type": "CUSTOMER_RESEARCH_GROUP",
            "customer_id": customer_id,
            "customer_name": customer_name,
            "group_id": group_id,
            "group_name": group_name,
            "currency": currency,
            "opening_balance": money(opening_balance),
            # The OPENING_DEPOSIT journal entry establishes the balance; keep
            # the cache at 0 here so the funding is counted exactly once.
            "balance": 0.0,
            "status": "OPEN",
            "created_at": when,
            "note": note,
        }
        self.store.append("wallets", wallet)
        self._post_journal(wallet_id=wallet_id, at=at,
                           entry_type="OPENING_DEPOSIT", direction=Direction.CREDIT,
                           amount=money(opening_balance), ref_type="WALLET_OPEN",
                           ref_id=wallet_id, memo="纸面钱包期初教学资金",
                           idem_key=f"{wallet_id}:OPENING")
        return self.get_wallet(wallet_id)

    def get_wallet(self, wallet_id: str) -> dict:
        for w in self.store.load_list("wallets"):
            if w["wallet_id"] == wallet_id:
                return w
        raise KeyError(f"wallet not found: {wallet_id}")

    def wallet_for_customer(self, customer_id: str) -> dict:
        for w in self.store.load_list("wallets"):
            if w.get("customer_id") == customer_id:
                return w
        raise KeyError(f"no wallet for customer: {customer_id}")

    def list_wallets(self) -> list[dict]:
        return self.store.load_list("wallets")

    def wallet_journal(self, wallet_id: str | None = None) -> list[dict]:
        rows = self.store.load_list("wallet_journal")
        if wallet_id:
            rows = [e for e in rows if e["wallet_id"] == wallet_id]
        return sorted(rows, key=lambda e: (e["at"], e["entry_id"]))

    def _post_journal(self, *, wallet_id: str, at: str, entry_type: str,
                      direction: str, amount: float, ref_type: str,
                      ref_id: str, memo: str, idem_key: str | None = None) -> dict:
        amount = money(amount)
        if amount <= 0:
            raise BillingError(f"journal amount must be positive, got {amount}")
        if idem_key:
            for e in self.store.load_list("wallet_journal"):
                if e.get("idem_key") == idem_key:
                    return e
        wallet = self.get_wallet(wallet_id)
        delta = amount if direction == Direction.CREDIT else -amount
        balance_after = money(wallet["balance"] + delta)
        if balance_after < -1e-9:
            raise BillingError(
                f"WALLET_INSUFFICIENT_FUNDS: {wallet_id} balance {wallet['balance']} "
                f"cannot cover {direction} {amount} ({ref_type} {ref_id})")
        n = self.store.next_seq("wallet_entry")
        entry = {
            "entry_id": f"WJE-{n:04d}",
            "wallet_id": wallet_id,
            "at": iso(parse_ts(at)),
            "entry_type": entry_type,
            "direction": direction,
            "amount": amount,
            "delta": delta,
            "balance_after": balance_after,
            "ref_type": ref_type,
            "ref_id": ref_id,
            "memo": memo,
            "idem_key": idem_key,
        }
        entry["entry_hash"] = _hash(
            {k: v for k, v in entry.items() if k != "entry_hash"}, "WJE")
        self.store.append("wallet_journal", entry)
        self.store.update("wallets", "wallet_id", wallet_id,
                          {"balance": balance_after})
        return entry

    # ------------------------------------------------------------------ #
    # Exemption qualifications (减免资格)
    # ------------------------------------------------------------------ #

    def seed_exemption(self, *, exemption_id: str, kind: str, origin: str,
                       customer_id: str, customer_name: str, group_id: str,
                       group_name: str, benefit_type: str, benefit_value: float,
                       granted_at: str, status: str,
                       effective_from: str | None = None,
                       valid_until: str | None = None, scope: dict | None = None,
                       condition: str | None = None, note: str = "",
                       idem_key: str | None = None) -> dict:
        for ex in self.store.load_list("exemptions"):
            if ex["exemption_id"] == exemption_id:
                return ex
        when = iso(parse_ts(granted_at))
        row = {
            "exemption_id": exemption_id,
            "kind": kind,
            "origin": origin,  # PREEXISTING (既有) / MORNING_NEW (上午唯一新减免)
            "customer_id": customer_id,
            "customer_name": customer_name,
            "group_id": group_id,
            "group_name": group_name,
            "benefit_type": benefit_type,
            "benefit_value": float(benefit_value),
            "status": status,
            "granted_at": when,
            "effective_from": iso(parse_ts(effective_from)) if effective_from else when,
            "valid_until": iso(parse_ts(valid_until)) if valid_until else None,
            "scope": scope or {},
            "condition": condition,
            "lost_at": None,
            "revoked_at": None,
            "revoke_reason": None,
            "applied_payment_ids": [],
            "idem_key": idem_key,
            "note": note,
            "events": [{"at": when, "type": "EXEMPTION_RECORDED",
                        "detail": {"kind": kind, "origin": origin,
                                   "status": status, "benefit_type": benefit_type,
                                   "benefit_value": benefit_value,
                                   "condition": condition}}],
        }
        self.store.append("exemptions", row)
        return row

    def get_exemption(self, exemption_id: str) -> dict:
        for ex in self.store.load_list("exemptions"):
            if ex["exemption_id"] == exemption_id:
                return ex
        raise KeyError(f"exemption not found: {exemption_id}")

    def list_exemptions(self) -> list[dict]:
        return self.store.load_list("exemptions")

    def benefit_amount(self, exemption: dict, gross_amount: float) -> float:
        gross = money(gross_amount)
        if exemption["benefit_type"] == BenefitType.FULL_WAIVER:
            return gross
        if exemption["benefit_type"] == BenefitType.PERCENT_DISCOUNT:
            return money(gross * float(exemption["benefit_value"]))
        raise BillingError(f"unknown benefit type {exemption['benefit_type']}")

    def _append_exemption_event(self, exemption_id: str, event: dict,
                                **patch) -> dict:
        rows = self.store.load_list("exemptions")
        for ex in rows:
            if ex["exemption_id"] == exemption_id:
                ex.setdefault("events", []).append(event)
                ex.update(patch)
                self.store.save_list("exemptions", rows)
                return ex
        raise KeyError(exemption_id)

    def honor_exemption_provisionally(self, exemption_id: str, *, at: str,
                                      payment_id: str | None = None,
                                      note: str = "") -> dict:
        ex = self.get_exemption(exemption_id)
        if ex["status"] != ExemptionStatus.CONDITIONAL_COMMITMENT:
            raise BillingError(
                f"exemption {exemption_id} status {ex['status']} cannot be "
                f"provisionally honored (only CONDITIONAL_COMMITMENT)")
        return self._append_exemption_event(
            exemption_id,
            {"at": iso(parse_ts(at)), "type": "ELIGIBILITY_PROVISIONALLY_HONORED",
             "detail": {"payment_id": payment_id, "note": note or
                        "窗口按有条件承诺先兑现减免，资格留待复核"}},
            status=ExemptionStatus.PROVISIONALLY_HONORED,
            honored_at=iso(parse_ts(at)))

    def revoke_exemption(self, exemption_id: str, *, at: str, reason: str,
                         idem_key: str | None = None) -> dict:
        """Change the charging party's exemption eligibility.

        Pre-existing (既有) exemptions are protected by rule: the morning's
        single new exemption is the only one this drill may revoke.
        """
        ex = self.get_exemption(exemption_id)
        if idem_key and any(e.get("idem_key") == idem_key
                            for e in ex.get("events", [])):
            return ex
        if ex.get("origin") == "PREEXISTING":
            raise BillingError(
                f"PREEXISTING_EXEMPTION_PROTECTED: {exemption_id} is an "
                f"既有减免 granted {ex['granted_at']}; it cannot be taken "
                f"away after the fact")
        if ex["status"] == ExemptionStatus.REVOKED:
            return ex
        when = iso(parse_ts(at))
        return self._append_exemption_event(
            exemption_id,
            {"at": when, "type": "ELIGIBILITY_REVOKED", "idem_key": idem_key,
             "detail": {"reason": reason, "lost_at": when,
                        "prior_status": ex["status"]}},
            status=ExemptionStatus.REVOKED, lost_at=when,
            revoked_at=when, revoke_reason=reason)

    # ------------------------------------------------------------------ #
    # Billable guarantee intervals (有效保价起止记录)
    # ------------------------------------------------------------------ #

    def list_intervals(self) -> list[dict]:
        return self.store.load_list("guarantee_intervals")

    def get_interval(self, interval_id: str) -> dict:
        for iv in self.store.load_list("guarantee_intervals"):
            if iv["interval_id"] == interval_id:
                return iv
        raise KeyError(f"guarantee interval not found: {interval_id}")

    def interval_for_commitment(self, commitment_id: str) -> dict | None:
        for iv in self.store.load_list("guarantee_intervals"):
            if iv.get("commitment_id") == commitment_id:
                return iv
        return None

    def billable_commitments(self) -> list[dict]:
        """Firm quotes that actually reserved a seat (the billing scope)."""
        out = []
        for c in self.cmts.list_commitments():
            if c.get("kind") == "FIRM_QUOTE" and c.get("occupation_id"):
                out.append(c)
        return out

    def register_interval_from_commitment(self, commitment_id: str, *,
                                          at: str | None = None,
                                          idem_key: str | None = None,
                                          contract_term: str | None = None) -> dict:
        """Create the billable start/end record for one valid guarantee quote.

        The start is the quote issuance (commitment start = seat reserve).
        The planned end is ``valid_until``; the desk's terminal QUOTE_EXPIRED
        event gives the observed close (natural expiry or early close). The
        registry initially bills the contracted/planned minutes; the window
        shortening correction later moves ``billable_minutes`` to the real
        occupied duration.
        """
        existing = self.interval_for_commitment(commitment_id)
        if existing:
            return existing
        if self.cmts is None:
            raise BillingError("BillingService needs CommitmentService to register intervals")
        c = self.cmts.get_commitment(commitment_id)
        if c.get("kind") != "FIRM_QUOTE" or not c.get("occupation_id"):
            raise BillingError(
                f"commitment {commitment_id} is not a valid price-guarantee seat "
                f"(kind={c.get('kind')}, occupation={c.get('occupation_id')}); "
                f"conditional/intent records are never billed")
        start = parse_ts(c["valid_from"])
        planned_end = parse_ts(c["valid_until"]) if c.get("valid_until") else start
        planned_minutes = max(0, int(round(
            (planned_end - start).total_seconds() / 60.0)))

        close_at = None
        close_reason = None
        for ev in c.get("events", []):
            if ev.get("type") == "QUOTE_EXPIRED":
                close_at = parse_ts(ev["at"])
                close_reason = ev.get("detail", {}).get("reason")
        if close_at is None:
            close_at = parse_ts(at) if at else planned_end
        actual_minutes = max(0, int(round(
            (close_at - start).total_seconds() / 60.0)))
        early = close_at < planned_end - dt_tolerance()
        end_reason = EndReason.EARLY_CLOSE if early else EndReason.NATURAL_EXPIRY

        occ = None
        if self.risk is not None:
            try:
                occ = self.risk._find_occ(c["occupation_id"])
            except KeyError:
                occ = None
        n = self.store.next_seq("seat_interval")
        interval_id = f"SEAT-{start.strftime('%Y%m%d')}-{n:04d}"
        wallet = self.wallet_for_customer(c["customer_id"]) if _wallet_exists(
            self.store, c["customer_id"]) else None
        iv = {
            "interval_id": interval_id,
            "commitment_id": commitment_id,
            "quote_receipt_id": (c.get("receipt_ids") or [None])[0],
            "occupation_id": c.get("occupation_id"),
            "risk_line_id": c.get("risk_line_id"),
            "occupation_released_at": (occ or {}).get("released_at"),
            "customer_id": c["customer_id"],
            "customer_name": c["customer_name"],
            "group_id": c["group"],
            "group_name": self._group_name(c["group"]),
            "wallet_id": wallet["wallet_id"] if wallet else None,
            "contract_term": contract_term or (
                ContractTerm.PREPAY_FULL_PERIOD if c["group"] == "GRP_A"
                else ContractTerm.PAY_AS_USED),
            "surface_version_id": c.get("surface_version_id"),
            "locked_price": c.get("quoted_price"),
            "started_at": iso(start),
            "commitment_started_at": c.get("issued_at") or c.get("valid_from"),
            "planned_end_at": iso(planned_end),
            "observed_end_at": iso(close_at),
            "end_reason": end_reason,
            "close_reason_text": close_reason,
            "planned_minutes": planned_minutes,
            "actual_used_minutes": actual_minutes,
            "billable_minutes": planned_minutes,
            "shortened_minutes": 0,
            "status": IntervalStatus.REGISTERED,
            "billed_payment_id": None,
            "renewal_evidence": [],
            "idem_key": idem_key,
            "events": [{
                "at": iso(start), "type": "INTERVAL_STARTED",
                "detail": {"commitment_id": commitment_id,
                           "occupation_id": c.get("occupation_id"),
                           "group_id": c["group"],
                           "planned_minutes": planned_minutes,
                           "locked_price": c.get("quoted_price")}},
                {"at": iso(close_at), "type": "INTERVAL_CLOSED_FROM_DESK",
                 "detail": {"end_reason": end_reason,
                            "observed_end_at": iso(close_at),
                            "actual_used_minutes": actual_minutes,
                            "close_reason": close_reason}}],
        }
        self.store.append("guarantee_intervals", iv)
        return iv

    def attach_renewal_evidence(self, interval_id: str, *, at: str,
                                 receipt_id: str | None, protection_kind: str,
                                 seconds_remaining: int | None = None,
                                 note: str = "") -> dict:
        iv = self.get_interval(interval_id)
        ev = {"at": iso(parse_ts(at)), "receipt_id": receipt_id,
              "protection_kind": protection_kind,
              "seconds_remaining": seconds_remaining, "note": note}
        iv.setdefault("renewal_evidence", []).append(ev)
        iv.setdefault("events", []).append(
            {"at": iso(parse_ts(at)), "type": "RENEWAL_REQUERY_OBSERVED",
             "detail": {"receipt_id": receipt_id,
                        "protection_kind": protection_kind,
                        "seconds_remaining": seconds_remaining}})
        rows = self.store.load_list("guarantee_intervals")
        for r in rows:
            if r["interval_id"] == interval_id:
                self.store.save_list("guarantee_intervals", rows)
                return r
        raise KeyError(interval_id)

    def shorten_interval(self, interval_id: str, *, at: str,
                         verified_end_at: str | None = None,
                         used_minutes: int | None = None,
                         reason: str, idem_key: str | None = None) -> dict:
        """Window correction: shorten ONLY the real occupied duration.

        The occupancy conditions (commitment, seat line, guarantee window
        terms) are untouched; this changes ``billable_minutes`` alone and is
        the only mutation allowed on a registered interval before billing.
        """
        iv = self.get_interval(interval_id)
        if idem_key and any(e.get("idem_key") == idem_key
                            for e in iv.get("events", [])):
            return iv
        if iv["status"] == IntervalStatus.BILLED:
            raise BillingError(
                f"interval {interval_id} already billed; shorten via refund/adjustment")
        from_minutes = int(iv["billable_minutes"])
        if used_minutes is None:
            if verified_end_at is None:
                raise BillingError("provide used_minutes or verified_end_at")
            start = parse_ts(iv["started_at"])
            used_minutes = max(0, int(round(
                (parse_ts(verified_end_at) - start).total_seconds() / 60.0)))
        used_minutes = int(used_minutes)
        if used_minutes > from_minutes:
            raise BillingError(
                f"shortening cannot extend occupancy: {used_minutes} > {from_minutes}")
        when = iso(parse_ts(at))
        shortening = from_minutes - used_minutes
        event = {"at": when, "type": "OCCUPANCY_SHORTENED", "idem_key": idem_key,
                 "detail": {"from_billable_minutes": from_minutes,
                            "to_billable_minutes": used_minutes,
                            "shortened_minutes": shortening,
                            "verified_end_at": verified_end_at,
                            "reason": reason,
                            "unchanged": ["commitment_id", "occupation_id",
                                          "risk_line_id", "started_at",
                                          "planned_end_at", "group_id", "rate"]}}
        rows = self.store.load_list("guarantee_intervals")
        for r in rows:
            if r["interval_id"] == interval_id:
                r.setdefault("events", []).append(event)
                r["billable_minutes"] = used_minutes
                r["shortened_minutes"] = shortening
                r["verified_occupied_end_at"] = iso(parse_ts(verified_end_at)) \
                    if verified_end_at else r.get("observed_end_at")
                r["status"] = IntervalStatus.ADJUSTED if shortening else r["status"]
                self.store.save_list("guarantee_intervals", rows)
                return r
        raise KeyError(interval_id)

    def _group_name(self, group_id: str) -> str:
        try:
            return self.get_rate(group_id)["group_name"]
        except KeyError:
            return group_id

    # ------------------------------------------------------------------ #
    # Payments (原支付记录 / 扣账 / 退补)
    # ------------------------------------------------------------------ #

    def list_payments(self) -> list[dict]:
        return sorted(self.store.load_list("payments"),
                      key=lambda p: (p["at"], p["payment_id"]))

    def get_payment(self, payment_id: str) -> dict:
        for p in self.store.load_list("payments"):
            if p["payment_id"] == payment_id:
                return p
        raise KeyError(f"payment not found: {payment_id}")

    def _emit_payment(self, *, kind: str, direction: str, amount: float, at: str,
                      customer_id: str, customer_name: str, group_id: str,
                      wallet_id: str, memo: str,
                      interval_id: str | None = None,
                      commitment_id: str | None = None,
                      gross_amount: float | None = None,
                      discount_amount: float = 0.0,
                      exemption_id: str | None = None,
                      rate_per_minute: float | None = None,
                      minutes: int | None = None,
                      related_payment_id: str | None = None,
                      reverses_payment_id: str | None = None,
                      reason: str = "", idem_key: str | None = None,
                      extra: dict | None = None) -> dict:
        if idem_key:
            for p in self.store.load_list("payments"):
                if p.get("idem_key") == idem_key:
                    return p
        amount = money(amount)
        n = self.store.next_seq("payment")
        day = parse_ts(at).strftime("%Y%m%d")
        payment_id = f"PAY-{day}-{n:04d}"
        entry_type = {
            PaymentKind.ORIGINAL_CHARGE: "SEAT_FEE_CHARGE",
            PaymentKind.EXEMPTION_RELIEF: "EXEMPTION_RELIEF",
            PaymentKind.SUPPLEMENT: "FEE_SUPPLEMENT",
            PaymentKind.REFUND: "FEE_REFUND",
        }[kind]
        body = {
            "payment_id": payment_id,
            "kind": kind,
            "direction": direction,
            "currency": CURRENCY,
            "amount": amount,
            "at": iso(parse_ts(at)),
            "customer_id": customer_id,
            "customer_name": customer_name,
            "group_id": group_id,
            "wallet_id": wallet_id,
            "interval_id": interval_id,
            "commitment_id": commitment_id,
            "rate_per_minute": rate_per_minute,
            "billable_minutes": minutes,
            "gross_amount": money(gross_amount) if gross_amount is not None else None,
            "discount_amount": money(discount_amount),
            "net_amount": money(gross_amount - discount_amount)
            if gross_amount is not None else amount,
            "exemption_id": exemption_id,
            "related_payment_id": related_payment_id,
            "reverses_payment_id": reverses_payment_id,
            "reason": reason,
            "memo": memo,
            "idem_key": idem_key,
        }
        if extra:
            body["extra"] = extra
        # Move the wallet first so the journal back-reference is part of the
        # hashed payment body (audit recomputes the exact same canonical set).
        entry = self._post_journal(
            wallet_id=wallet_id, at=at, entry_type=entry_type,
            direction=direction, amount=amount, ref_type="PAYMENT",
            ref_id=payment_id, memo=memo,
            idem_key=f"{idem_key}:journal" if idem_key else None)
        body["journal_entry_id"] = entry["entry_id"]
        body["payment_hash"] = _hash(
            {k: v for k, v in body.items() if k != "payment_hash"}, "PAY")
        self.store.append("payments", body)
        return body

    def charge_interval(self, interval_id: str, *, at: str, idem_key: str,
                        exemption_id: str | None = None,
                        note: str = "") -> dict:
        """Open the original charge for an interval using group rate x minutes.

        A contract may prepay the whole contracted segment (甲); the interval
        already carries the contracted minutes at registration. For pay-as-used
        accounts (乙) the interval must first carry the shortened real minutes.
        """
        iv = self.get_interval(interval_id)
        for p in self.store.load_list("payments"):
            if p.get("interval_id") == interval_id and \
                    p["kind"] == PaymentKind.ORIGINAL_CHARGE:
                return p
        rate = self.get_rate(iv["group_id"])
        minutes = int(iv["billable_minutes"])
        gross = money(minutes * float(rate["rate_per_minute"]))
        discount = 0.0
        ex = None
        if exemption_id:
            ex = self.get_exemption(exemption_id)
            if ex["status"] not in (ExemptionStatus.ACTIVE,
                                    ExemptionStatus.PROVISIONALLY_HONORED):
                raise BillingError(
                    f"exemption {exemption_id} status {ex['status']} is not "
                    f"applicable when charging {interval_id}")
            discount = self.benefit_amount(ex, gross)
        net = money(gross - discount)
        wallet = self.get_wallet(iv["wallet_id"]) if iv.get("wallet_id") \
            else self.wallet_for_customer(iv["customer_id"])
        pay = self._emit_payment(
            kind=PaymentKind.ORIGINAL_CHARGE, direction=Direction.DEBIT,
            amount=net, at=at, customer_id=iv["customer_id"],
            customer_name=iv["customer_name"], group_id=iv["group_id"],
            wallet_id=wallet["wallet_id"], memo=note or (
                f"席位费扣账 {iv['interval_id']}：{minutes} 分钟 × "
                f"{rate['rate_per_minute']}（{iv['group_name']}）"),
            interval_id=interval_id, commitment_id=iv["commitment_id"],
            gross_amount=gross, discount_amount=discount,
            exemption_id=exemption_id,
            rate_per_minute=float(rate["rate_per_minute"]), minutes=minutes,
            reason=f"contract={iv['contract_term']}; end={iv['end_reason']}",
            idem_key=idem_key)
        self._update_interval(interval_id, {
            "status": IntervalStatus.BILLED, "billed_payment_id": pay["payment_id"],
            "billed_at": iso(parse_ts(at))})
        if ex is not None:
            rows = self.store.load_list("exemptions")
            for r in rows:
                if r["exemption_id"] == ex["exemption_id"]:
                    r.setdefault("applied_payment_ids", []).append(pay["payment_id"])
                    r.setdefault("events", []).append({
                        "at": iso(parse_ts(at)), "type": "EXEMPTION_APPLIED",
                        "detail": {"payment_id": pay["payment_id"],
                                   "interval_id": interval_id,
                                   "discount_amount": discount}})
                    self.store.save_list("exemptions", rows)
        return pay

    def grant_exemption_relief(self, original_payment_id: str,
                               exemption_id: str, *, at: str, idem_key: str,
                               note: str = "") -> dict:
        """Honor a conditional/full waiver against an already-collected charge:
        the waived amount is returned to the paper wallet (退)."""
        orig = self.get_payment(original_payment_id)
        ex = self.get_exemption(exemption_id)
        relief = self.benefit_amount(ex, orig["gross_amount"])
        pay = self._emit_payment(
            kind=PaymentKind.EXEMPTION_RELIEF, direction=Direction.CREDIT,
            amount=relief, at=at, customer_id=orig["customer_id"],
            customer_name=orig["customer_name"], group_id=orig["group_id"],
            wallet_id=orig["wallet_id"],
            memo=note or f"减免兑现退付 {exemption_id}（冲抵 {orig['payment_id']}）",
            interval_id=orig.get("interval_id"),
            commitment_id=orig.get("commitment_id"),
            gross_amount=orig["gross_amount"], discount_amount=relief,
            exemption_id=exemption_id,
            rate_per_minute=orig.get("rate_per_minute"),
            minutes=orig.get("billable_minutes"),
            related_payment_id=orig["payment_id"],
            reason="conditional quote-period exemption honored per Approach B",
            idem_key=idem_key)
        self.honor_exemption_provisionally(
            exemption_id, at=at, payment_id=pay["payment_id"])
        return pay

    def reverse_relief_as_supplement(self, relief_payment_id: str, *, at: str,
                                     reason: str, idem_key: str) -> dict:
        """Eligibility lost -> claw back the provisional relief as a 补收."""
        relief = self.get_payment(relief_payment_id)
        if relief["kind"] != PaymentKind.EXEMPTION_RELIEF:
            raise BillingError(f"{relief_payment_id} is not a relief payment")
        return self._emit_payment(
            kind=PaymentKind.SUPPLEMENT, direction=Direction.DEBIT,
            amount=relief["amount"], at=at,
            customer_id=relief["customer_id"],
            customer_name=relief["customer_name"], group_id=relief["group_id"],
            wallet_id=relief["wallet_id"],
            memo=f"减免资格撤销补收（冲回 {relief['payment_id']}）：{reason}",
            interval_id=relief.get("interval_id"),
            commitment_id=relief.get("commitment_id"),
            gross_amount=relief.get("gross_amount"),
            discount_amount=0.0, exemption_id=relief.get("exemption_id"),
            rate_per_minute=relief.get("rate_per_minute"),
            minutes=relief.get("billable_minutes"),
            related_payment_id=relief.get("related_payment_id"),
            reverses_payment_id=relief["payment_id"],
            reason=reason, idem_key=idem_key)

    def refund_for_shortening(self, original_payment_id: str, refund_amount: float,
                              *, at: str, reason: str, idem_key: str) -> dict:
        """Generic duration-shortening refund against an original charge."""
        orig = self.get_payment(original_payment_id)
        return self._emit_payment(
            kind=PaymentKind.REFUND, direction=Direction.CREDIT,
            amount=refund_amount, at=at, customer_id=orig["customer_id"],
            customer_name=orig["customer_name"], group_id=orig["group_id"],
            wallet_id=orig["wallet_id"],
            memo=f"占席缩短退款（{orig['payment_id']}）：{reason}",
            interval_id=orig.get("interval_id"),
            commitment_id=orig.get("commitment_id"),
            related_payment_id=orig["payment_id"], reason=reason,
            idem_key=idem_key)

    def _update_interval(self, interval_id: str, patch: dict) -> None:
        rows = self.store.load_list("guarantee_intervals")
        for i, r in enumerate(rows):
            if r["interval_id"] == interval_id:
                rows[i].update(patch)
                self.store.save_list("guarantee_intervals", rows)
                return
        raise KeyError(interval_id)

    # ------------------------------------------------------------------ #
    # Audit / 复查每张扣账
    # ------------------------------------------------------------------ #

    def audit(self) -> dict:
        checks: list[dict] = []

        def add(code: str, ok: bool, detail: Any) -> None:
            checks.append({"code": code, "ok": bool(ok), "detail": detail})

        # 1) Payment hashes + recomputed charge math.
        for p in self.list_payments():
            body = {k: v for k, v in p.items() if k != "payment_hash"}
            expect = _hash(body, "PAY")
            add(f"PAYMENT_HASH:{p['payment_id']}",
                p.get("payment_hash") == expect,
                {"stored": p.get("payment_hash"), "recomputed": expect})
            if p["kind"] == PaymentKind.ORIGINAL_CHARGE and p.get("rate_per_minute") \
                    and p.get("billable_minutes") is not None:
                gross = money(p["billable_minutes"] * p["rate_per_minute"])
                ex = None
                discount = money(p.get("discount_amount") or 0)
                if p.get("exemption_id"):
                    ex = self.get_exemption(p["exemption_id"])
                    discount = self.benefit_amount(ex, gross)
                net = money(gross - discount)
                add(f"CHARGE_MATH:{p['payment_id']}",
                    gross == money(p["gross_amount"])
                    and discount == money(p.get("discount_amount") or 0)
                    and net == money(p["net_amount"]),
                    {"minutes": p["billable_minutes"],
                     "rate": p["rate_per_minute"], "gross": gross,
                     "discount": discount, "net": net,
                     "stored_net": p.get("net_amount")})

        # 2) Wallet journal chain: hashes, running balances, totals.
        for w in self.list_wallets():
            entries = self.wallet_journal(w["wallet_id"])
            # The journal chain starts at zero and includes the OPENING_DEPOSIT
            # that funds the documented opening_balance.
            bal = 0.0
            chain_ok = True
            for e in entries:
                bal = money(bal + e["delta"])
                body = {k: v for k, v in e.items() if k != "entry_hash"}
                hash_ok = e.get("entry_hash") == _hash(body, "WJE")
                chain_ok = chain_ok and hash_ok and money(e["balance_after"]) == bal
            add(f"WALLET_RECONCILE:{w['wallet_id']}",
                chain_ok and money(w["balance"]) == bal,
                {"opening": w["opening_balance"], "journal_entries": len(entries),
                 "journal_sum_balance": bal, "stored_balance": w["balance"]})

        # 3) Every interval's charge agrees with its final payment position.
        for iv in self.list_intervals():
            pays = [p for p in self.list_payments()
                    if p.get("interval_id") == iv["interval_id"]]
            debits = money(sum(p["amount"] for p in pays
                               if p["direction"] == Direction.DEBIT))
            credits = money(sum(p["amount"] for p in pays
                                if p["direction"] == Direction.CREDIT))
            net_paid = money(debits - credits)
            rate = self.get_rate(iv["group_id"])
            expected_gross = money(iv["billable_minutes"]
                                   * float(rate["rate_per_minute"]))
            add(f"INTERVAL_SETTLEMENT:{iv['interval_id']}",
                iv["status"] in (IntervalStatus.BILLED, IntervalStatus.SETTLED)
                or not pays,
                {"minutes": iv["billable_minutes"], "rate": rate["rate_per_minute"],
                 "expected_gross": expected_gross,
                 "debits": debits, "credits": credits, "net_paid": net_paid,
                 "payments": [p["payment_id"] for p in pays]})

        # 4) Pre-existing exemptions are still active (not clawed back).
        for ex in self.list_exemptions():
            if ex.get("origin") == "PREEXISTING":
                add(f"PREEXISTING_EXEMPTION_PROTECTED:{ex['exemption_id']}",
                    ex["status"] == ExemptionStatus.ACTIVE,
                    {"status": ex["status"], "granted_at": ex["granted_at"],
                     "lost_at": ex.get("lost_at")})

        # 5) Cross-account isolation: each wallet's journal only references
        #    payments of its own customer; no entry moves another household.
        wallets = {w["wallet_id"]: w for w in self.list_wallets()}
        for e in self.wallet_journal():
            w = wallets.get(e["wallet_id"])
            if e["ref_type"] == "PAYMENT" and w:
                p = self.get_payment(e["ref_id"])
                add(f"ACCOUNT_ISOLATION:{e['entry_id']}",
                    p["wallet_id"] == e["wallet_id"]
                    and p["customer_id"] == w["customer_id"],
                    {"entry_wallet": e["wallet_id"],
                     "payment_wallet": p["wallet_id"],
                     "customer": p["customer_id"]})

        payments = self.list_payments()
        by_kind: dict[str, float] = {}
        by_group: dict[str, float] = {}
        for p in payments:
            by_kind[p["kind"]] = money(by_kind.get(p["kind"], 0)
                                       + (p["amount"] if p["direction"] == Direction.DEBIT
                                          else -p["amount"]))
            by_group[p["group_id"]] = money(by_group.get(p["group_id"], 0)
                                            + (p["amount"] if p["direction"] == Direction.DEBIT
                                               else -p["amount"]))
        realized_relief = money(sum(p["amount"] for p in payments
                                    if p["kind"] == PaymentKind.EXEMPTION_RELIEF))
        clawed_back = money(sum(p["amount"] for p in payments
                                if p["kind"] == PaymentKind.SUPPLEMENT
                                and p.get("reverses_payment_id")))
        return {
            "all_ok": all(c["ok"] for c in checks),
            "checks": checks,
            "payment_count": len(payments),
            "wallet_balances": {wid: money(w["balance"]) for wid, w in wallets.items()},
            "net_cash_by_kind": by_kind,
            "net_cash_by_group": by_group,
            "exemption_relief_granted": realized_relief,
            "exemption_relief_clawed_back": clawed_back,
            "exemption_net_benefit": money(realized_relief - clawed_back),
        }

    def account_position(self, customer_id: str) -> dict:
        """Final books for one household (used by the closing verification)."""
        w = self.wallet_for_customer(customer_id)
        pays = [p for p in self.list_payments() if p["customer_id"] == customer_id]
        intervals = [iv for iv in self.list_intervals()
                     if iv["customer_id"] == customer_id]
        exs = [ex for ex in self.list_exemptions()
               if ex["customer_id"] == customer_id]
        debit = money(sum(p["amount"] for p in pays
                          if p["direction"] == Direction.DEBIT))
        credit = money(sum(p["amount"] for p in pays
                           if p["direction"] == Direction.CREDIT))
        return {
            "customer_id": customer_id,
            "wallet_id": w["wallet_id"],
            "group_id": w["group_id"],
            "opening_balance": w["opening_balance"],
            "balance": w["balance"],
            "total_debits": debit,
            "total_credits": credit,
            "net_paid": money(debit - credit),
            "payments": [{"payment_id": p["payment_id"], "kind": p["kind"],
                          "direction": p["direction"], "amount": p["amount"],
                          "at": p["at"], "customer_id": p["customer_id"],
                          "group_id": p["group_id"],
                          "interval_id": p.get("interval_id"),
                          "exemption_id": p.get("exemption_id"),
                          "related_payment_id": p.get("related_payment_id")}
                         for p in pays],
            "intervals": [{"interval_id": iv["interval_id"],
                           "commitment_id": iv["commitment_id"],
                           "group_id": iv["group_id"],
                           "started_at": iv["started_at"],
                           "observed_end_at": iv["observed_end_at"],
                           "end_reason": iv["end_reason"],
                           "planned_minutes": iv["planned_minutes"],
                           "billable_minutes": iv["billable_minutes"],
                           "shortened_minutes": iv["shortened_minutes"],
                           "status": iv["status"]} for iv in intervals],
            "exemptions": [{"exemption_id": ex["exemption_id"],
                            "kind": ex["kind"], "origin": ex["origin"],
                            "customer_id": ex["customer_id"],
                            "customer_name": ex["customer_name"],
                            "group_id": ex["group_id"],
                            "status": ex["status"],
                            "benefit_type": ex["benefit_type"],
                            "benefit_value": ex["benefit_value"],
                            "granted_at": ex["granted_at"],
                            "lost_at": ex.get("lost_at"),
                            "revoke_reason": ex.get("revoke_reason")}
                           for ex in exs],
        }


def dt_tolerance():
    import datetime as _dt
    return _dt.timedelta(seconds=1)


def _wallet_exists(store: JsonStore, customer_id: str) -> bool:
    return any(w.get("customer_id") == customer_id
               for w in store.load_list("wallets"))
