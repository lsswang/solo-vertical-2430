"""An ordinary inquiry recheck observes its own expired paper quote."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desk import scenario as sc


def check():
    with TemporaryDirectory() as work:
        _, market, risk, desk = sc.build_services(Path(work))
        sc.seed_market(market)
        sc.seed_risks(risk)
        inquiry = desk.record_inquiry(
            customer_id="CUST_A", customer_name="训练甲", group="GRP_A",
            expiry=sc.E_OLD, strike=90, at=sc.T(9, 45), surface_version_id=sc.V1_OLD,
        )
        desk.issue_firm_quote(
            inquiry_id=inquiry["inquiry_id"], risk_line_id="LIC-DAY-ONE",
            valid_until=sc.T(12, 0), at=sc.T(10, 0), surface_version_id=sc.V1_OLD,
        )
        live = desk.renew_inquiry(inquiry["inquiry_id"], at=sc.T(11, 40))
        protection = live["rights"]["price_protection"]
        assert protection["kind"] == "LOCKED_FIRM_QUOTE" and protection["seconds_remaining"] == 1200
        print("Control: valid contract locks its price and a single paper slot before noon.", flush=True)
        late = desk.renew_inquiry(inquiry["inquiry_id"], at=sc.T(12, 5))
        after = late["rights"]["price_protection"]["kind"]
        occupied = risk.get_line("LIC-DAY-ONE")["slot_used"]
        assert (after, occupied) == ("EXPIRED_QUOTE_ARCHIVE_ONLY", 0), (
            f"D03_EXPIRED: expected archived quote and zero used slots, got {after} and {occupied}"
        )


if __name__ == "__main__":
    check()
