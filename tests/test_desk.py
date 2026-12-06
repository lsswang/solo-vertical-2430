"""Checks for the paper options smile + commitment desk (stdlib unittest)."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from desk.cli import main as cli_main
from desk.commitments import CommitmentService
from desk.market import MarketService, verify_patch
from desk.model import JsonStore
from desk.pricing import black76_call, DomainError
from desk.risk import RiskService, RiskError
from desk import scenario as sc


class PricingTests(unittest.TestCase):
    def test_black76_atm_matches_known_value(self):
        q = black76_call(forward=100.0, strike=100.0, sigma=0.20,
                          t_years=1.0, rate=0.02)
        # Hand-checkable: d1=0.1, d2=-0.1 -> C ~ 7.80
        self.assertAlmostEqual(q.d1, 0.1, places=6)
        self.assertAlmostEqual(q.d2, -0.1, places=6)
        self.assertGreater(q.price, 7.7)
        self.assertLess(q.price, 7.9)
        self.assertAlmostEqual(q.delta, 0.9801987 * 0.5398278, places=4)

    def test_deep_itm_call_near_intrinsic(self):
        q = black76_call(forward=100.0, strike=90.0, sigma=0.25,
                          t_years=14 / 365, rate=0.02)
        self.assertGreater(q.price, 9.5)  # intrinsic 10 discounted-ish

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            black76_call(100, 100, 0.0, 1.0)


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JsonStore(self.tmp.name)
        self.market = MarketService(self.store)
        sc.seed_market(self.market)

    def tearDown(self):
        self.tmp.cleanup()

    def test_anchor_band_and_interpolation(self):
        v = self.market.valuation(expiry=sc.E_OLD, strike=90,
                                  version_id=sc.V1_OLD, at=sc.T(9, 45))
        self.assertEqual(v["vol_legs"]["basis_bid"], "anchor")
        self.assertLess(v["band_unit"]["bid"], v["band_unit"]["ask"])
        # interior strike 95 is between anchors 90 and 100 -> interpolated
        v2 = self.market.valuation(expiry=sc.E_OLD, strike=95,
                                   version_id=sc.V1_OLD, at=sc.T(9, 45))
        self.assertEqual(v2["vol_legs"]["basis_bid"], "interpolated")
        self.assertEqual(v2["vol_legs"]["interpolation_segment"], [90, 100])

    def test_no_extrapolation_beyond_wings(self):
        from desk.pricing import DomainError
        with self.assertRaises(DomainError):
            self.market.valuation(expiry=sc.E_OLD, strike=80,
                                  version_id=sc.V1_OLD, at=sc.T(9, 45))
        # after the 11:00 jump, 90 is below the new low anchor 99
        with self.assertRaises(DomainError) as cm:
            self.market.valuation(expiry=sc.E_OLD, strike=90, at=sc.T(11, 1))
        self.assertIn("OUTSIDE_CALIBRATION_DOMAIN", str(cm.exception))

    def test_patch_cannot_move_expiry(self):
        from desk.pricing import DomainError
        with self.assertRaises(DomainError) as cm:
            self.market.valuation(expiry=sc.E_NEW, strike=100,
                                  version_id=sc.V1_OLD, at=sc.T(9, 25))
        self.assertIn("SURFACE_EXPIRY_MISMATCH", str(cm.exception))

    def test_patch_hash_verifies_and_versions_immutable(self):
        v1 = self.market.get_version(sc.V1_OLD)
        self.assertTrue(verify_patch(v1))
        # publishing V2 supersedes active lookup but keeps V1 byte-stable
        before = json.dumps(v1, ensure_ascii=False, sort_keys=True, default=str)
        self.market.publish_surface(
            expiry=sc.E_OLD, forward=101.0, published_at=sc.T(10, 0),
            source="test-correction", anchors=[
                {"strike": 90, "bid_vol": 0.23, "ask_vol": 0.25},
                {"strike": 100, "bid_vol": 0.18, "ask_vol": 0.20},
                {"strike": 110, "bid_vol": 0.21, "ask_vol": 0.23}])
        after = self.market.get_version(sc.V1_OLD)
        self.assertEqual(before, json.dumps(after, ensure_ascii=False,
                                            sort_keys=True, default=str))
        self.assertEqual(after["status"], "SUPERSEDED")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.market, self.risk, self.cmts = sc.build_services(
            Path(self.tmp.name))
        sc.seed_market(self.market)
        sc.seed_risks(self.risk)

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_scripted_arc(self):
        # Beat 1: middle anchor trade
        book = self.cmts.book_confirmed_command(
            customer_id="CUST_D", customer_name="丁", group="GRP_DRILL",
            expiry=sc.E_OLD, strike=100, qty=1, risk_line_id="LIC-DRILL",
            at=sc.T(9, 10), confirm_at=sc.T(9, 12),
            surface_version_id=sc.V1_OLD, idem_key="D1")
        cid = book["commitment_id"]
        self.assertEqual(book["state"], "FILLED")
        # repeated acceptance -> first state
        again = self.cmts.accept(cid, at=sc.T(9, 15), idem_key="D1-ACC")
        self.assertTrue(again.get("_duplicate"))
        # amend qty keeps first booking
        self.cmts.amend_qty(cid, 2, at=sc.T(9, 20), idem_key="D1-AMD")
        h = self.cmts.history(cid)
        self.assertEqual(h["first_booking"]["contract"]["qty"], 1)
        self.assertEqual(h["events"][0]["type"], "QUOTE_ISSUED")
        self.assertTrue(any(e["type"] == "QTY_AMENDED" for e in h["events"]))

        # Beat 3: risk balance zero blocks an equal commitment
        self.risk.set_balance("LIC-EMPTY", risk_remaining=0.0)
        inq = self.cmts.record_inquiry(
            customer_id="CUST_D", customer_name="丁", group="GRP_DRILL",
            expiry=sc.E_OLD, strike=100, at=sc.T(9, 31),
            surface_version_id=sc.V1_OLD, idem_key="E1")
        with self.assertRaises(RiskError):
            self.cmts.issue_firm_quote(inquiry_id=inq["inquiry_id"],
                                       risk_line_id="LIC-EMPTY",
                                       valid_until=sc.T(10, 32), at=sc.T(9, 32),
                                       idem_key="E1Q")
        self.assertIsNone(self.cmts._commitment_by_idem("E1Q"))

        # A firm quote holds the single day slot until noon
        inq_a = self.cmts.record_inquiry(
            customer_id="CUST_A", customer_name="甲", group="GRP_A",
            expiry=sc.E_OLD, strike=90, at=sc.T(9, 45),
            surface_version_id=sc.V1_OLD, idem_key="A-INQ")
        qa = self.cmts.issue_firm_quote(
            inquiry_id=inq_a["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            valid_until=f"{sc.DAY}T12:00:00+08:00", at=sc.T(10, 0),
            surface_version_id=sc.V1_OLD, idem_key="A-Q")
        cid_a = qa["commitment_id"]
        line = self.risk.get_line("LIC-DAY-ONE")
        self.assertEqual(line["slot_used"], 1)

        # B blocked at firm stage -> suspended conditional, no occupation
        inq_b = self.cmts.record_inquiry(
            customer_id="CUST_B", customer_name="乙", group="GRP_B",
            expiry=sc.E_NEW, strike=121, at=sc.T(11, 5),
            surface_version_id=sc.V2_NEW, idem_key="B-INQ")
        with self.assertRaises(RiskError):
            self.cmts.issue_firm_quote(
                inquiry_id=inq_b["inquiry_id"], risk_line_id="LIC-DAY-ONE",
                valid_until=f"{sc.DAY}T12:30:00+08:00", at=sc.T(11, 8),
                idem_key="B-Q-ATTEMPT")
        qb = self.cmts.issue_conditional_suspended(
            inquiry_id=inq_b["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            at=sc.T(11, 9), blocked_by=cid_a, idem_key="B-COND")
        self.assertEqual(qb["state"], "CONDITIONAL_SUSPENDED")
        self.assertIsNone(qb["occupation_id"])

        # A returns at 11:40: locked rights + current wing unsupported
        ren = self.cmts.renew_inquiry(inq_a["inquiry_id"], at=sc.T(11, 40))
        prot = ren["rights"]["price_protection"]
        self.assertEqual(prot["kind"], "LOCKED_FIRM_QUOTE")
        self.assertEqual(prot["seconds_remaining"], 1200)
        self.assertFalse(ren["current_basis"]["ok"])

        # Noon expiry releases the slot
        expired = self.cmts.expire_due(at=f"{sc.DAY}T12:00:00+08:00")
        self.assertIn(cid_a, [e["commitment_id"] for e in expired])
        self.assertEqual(self.cmts.get_commitment(cid_a)["state"], "EXPIRED")
        line = self.risk.get_line("LIC-DAY-ONE")
        self.assertEqual(line["slot_used"], 0)
        self.assertAlmostEqual(line["risk_remaining"], 100.0, places=6)

        # 12:05 the mandated new-expiry command books B with confirmation
        fb = self.cmts.book_confirmed_command(
            customer_id="CUST_B", customer_name="乙", group="GRP_B",
            expiry=sc.E_NEW, strike=121, qty=1, risk_line_id="LIC-DAY-ONE",
            at=f"{sc.DAY}T12:05:00+08:00",
            confirm_at=f"{sc.DAY}T12:06:00+08:00",
            surface_version_id=sc.V2_NEW, idem_key="B-BOOK",
            source_inquiry_id=inq_b["inquiry_id"])
        cid_b = fb["commitment_id"]
        self.assertEqual(fb["state"], "FILLED")
        vl = self.cmts.version_lookup(cid_b)
        self.assertEqual(vl["surface_version"]["version_id"], sc.V2_NEW)
        self.assertTrue(vl["surface_version"]["hash_verified"])

        # Idempotent re-run of the same mandated command returns the same id
        fb2 = self.cmts.book_confirmed_command(
            customer_id="CUST_B", customer_name="乙", group="GRP_B",
            expiry=sc.E_NEW, strike=121, qty=1, risk_line_id="LIC-DAY-ONE",
            at=f"{sc.DAY}T12:05:00+08:00",
            confirm_at=f"{sc.DAY}T12:06:00+08:00",
            surface_version_id=sc.V2_NEW, idem_key="B-BOOK",
            source_inquiry_id=inq_b["inquiry_id"])
        self.assertTrue(fb2.get("_duplicate"))
        self.assertEqual(fb2["commitment_id"], cid_b)

    def test_cli_version_query(self):
        book = self.cmts.book_confirmed_command(
            customer_id="CUST_B", customer_name="乙", group="GRP_B",
            expiry=sc.E_NEW, strike=121, qty=1, risk_line_id="LIC-DRILL",
            at=sc.T(11, 10), confirm_at=sc.T(11, 20),
            surface_version_id=sc.V2_NEW, idem_key="CLI-BOOK")
        cid = book["commitment_id"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--store", self.tmp.name, "commitment", "version",
                           "--id", cid])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["surface_version"]["version_id"], sc.V2_NEW)
        self.assertTrue(out["surface_version"]["hash_verified"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
