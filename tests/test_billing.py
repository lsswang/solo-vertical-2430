"""Tests for task 2430: expiry-at-entry fix + seat-fee billing window."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from desk.billing import (BillingError, BillingService, ContractTerm,
                          ExemptionStatus, PaymentKind)
from desk.model import JsonStore
from desk import scenario as sc
from desk.seat_scenario import (EXM_A_NEW, EXM_B_STANDING,
                                run_seat_window)

REPO = Path(__file__).resolve().parents[1]


class ExpiryEntryTests(unittest.TestCase):
    """The mandated 到期小测: the normal inquiry entry closes an expired quote
    for real, while the on-time return keeps its locked protection."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.market, self.risk, self.cmts = sc.build_services(
            Path(self.tmp.name))
        sc.seed_market(self.market)
        sc.seed_risks(self.risk)

    def tearDown(self):
        self.tmp.cleanup()

    def test_on_time_renewal_keeps_lock_then_late_renewal_closes(self):
        inq = self.cmts.record_inquiry(
            customer_id="CUST_A", customer_name="甲", group="GRP_A",
            expiry=sc.E_OLD, strike=90, at=sc.T(9, 45),
            surface_version_id=sc.V1_OLD, idem_key="T-A-INQ")
        q = self.cmts.issue_firm_quote(
            inquiry_id=inq["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            valid_until=sc.T(12, 0), at=sc.T(10, 0),
            surface_version_id=sc.V1_OLD, idem_key="T-A-Q")
        cid = q["commitment_id"]

        live = self.cmts.renew_inquiry(inq["inquiry_id"], at=sc.T(11, 40))
        prot = live["rights"]["price_protection"]
        self.assertEqual(prot["kind"], "LOCKED_FIRM_QUOTE")
        self.assertEqual(prot["seconds_remaining"], 1200)
        self.assertEqual(self.risk.get_line("LIC-DAY-ONE")["slot_used"], 1)

        late = self.cmts.renew_inquiry(inq["inquiry_id"], at=sc.T(12, 5))
        after = late["rights"]["price_protection"]
        self.assertEqual(after["kind"], "EXPIRED_QUOTE_ARCHIVE_ONLY")
        # The entry itself performed the lifecycle close...
        self.assertIn(cid, late["rights"]["closed_at_recheck"])
        self.assertEqual(self.cmts.get_commitment(cid)["state"], "EXPIRED")
        occ = self.risk.occupations_for_commitment(cid)[0]
        self.assertEqual(occ["status"], "RELEASED")
        self.assertEqual(self.risk.get_line("LIC-DAY-ONE")["slot_used"], 0)
        # ...and an expiry receipt was emitted for the close.
        self.assertTrue(any(r["kind"] == "EXPIRY_RECEIPT"
                            and r.get("commitment_id") == cid
                            for r in self.cmts.receipts()))

    def test_standalone_expired_probe_script_passes(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "known_issues" / "expired.py")],
            cwd=str(REPO), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Control:", proc.stdout)


class BillingUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store, self.market, self.risk, self.cmts = sc.build_services(self.root)
        sc.seed_market(self.market)
        sc.seed_risks(self.risk)
        self.bill = BillingService(self.store, cmts=self.cmts, risk=self.risk)
        self.bill.upsert_rate_card(group_id="GRP_A", group_name="Alpha",
                                   rate_per_minute=1.0, at=sc.T(8, 50))
        self.bill.open_wallet(wallet_id="WAL-A", customer_id="CUST_A",
                              customer_name="甲", group_id="GRP_A",
                              group_name="Alpha", opening_balance=1000.0,
                              at=sc.T(8, 50))
        inq = self.cmts.record_inquiry(
            customer_id="CUST_A", customer_name="甲", group="GRP_A",
            expiry=sc.E_OLD, strike=90, at=sc.T(9, 45),
            surface_version_id=sc.V1_OLD, idem_key="B-A-INQ")
        self.q = self.cmts.issue_firm_quote(
            inquiry_id=inq["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            valid_until=sc.T(12, 0), at=sc.T(10, 0),
            surface_version_id=sc.V1_OLD, idem_key="B-A-Q")
        self.cid = self.q["commitment_id"]
        self.cmts.expire_due(at=sc.T(12, 0))

    def tearDown(self):
        self.tmp.cleanup()

    def test_interval_tracks_full_window_and_charge_math(self):
        iv = self.bill.register_interval_from_commitment(
            self.cid, at=sc.T(13, 0), contract_term=ContractTerm.PREPAY_FULL_PERIOD)
        self.assertEqual(iv["planned_minutes"], 120)
        self.assertEqual(iv["billable_minutes"], 120)
        self.assertEqual(iv["end_reason"], "NATURAL_EXPIRY")
        pay = self.bill.charge_interval(iv["interval_id"], at=sc.T(13, 5),
                                        idem_key="B-A-CHARGE")
        self.assertEqual(pay["gross_amount"], 120.0)
        self.assertEqual(pay["amount"], 120.0)
        self.assertEqual(self.bill.get_wallet("WAL-A")["balance"], 880.0)
        # Idempotent replay returns the same original payment, no second debit.
        again = self.bill.charge_interval(iv["interval_id"], at=sc.T(13, 5),
                                          idem_key="B-A-CHARGE")
        self.assertEqual(again["payment_id"], pay["payment_id"])
        self.assertEqual(len(self.bill.list_payments()), 1)
        audit = self.bill.audit()
        self.assertTrue(audit["all_ok"], audit["checks"])

    def test_conditional_and_intent_commitments_are_not_billable(self):
        inq_b = self.cmts.record_inquiry(
            customer_id="CUST_B", customer_name="乙", group="GRP_B",
            expiry=sc.E_NEW, strike=121, at=sc.T(11, 5),
            surface_version_id=sc.V2_NEW, idem_key="B-B-INQ")
        qb = self.cmts.issue_conditional_suspended(
            inquiry_id=inq_b["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            at=sc.T(11, 9), blocked_by=self.cid, idem_key="B-B-COND")
        with self.assertRaises(BillingError):
            self.bill.register_interval_from_commitment(qb["commitment_id"])
        self.assertEqual(self.bill.list_intervals(), [])
        # Only the firm quote is in the billing scope.
        self.assertEqual([c["commitment_id"] for c in self.bill.billable_commitments()],
                         [self.cid])

    def test_shorten_changes_only_minutes(self):
        iv = self.bill.register_interval_from_commitment(self.cid, at=sc.T(13, 0))
        # Simulate a verified shorter real occupancy (same start, end 11:40).
        adj = self.bill.shorten_interval(
            iv["interval_id"], at=sc.T(13, 15), verified_end_at=sc.T(11, 40),
            reason="test shortening", idem_key="B-SHORT")
        self.assertEqual(adj["billable_minutes"], 100)
        self.assertEqual(adj["shortened_minutes"], 20)
        self.assertEqual(adj["started_at"], iv["started_at"])
        self.assertEqual(adj["occupation_id"], iv["occupation_id"])
        self.assertEqual(adj["group_id"], "GRP_A")
        # Replay with the same idempotency key does not append another event.
        adj2 = self.bill.shorten_interval(
            iv["interval_id"], at=sc.T(13, 15), used_minutes=100,
            reason="test shortening", idem_key="B-SHORT")
        self.assertEqual(len([e for e in adj2["events"]
                              if e["type"] == "OCCUPANCY_SHORTENED"]), 1)

    def test_preexisting_exemption_cannot_be_revoked(self):
        self.bill.seed_exemption(
            exemption_id="EXM-OLD", kind="STANDING_GROUP", origin="PREEXISTING",
            customer_id="CUST_A", customer_name="甲", group_id="GRP_A",
            group_name="Alpha", benefit_type="PERCENT_DISCOUNT",
            benefit_value=0.5, granted_at="2026-12-01T09:00:00+08:00",
            status=ExemptionStatus.ACTIVE)
        with self.assertRaises(BillingError) as cm:
            self.bill.revoke_exemption("EXM-OLD", at=sc.T(13, 25), reason="drill")
        self.assertIn("PREEXISTING_EXEMPTION_PROTECTED", str(cm.exception))
        self.assertEqual(self.bill.get_exemption("EXM-OLD")["status"], "ACTIVE")

    def test_wallet_insufficient_funds_rejected(self):
        self.bill.open_wallet(wallet_id="WAL-POOR", customer_id="CUST_P",
                             customer_name="穷户", group_id="GRP_X",
                             group_name="X", opening_balance=5.0, at=sc.T(8, 50))
        iv = self.bill.register_interval_from_commitment(
            self.cid, at=sc.T(13, 0))
        iv["wallet_id"] = "WAL-POOR"  # route the 120 charge at the 5-coin wallet
        self.store.update("guarantee_intervals", "interval_id",
                          iv["interval_id"], {"wallet_id": "WAL-POOR"})
        with self.assertRaises(BillingError):
            self.bill.charge_interval(iv["interval_id"], at=sc.T(13, 5),
                                      idem_key="B-POOR")


class WindowScenarioTests(unittest.TestCase):
    def test_full_approach_b_window_books_the_verified_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            rep = run_seat_window(Path(tmp), write_artifacts=False)
        self.assertTrue(rep["audit"]["all_ok"], rep["audit_checks_failed"])
        self.assertTrue(rep["expired_probe"]["passed"])
        a, b = rep["position_A"], rep["position_B"]
        # 甲: prepay 120 -> conditional full relief 120 -> revocation supplement 120
        self.assertEqual(a["wallet_id"], "WAL-CUST_A")
        self.assertEqual(a["balance"], 880.0)
        self.assertEqual(a["net_paid"], 120.0)
        kinds_a = [(p["kind"], p["amount"], p["direction"]) for p in a["payments"]]
        self.assertIn((PaymentKind.ORIGINAL_CHARGE, 120.0, "DEBIT"), kinds_a)
        self.assertIn((PaymentKind.EXEMPTION_RELIEF, 120.0, "CREDIT"), kinds_a)
        self.assertIn((PaymentKind.SUPPLEMENT, 120.0, "DEBIT"), kinds_a)
        ex_a = next(e for e in a["exemptions"] if e["exemption_id"] == EXM_A_NEW)
        self.assertEqual(ex_a["status"], ExemptionStatus.REVOKED)
        self.assertEqual(ex_a["lost_at"], "2026-12-04T13:25:00+08:00")
        # 乙: 25 used minutes * 0.8 = 20, existing 50% waiver -> net 10
        self.assertEqual(b["balance"], 990.0)
        self.assertEqual(b["net_paid"], 10.0)
        pay_b = next(p for p in b["payments"]
                     if p["kind"] == PaymentKind.ORIGINAL_CHARGE)
        self.assertEqual(pay_b["amount"], 10.0)
        ex_b = next(e for e in b["exemptions"] if e["exemption_id"] == EXM_B_STANDING)
        self.assertEqual(ex_b["status"], ExemptionStatus.ACTIVE)
        self.assertIsNone(ex_b["lost_at"])
        iv_b = next(i for i in b["intervals"])
        self.assertEqual((iv_b["planned_minutes"], iv_b["billable_minutes"],
                          iv_b["shortened_minutes"]), (60, 25, 35))
        # The protection guard fired and the audit has zero failures.
        self.assertTrue(rep["preexisting_protection_guard"]["blocked"])
        self.assertEqual(rep["audit_checks_failed"], [])
        # Conclusion answers the opening question with GRP_A.
        self.assertEqual(rep["conclusion"]["billed_group_for_morning_guarantee"], "GRP_A")
        self.assertEqual(rep["conclusion"]["account_B_final"]["harmed_by_A_events"], False)

    def test_artifacts_written_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "art"
            rep = run_seat_window(Path(tmp) / "store", art_dir=art,
                                  write_artifacts=True)
            self.assertTrue((art / "seat_window_report.json").exists())
            self.assertTrue((art / "audit.json").exists())
            self.assertTrue((art / "ledger_snapshot.json").exists())
            pays = list((art / "payments").glob("PAY-*.json"))
            self.assertEqual(len(pays), rep["audit"]["payment_count"])
            audit_doc = json.loads((art / "audit.json").read_text(encoding="utf-8"))
            self.assertTrue(audit_doc["all_ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
