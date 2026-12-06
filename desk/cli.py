"""Command line interface for the paper options desk.

Examples
--------
python -m desk.cli valuation band --expiry 2026-12-18 --strike 90 \
    --surface SV-20261218-V1 --at 2026-12-04T09:45:00+08:00
python -m desk.cli commitment book --customer-id CUST_B --customer-name 乙 \
    --group GRP_B --expiry 2027-01-15 --strike 121 --qty 1 \
    --risk-line LIC-DAY-ONE --at 2026-12-04T12:05:00+08:00 \
    --confirm-at 2026-12-04T12:06:00+08:00 --idem-key B-NEW-121-BOOK-0001 \
    --source-inquiry INQ-20261204-000?
python -m desk.cli commitment version --id CMT-20261204-....
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .commitments import CommitmentService, CommitmentError
from .billing import BillingService, BillingError
from .market import MarketService
from .model import JsonStore
from .pricing import DomainError
from .risk import RiskError, RiskService


def build_services(store_path: str):
    store = JsonStore(store_path)
    market = MarketService(store)
    risk = RiskService(store)
    commitments = CommitmentService(store, market, risk)
    return store, market, risk, commitments


def build_billing(store, commitments, risk):
    # Constructed only for `seat` commands so ordinary quote-desk CLI calls
    # never materialize the optional billing documents in a canonical store.
    return BillingService(store, cmts=commitments, risk=risk)


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _iso_at(args) -> str:
    return args.at


def add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--store", default=None,
                   help="store directory (default: $DESK_STORE or data/desk)")


def resolve_store(args) -> str:
    return args.store or __import__("os").environ.get("DESK_STORE", "data/desk")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="desk.cli",
                                     description="Paper options smile + commitment desk")
    add_common(parser)
    sub = parser.add_subparsers(dest="cmd", required=True)

    # market -------------------------------------------------------------
    p = sub.add_parser("market")
    msub = p.add_subparsers(dest="market_cmd", required=True)
    pv = msub.add_parser("versions")
    pv.add_argument("--expiry")

    # valuation ----------------------------------------------------------
    p = sub.add_parser("valuation")
    vsub = p.add_subparsers(dest="val_cmd", required=True)
    vb = vsub.add_parser("band")
    vb.add_argument("--expiry", required=True)
    vb.add_argument("--strike", type=float, required=True)
    vb.add_argument("--type", default="CALL")
    vb.add_argument("--qty", type=float, default=1.0)
    vb.add_argument("--multiplier", type=float, default=1.0)
    vb.add_argument("--surface", default=None, dest="surface_version_id")
    vb.add_argument("--at", default=None)

    # risk ---------------------------------------------------------------
    p = sub.add_parser("risk")
    rsub = p.add_subparsers(dest="risk_cmd", required=True)
    rl = rsub.add_parser("lines")
    rb = rsub.add_parser("set-balance")
    rb.add_argument("--line", required=True)
    rb.add_argument("--remaining", type=float, default=None)
    rb.add_argument("--capacity", type=float, default=None)
    rb.add_argument("--slots", type=int, default=None)

    # inquiries ----------------------------------------------------------
    p = sub.add_parser("inquiry")
    isub = p.add_subparsers(dest="inq_cmd", required=True)
    ic = isub.add_parser("create")
    ic.add_argument("--customer-id", required=True)
    ic.add_argument("--customer-name", required=True)
    ic.add_argument("--group", required=True)
    ic.add_argument("--expiry", required=True)
    ic.add_argument("--strike", type=float, required=True)
    ic.add_argument("--qty", type=float, default=1.0)
    ic.add_argument("--multiplier", type=float, default=1.0)
    ic.add_argument("--at", required=True)
    ic.add_argument("--surface", default=None, dest="surface_version_id")
    ic.add_argument("--idem-key", default=None)
    ic.add_argument("--note", default="")
    ir = isub.add_parser("renew")
    ir.add_argument("--id", required=True)
    ir.add_argument("--at", required=True)
    ir.add_argument("--note", default="customer returns")

    # quotes -------------------------------------------------------------
    p = sub.add_parser("quote")
    qsub = p.add_subparsers(dest="quote_cmd", required=True)
    qf = qsub.add_parser("firm")
    qf.add_argument("--inquiry", required=True)
    qf.add_argument("--risk-line", required=True)
    qf.add_argument("--at", required=True)
    qf.add_argument("--valid-until", default=None)
    qf.add_argument("--valid-minutes", type=int, default=None)
    qf.add_argument("--price-side", default="ask", choices=["bid", "mid", "ask"])
    qf.add_argument("--surface", default=None, dest="surface_version_id")
    qf.add_argument("--idem-key", default=None)
    qf.add_argument("--note", default="")
    qc = qsub.add_parser("conditional")
    qc.add_argument("--inquiry", required=True)
    qc.add_argument("--risk-line", required=True)
    qc.add_argument("--at", required=True)
    qc.add_argument("--blocked-by", default=None)
    qc.add_argument("--reason", default="quota occupied by another live commitment")
    qc.add_argument("--idem-key", default=None)

    # intent -------------------------------------------------------------
    p = sub.add_parser("intent")
    isub2 = p.add_subparsers(dest="intent_cmd", required=True)
    it = isub2.add_parser("record")
    it.add_argument("--inquiry", required=True)
    it.add_argument("--at", required=True)
    it.add_argument("--idem-key", default=None)
    it.add_argument("--note", default="")

    # commitments --------------------------------------------------------
    p = sub.add_parser("commitment")
    csub = p.add_subparsers(dest="cmt_cmd", required=True)
    cb = csub.add_parser("book")
    cb.add_argument("--customer-id", required=True)
    cb.add_argument("--customer-name", required=True)
    cb.add_argument("--group", required=True)
    cb.add_argument("--expiry", required=True)
    cb.add_argument("--strike", type=float, required=True)
    cb.add_argument("--qty", type=float, default=1.0)
    cb.add_argument("--multiplier", type=float, default=1.0)
    cb.add_argument("--risk-line", required=True)
    cb.add_argument("--at", required=True)
    cb.add_argument("--confirm-at", default=None)
    cb.add_argument("--confirmed-by", default=None)
    cb.add_argument("--surface", default=None, dest="surface_version_id")
    cb.add_argument("--idem-key", required=True)
    cb.add_argument("--source-inquiry", default=None)
    cb.add_argument("--valid-minutes", type=int, default=120)
    cb.add_argument("--note", default="single entry+confirmation command")
    ca = csub.add_parser("accept")
    ca.add_argument("--id", required=True)
    ca.add_argument("--at", required=True)
    ca.add_argument("--idem-key", required=True)
    ca.add_argument("--confirmed-by", default=None)
    cm = csub.add_parser("amend")
    cm.add_argument("--id", required=True)
    cm.add_argument("--qty", type=float, required=True)
    cm.add_argument("--at", required=True)
    cm.add_argument("--reason", default="客户改量")
    cm.add_argument("--idem-key", default=None)
    ce = csub.add_parser("expire-due")
    ce.add_argument("--at", required=True)
    cs = csub.add_parser("show")
    cs.add_argument("--id", required=True)
    ch = csub.add_parser("history")
    ch.add_argument("--id", required=True)
    cv = csub.add_parser("version")
    cv.add_argument("--id", required=True)
    cl = csub.add_parser("list")

    # receipts -----------------------------------------------------------
    p = sub.add_parser("receipt")
    rsub2 = p.add_subparsers(dest="receipt_cmd", required=True)
    rl2 = rsub2.add_parser("list")
    rs = rsub2.add_parser("show")
    rs.add_argument("--id", required=True)

    # seat-fee billing window (task 2430) --------------------------------
    p = sub.add_parser("seat", help="有效保价席位费：区间/费率/钱包/减免/扣账/复查")
    ssub = p.add_subparsers(dest="seat_cmd", required=True)
    ssub.add_parser("rates")
    ssub.add_parser("wallets")
    sj = ssub.add_parser("journal")
    sj.add_argument("--wallet", default=None)
    ssub.add_parser("intervals")
    ssub.add_parser("exemptions")
    ssub.add_parser("payments")
    sa = ssub.add_parser("audit")
    sp = ssub.add_parser("position")
    sp.add_argument("--customer-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store_path = resolve_store(args)
    store, market, risk, cmts = build_services(store_path)
    billing = build_billing(store, cmts, risk) if args.cmd == "seat" else None
    try:
        if args.cmd == "market" and args.market_cmd == "versions":
            _print(market.versions(args.expiry))
        elif args.cmd == "valuation" and args.val_cmd == "band":
            _print(market.valuation(
                expiry=args.expiry, strike=args.strike, option_type=args.type,
                qty=args.qty, multiplier=args.multiplier,
                version_id=args.surface_version_id, at=args.at))
        elif args.cmd == "risk" and args.risk_cmd == "lines":
            _print(risk.lines())
        elif args.cmd == "risk" and args.risk_cmd == "set-balance":
            _print(risk.set_balance(args.line, risk_remaining=args.remaining,
                                    risk_capacity=args.capacity, slot_capacity=args.slots))
        elif args.cmd == "inquiry" and args.inq_cmd == "create":
            _print(cmts.record_inquiry(
                customer_id=args.customer_id, customer_name=args.customer_name,
                group=args.group, expiry=args.expiry, strike=args.strike,
                qty=args.qty, multiplier=args.multiplier, at=args.at,
                surface_version_id=args.surface_version_id, idem_key=args.idem_key,
                note=args.note))
        elif args.cmd == "inquiry" and args.inq_cmd == "renew":
            _print(cmts.renew_inquiry(args.id, at=args.at, note=args.note))
        elif args.cmd == "quote" and args.quote_cmd == "firm":
            valid_until = args.valid_until
            if not valid_until:
                from .model import parse_ts
                import datetime as _dt
                vu = parse_ts(args.at) + _dt.timedelta(minutes=args.valid_minutes or 120)
                valid_until = vu.isoformat(timespec="seconds")
            _print(cmts.issue_firm_quote(
                inquiry_id=args.inquiry, risk_line_id=args.risk_line,
                valid_until=valid_until, at=args.at, price_side=args.price_side,
                surface_version_id=args.surface_version_id, idem_key=args.idem_key,
                note=args.note))
        elif args.cmd == "quote" and args.quote_cmd == "conditional":
            _print(cmts.issue_conditional_suspended(
                inquiry_id=args.inquiry, risk_line_id=args.risk_line, at=args.at,
                blocked_by=args.blocked_by, reason=args.reason, idem_key=args.idem_key))
        elif args.cmd == "intent" and args.intent_cmd == "record":
            _print(cmts.record_intent(inquiry_id=args.inquiry, at=args.at,
                                      idem_key=args.idem_key, note=args.note))
        elif args.cmd == "commitment" and args.cmt_cmd == "book":
            _print(cmts.book_confirmed_command(
                customer_id=args.customer_id, customer_name=args.customer_name,
                group=args.group, expiry=args.expiry, strike=args.strike, qty=args.qty,
                risk_line_id=args.risk_line, at=args.at, confirm_at=args.confirm_at,
                confirmed_by=args.confirmed_by, surface_version_id=args.surface_version_id,
                multiplier=args.multiplier, idem_key=args.idem_key,
                source_inquiry_id=args.source_inquiry, valid_minutes=args.valid_minutes,
                note=args.note))
        elif args.cmd == "commitment" and args.cmt_cmd == "accept":
            _print(cmts.accept(args.id, at=args.at, idem_key=args.idem_key,
                               confirmed_by=args.confirmed_by))
        elif args.cmd == "commitment" and args.cmt_cmd == "amend":
            _print(cmts.amend_qty(args.id, args.qty, at=args.at, reason=args.reason,
                                   idem_key=args.idem_key))
        elif args.cmd == "commitment" and args.cmt_cmd == "expire-due":
            _print(cmts.expire_due(at=args.at))
        elif args.cmd == "commitment" and args.cmt_cmd == "show":
            _print(cmts.get_commitment(args.id))
        elif args.cmd == "commitment" and args.cmt_cmd == "history":
            _print(cmts.history(args.id))
        elif args.cmd == "commitment" and args.cmt_cmd == "version":
            _print(cmts.version_lookup(args.id))
        elif args.cmd == "commitment" and args.cmt_cmd == "list":
            _print(cmts.list_commitments())
        elif args.cmd == "receipt" and args.receipt_cmd == "list":
            _print(cmts.receipts())
        elif args.cmd == "receipt" and args.receipt_cmd == "show":
            _print(cmts.get_receipt(args.id))
        elif args.cmd == "seat" and args.seat_cmd == "rates":
            _print(billing.list_rates())
        elif args.cmd == "seat" and args.seat_cmd == "wallets":
            _print(billing.list_wallets())
        elif args.cmd == "seat" and args.seat_cmd == "journal":
            _print(billing.wallet_journal(args.wallet))
        elif args.cmd == "seat" and args.seat_cmd == "intervals":
            _print(billing.list_intervals())
        elif args.cmd == "seat" and args.seat_cmd == "exemptions":
            _print(billing.list_exemptions())
        elif args.cmd == "seat" and args.seat_cmd == "payments":
            _print(billing.list_payments())
        elif args.cmd == "seat" and args.seat_cmd == "audit":
            _print(billing.audit())
        elif args.cmd == "seat" and args.seat_cmd == "position":
            _print(billing.account_position(args.customer_id))
        else:  # pragma: no cover
            parser.print_help()
            return 2
        return 0
    except (DomainError, RiskError, CommitmentError, BillingError,
            KeyError, ValueError) as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__,
                          "message": str(exc)}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
