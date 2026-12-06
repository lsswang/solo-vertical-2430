#!/usr/bin/env bash
# End-to-end runner for task 2430: seat-fee billing window.
#   1) all unit tests (desk 2199 + billing 2430)
#   2) the mandated expiry mini-test (known_issues/expired.py)
#   3) regenerate the canonical quote-desk worktree demo (run_demo.sh),
#      whose normal inquiry entry now closes expired quotes for real
#   4) run the chosen settlement path (Approach B: conditional exemption
#      commitment -> per-contract collection/refund -> eligibility revocation
#      -> audit every deduction)
#   5) CLI audit of the billing store
# Produces artifacts/SEAT_FEE_SETTLEMENT.md + artifacts/seat_fee/*.
set -euo pipefail
cd "$(dirname "$0")"
umask 022

mkdir -p artifacts/seat_fee

echo "################################################################"
echo "# 1) unit checks (18 tests: quote desk + seat billing)"
echo "################################################################"
python3 -m unittest discover -s tests -v 2>&1 | tee artifacts/seat_fee/unittest.txt

echo
echo "################################################################"
echo "# 2) 到期小测：同一份合法报价的限时重询（通常查询入口真正结束）"
echo "################################################################"
python3 known_issues/expired.py 2>&1 | tee artifacts/seat_fee/expired_probe.log

echo
echo "################################################################"
echo "# 3) 复验原报价台 Git 工作树：重建 Path-1 主台账（含修复后的重询）"
echo "################################################################"
bash run_demo.sh

echo
echo "################################################################"
echo "# 4) 收费窗口：有效保价区间 + 班组费率 + 纸面钱包 + 支付/退补"
echo "################################################################"
python3 -m desk.seat_scenario run 2>&1 | tee artifacts/seat_fee/seat_transcript.txt

echo
echo "################################################################"
echo "# 5) CLI 复查计费台账"
echo "################################################################"
python3 -m desk.cli --store data/seat_fee seat audit \
  > artifacts/seat_fee/cli_audit.json
python3 - <<'PY'
import json
a = json.load(open("artifacts/seat_fee/cli_audit.json", encoding="utf-8"))
print("seat audit all_ok =", a["all_ok"], "| checks =", len(a["checks"]),
      "| balances =", a["wallet_balances"])
assert a["all_ok"], "seat audit failed"
PY

echo
echo "################################################################"
echo "# 5b) 只读复验原报价台 Git 工作树台账 + 到期小测"
echo "################################################################"
python3 -m desk.seat_scenario verify \
  > artifacts/seat_fee/canonical_verify.json
python3 - <<'PY'
import json
v = json.load(open("artifacts/seat_fee/canonical_verify.json", encoding="utf-8"))
a = v["canonical_worktree"]["canonical_quote_A"]
print("canonical A:", a["commitment_id"], a["state"],
      "| occupation:", v["canonical_worktree"]["occupation_A"]["status"],
      "| expired probe passed:", v["expired_probe"]["passed"])
assert a["state"] == "EXPIRED" and v["expired_probe"]["passed"]
PY

# Normalize readability of generated teaching artifacts.
chmod -R a+rX artifacts/seat_fee artifacts/SEAT_FEE_SETTLEMENT.md data/seat_fee 2>/dev/null || true
chmod a+r desk/billing.py desk/seat_scenario.py tests/test_billing.py 2>/dev/null || true

echo
echo "################################################################"
echo "# DONE. Key artifacts:"
echo "  artifacts/SEAT_FEE_SETTLEMENT.md       席位费归组与三问对账结论"
echo "  artifacts/seat_fee/seat_window_report.json  全流程结构化台账"
echo "  artifacts/seat_fee/audit.json          每张扣账复查结果"
echo "  artifacts/seat_fee/ledger_snapshot.json 区间/费率/钱包/减免/支付"
echo "  artifacts/seat_fee/payments/*.json     四张扣账/退补单"
echo "  artifacts/seat_fee/expired_probe.log   到期小测输出"
echo "################################################################"
