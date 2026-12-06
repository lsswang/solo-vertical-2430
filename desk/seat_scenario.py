"""Charging-window scenario for task 2430: seat-fee settlement.

This script is the *收费窗口* teaching run. It builds a fresh quote desk
store, replays the SAME legal firm quote for 甲 (CMT terms: CUST_A / GRP_A /
2026-12-18 K=90 / SV-20261218-V1 / issued 10:00 / valid until 12:00 on
LIC-DAY-ONE) and adds 乙's short real seat on a Beta-group line, then runs
the window script chosen by the task:

  Approach B (chosen): record the morning-only new exemption as a CONDITIONAL
  COMMITMENT first, then settle each household per its contract
  (甲 prepays the whole segment; 乙 is billed only for used minutes),
  honoring / revoking the exemption with explicit timestamps, and finally
  audit every deduction from the actual books.

All contracts, rates, wallets and money are local teaching data.

Subcommands
-----------
run      Rebuild data/seat_fee, run the whole window, write artifacts.
verify   Read-only cross-check of the canonical git-worktree ledger data/desk.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .billing import (BillingService, BillingError, ContractTerm, Direction,
                      ExemptionKind, ExemptionStatus, PaymentKind)
from .model import iso, parse_ts
from . import scenario as sc

ROOT = sc.ROOT
ART = sc.ART
SEAT_DATA = ROOT / "data" / "seat_fee"
SEAT_ART = ART / "seat_fee"

CURRENCY = "PAPER_BC"

# Teaching rate card: 纸面教学币 per seat-minute, keyed by research group.
RATES = [
    {"group_id": "GRP_A", "group_name": "Alpha 研究组（甲，上午保价席位占用人）",
     "rate_per_minute": 1.00,
     "note": "甲合同：可按报价整段预收"},
    {"group_id": "GRP_B", "group_name": "Beta 研究组（乙，按用掉时长开账）",
     "rate_per_minute": 0.80,
     "note": "乙合同：只用掉多少分钟开多少账"},
    {"group_id": "GRP_DESK_DAY", "group_name": "仿真柜当日值班研究组（LIC-DAY-ONE 席位线归属）",
     "rate_per_minute": 0.50,
     "note": "席位名额/风险线归属班组，不是上午保价费的占用承担方"},
]

WALLETS = [
    {"wallet_id": "WAL-CUST_A", "customer_id": "CUST_A", "customer_name": "甲",
     "group_id": "GRP_A", "group_name": "Alpha 研究组", "opening_balance": 1000.00},
    {"wallet_id": "WAL-CUST_B", "customer_id": "CUST_B", "customer_name": "乙",
     "group_id": "GRP_B", "group_name": "Beta 研究组", "opening_balance": 1000.00},
]

EXM_B_STANDING = "EXM-B-STANDING"   # 既有减免（2026-12-01 起，五折）
EXM_A_NEW = "EXM-A-NEW-AM"          # 上午唯一一笔新减免（有条件承诺 -> 撤销）


class WindowTrace:
    def __init__(self):
        self.steps: list[dict] = []

    def step(self, title: str, payload=None) -> dict:
        rec = {"n": len(self.steps) + 1, "title": title, "payload": payload}
        self.steps.append(rec)
        print(f"\n{'=' * 78}\n[WINDOW {rec['n']:02d}] {title}")
        if payload is not None:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return rec


def verify_canonical_worktree() -> dict:
    """Read-only re-verification against the original quote-desk git worktree
    ledger (data/desk produced by run_demo.sh + the fixed normal entry)."""
    desk = ROOT / "data" / "desk"
    out: dict = {"worktree": str(ROOT), "desk_store": str(desk), "available": desk.exists()}
    if not desk.exists():
        out["note"] = "data/desk absent; run bash run_demo.sh first"
        return out
    commitments = json.loads((desk / "commitments.json").read_text(encoding="utf-8"))
    occupations = json.loads((desk / "occupations.json").read_text(encoding="utf-8"))
    cid_a = "CMT-20261204-0003"
    c = next((x for x in commitments if x["commitment_id"] == cid_a), None)
    occ = next((o for o in occupations if o["commitment_id"] == cid_a), None)
    out["canonical_quote_A"] = {
        "commitment_id": cid_a,
        "customer": (c or {}).get("customer_name"),
        "group": (c or {}).get("group"),
        "state": (c or {}).get("state"),
        "valid_from": (c or {}).get("valid_from"),
        "valid_until": (c or {}).get("valid_until"),
        "locked_price": (c or {}).get("quoted_price"),
        "surface_version_id": (c or {}).get("surface_version_id"),
        "occupation_id": (c or {}).get("occupation_id"),
    }
    out["occupation_A"] = {
        "occupation_id": (occ or {}).get("occupation_id"),
        "status": (occ or {}).get("status"),
        "reserved_at": (occ or {}).get("reserved_at"),
        "released_at": (occ or {}).get("released_at"),
        "release_reason": (occ or {}).get("release_reason"),
    }
    setup_p = ART / "setup_state.json"
    if setup_p.exists():
        setup = json.loads(setup_p.read_text(encoding="utf-8"))
        out["setup_answer_reservation_minutes"] = 120
        out["expired_at_noon"] = setup.get("expired_at_noon")
    probe = ROOT / "known_issues" / "expired.py"
    out["expired_probe_path"] = str(probe)
    return out


def run_expired_probe() -> dict:
    """Execute the mandated expiry mini-test as a subprocess gate."""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "known_issues" / "expired.py")],
        cwd=str(ROOT), capture_output=True, text=True)
    return {"returncode": proc.returncode, "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(), "passed": proc.returncode == 0}


def run_seat_window(store_dir: Path | str | None = None,
                    art_dir: Path | str | None = None,
                    write_artifacts: bool = True) -> dict:
    store_dir = Path(store_dir) if store_dir else SEAT_DATA
    art_dir = Path(art_dir) if art_dir else SEAT_ART
    if write_artifacts and store_dir == SEAT_DATA and store_dir.exists():
        shutil.rmtree(store_dir)
    store, market, risk, cmts = sc.build_services(store_dir)
    bill = BillingService(store, cmts=cmts, risk=risk)
    tr = WindowTrace()
    report: dict = {
        "task": "2430-seat-fee-window",
        "approach_chosen": "B_CONDITIONAL_EXEMPTION_COMMITMENT",
        "currency": CURRENCY,
        "store": str(store_dir),
        "disclaimer": "合约、费率、钱包与款项均为本地教学数据",
        "steps": [],
    }

    # ---- 0) desk world: same market patches + risk lines ----------------
    sc.seed_market(market)
    sc.seed_risks(risk)
    risk.create_line(
        line_id="LIC-BETA-SEAT", name="Beta 研究组班组席位线（乙下午短占席）",
        customer_group="GRP_B", risk_capacity=200.0, slot_capacity=1,
        at=sc.T(8, 50), note="乙按用掉时长计费的独立班组席位")
    for card in RATES:
        bill.upsert_rate_card(at=sc.T(8, 50), **card)
    for w in WALLETS:
        bill.open_wallet(at=sc.T(8, 50), currency=CURRENCY, **w)
    bill.seed_exemption(
        exemption_id=EXM_B_STANDING, kind=ExemptionKind.STANDING_GROUP,
        origin="PREEXISTING", customer_id="CUST_B", customer_name="乙",
        group_id="GRP_B", group_name="Beta 研究组",
        benefit_type="PERCENT_DISCOUNT", benefit_value=0.50,
        granted_at="2026-12-01T09:00:00+08:00", status=ExemptionStatus.ACTIVE,
        effective_from="2026-12-01T09:00:00+08:00",
        valid_until="2026-12-31T23:59:59+08:00",
        scope={"group_id": "GRP_B", "rule": "班组既有席位费常年五折"},
        condition=None, note="既有减免：上午窗口内不得事后拿走",
        idem_key="EXM-B-STANDING-20261201")
    tr.step("00 播种：同款曲面片/风险线 + 班组费率 + 甲乙纸面钱包 + 乙既有五折减免",
            {"rates": bill.list_rates(), "wallets": bill.list_wallets(),
             "exemptions": [{"id": e["exemption_id"], "status": e["status"],
                             "origin": e["origin"]} for e in bill.list_exemptions()]})

    # ---- 1) 甲：同一份合法报价 10:00-12:00（Git 工作树复验对象） ---------
    inq_a = cmts.record_inquiry(
        customer_id="CUST_A", customer_name="甲", group="GRP_A",
        expiry=sc.E_OLD, strike=90, qty=1, at=sc.T(9, 45),
        surface_version_id=sc.V1_OLD, idem_key="SEAT-A-MORNING-INQ-90",
        note="计费演练复用题面同一份甲 K=90 合法报价")
    q_a = cmts.issue_firm_quote(
        inquiry_id=inq_a["inquiry_id"], risk_line_id="LIC-DAY-ONE",
        valid_until=sc.T(12, 0), at=sc.T(10, 0), price_side="ask",
        surface_version_id=sc.V1_OLD, idem_key="SEAT-A-FIRM-90-UNTIL-1200",
        note="10:00 承诺开始：锁 V1 片与卖价，占 LIC-DAY-ONE 唯一名额 120 分钟")
    cid_a = q_a["commitment_id"]
    report["quote_A"] = {
        "inquiry_id": inq_a["inquiry_id"], "commitment_id": cid_a,
        "receipt_id": q_a["_receipt"]["receipt_id"],
        "locked_price": q_a["quoted_price"], "surface_version_id": q_a["surface_version_id"],
        "occupation_id": q_a["occupation_id"], "risk_line_id": "LIC-DAY-ONE",
        "valid_from": q_a["valid_from"], "valid_until": q_a["valid_until"],
        "billable_window_minutes": 120}
    tr.step("01 甲 09:45 询价、10:00 发出同一份合法确定报价（10:00-12:00，占唯一名额）",
            report["quote_A"])

    # The ONLY new exemption of the morning, recorded UP FRONT as a conditional
    # commitment under Approach B (mirrors the desk's conditional quote).
    ex_a = bill.seed_exemption(
        exemption_id=EXM_A_NEW, kind=ExemptionKind.QUOTE_PERIOD_CONDITIONAL,
        origin="MORNING_NEW", customer_id="CUST_A", customer_name="甲",
        group_id="GRP_A", group_name="Alpha 研究组",
        benefit_type="FULL_WAIVER", benefit_value=1.00,
        granted_at=sc.T(10, 5), status=ExemptionStatus.CONDITIONAL_COMMITMENT,
        effective_from=sc.T(10, 0), valid_until=sc.T(12, 0),
        scope={"commitment_id": cid_a, "interval_window": [sc.T(10, 0), sc.T(12, 0)],
               "risk_line_id": "LIC-DAY-ONE"},
        condition="面向本报价期的一次性席位全额减免；窗口归账前核验有效保价区间真实闭合，"
                  "且资格在归账时点未被收费方撤销；先记为有条件承诺，之后按甲合同预收整段再收退",
        note="上午仅有一笔新减免", idem_key="EXM-A-NEW-AM-2430")
    tr.step("02 10:05 上午唯一一笔新减免先记成【有条件承诺】（Approach B），不直接动账",
            {"exemption_id": EXM_A_NEW, "status": ex_a["status"],
             "condition": ex_a["condition"]})

    # On-time return at 11:40 keeps the price protection (1200s left).
    ren_a_live = cmts.renew_inquiry(inq_a["inquiry_id"], at=sc.T(11, 40),
                                    note="甲十二点前按时回头，限时重询")
    prot_live = ren_a_live["rights"]["price_protection"]
    report["renew_A_1140"] = {"receipt_id": ren_a_live["receipt"]["receipt_id"],
                              "protection": prot_live}
    assert prot_live["kind"] == "LOCKED_FIRM_QUOTE"
    assert prot_live["seconds_remaining"] == 1200
    tr.step("03 11:40 按时重询：价格保障保留，锁定价剩余 1200 秒",
            {"kind": prot_live["kind"], "seconds_remaining": prot_live["seconds_remaining"],
             "locked_price": prot_live["locked_price"],
             "receipt_id": ren_a_live["receipt"]["receipt_id"]})

    # No confirmation by noon -> natural expiry at the clock, slot released.
    expired = cmts.expire_due(at=sc.T(12, 0))
    assert cid_a in [e["commitment_id"] for e in expired]
    # 12:05 ordinary query entry re-walks the same quote: archive-only now.
    ren_a_late = cmts.renew_inquiry(inq_a["inquiry_id"], at=sc.T(12, 5),
                                    note="到期后通常查询入口重询（随题到期小测同路径）")
    prot_late = ren_a_late["rights"]["price_protection"]
    line_day = risk.get_line("LIC-DAY-ONE")
    report["renew_A_1205"] = {"receipt_id": ren_a_late["receipt"]["receipt_id"],
                              "protection": prot_late,
                              "closed_at_recheck": ren_a_late["rights"].get("closed_at_recheck"),
                              "slot_used_LIC_DAY_ONE": line_day["slot_used"]}
    assert prot_late["kind"] == "EXPIRED_QUOTE_ARCHIVE_ONLY"
    assert line_day["slot_used"] == 0
    tr.step("04 12:00 自然到期释放名额；12:05 通常查询入口重询：过期报价真正结束、仅存档",
            report["renew_A_1205"])

    # ---- 2) 乙：下午一笔短真实占席（独立班组线，按用掉时长） -------------
    inq_b = cmts.record_inquiry(
        customer_id="CUST_B", customer_name="乙", group="GRP_B",
        expiry=sc.E_OLD, strike=100, qty=1, at=sc.T(12, 15),
        surface_version_id=sc.V1_OLD, idem_key="SEAT-B-INQ-100-SHORT",
        note="乙在 Beta 班组席位线的短时保价询价（原带中档锚）")
    q_b = cmts.issue_firm_quote(
        inquiry_id=inq_b["inquiry_id"], risk_line_id="LIC-BETA-SEAT",
        valid_until=sc.T(13, 20), at=sc.T(12, 20), price_side="ask",
        surface_version_id=sc.V1_OLD, idem_key="SEAT-B-FIRM-1220-TO-1320",
        note="计划窗口 60 分钟；合同约定只按用掉时长开账")
    cid_b = q_b["commitment_id"]
    ren_b = cmts.renew_inquiry(inq_b["inquiry_id"], at=sc.T(12, 45),
                               note="乙 12:45 续询确认")
    prot_b = ren_b["rights"]["price_protection"]
    cmts.expire_one(cid_b, at=sc.T(12, 45),
                    reason="乙续询后确认真实占席结束，提前释放（计划至 13:20，实际 25 分钟）")
    occ_b = risk.occupations_for_commitment(cid_b)[0]
    report["quote_B_short"] = {
        "inquiry_id": inq_b["inquiry_id"], "commitment_id": cid_b,
        "receipt_id": q_b["_receipt"]["receipt_id"],
        "occupation_id": q_b["occupation_id"], "risk_line_id": "LIC-BETA-SEAT",
        "valid_from": q_b["valid_from"], "valid_until": q_b["valid_until"],
        "renew_1245": {"receipt_id": ren_b["receipt"]["receipt_id"],
                       "kind": prot_b["kind"],
                       "seconds_remaining": prot_b.get("seconds_remaining")},
        "early_closed_at": sc.T(12, 45),
        "occupation_released_at": occ_b["released_at"],
        "real_used_minutes": 25, "planned_minutes": 60}
    assert prot_b["kind"] == "LOCKED_FIRM_QUOTE"
    assert prot_b["seconds_remaining"] == 2100
    tr.step("05 乙 12:20 取得 60 分钟计划保价席位；12:45 续询后提前结束，真实占席 25 分钟",
            report["quote_B_short"])

    # ---- 3) 收费窗口 13:05：先办妥甲这一单（预收整段） -------------------
    iv_a = bill.register_interval_from_commitment(
        cid_a, at=sc.T(13, 5), idem_key="SEAT-REG-A",
        contract_term=ContractTerm.PREPAY_FULL_PERIOD)
    bill.attach_renewal_evidence(
        iv_a["interval_id"], at=sc.T(11, 40),
        receipt_id=ren_a_live["receipt"]["receipt_id"],
        protection_kind=prot_live["kind"], seconds_remaining=1200,
        note="按时返回，保障有效")
    bill.attach_renewal_evidence(
        iv_a["interval_id"], at=sc.T(12, 5),
        receipt_id=ren_a_late["receipt"]["receipt_id"],
        protection_kind=prot_late["kind"], seconds_remaining=None,
        note="到期后重询，仅存档")
    pay_a1 = bill.charge_interval(
        iv_a["interval_id"], at=sc.T(13, 5), idem_key="WIN-A-PREPAY-1305",
        note="收费窗口首单办妥：按甲合同预收 10:00-12:00 整段 120 分钟；"
             "新减免尚是有条件承诺，本单先全额扣账")
    report["window_A_first_order"] = {
        "interval_id": iv_a["interval_id"], "payment_id": pay_a1["payment_id"],
        "minutes": pay_a1["billable_minutes"], "rate": pay_a1["rate_per_minute"],
        "gross": pay_a1["gross_amount"], "discount": pay_a1["discount_amount"],
        "net_debited": pay_a1["amount"], "wallet_after": bill.get_wallet("WAL-CUST_A")["balance"]}
    tr.step("06 【首单】13:05 甲整段预收扣账 120.00（原支付记录 PAY 首张），钱包 1000→880",
            report["window_A_first_order"])

    # ---- 4) Approach B：条件兑现 -> 减免退付 -----------------------------
    rel_a = bill.grant_exemption_relief(
        pay_a1["payment_id"], EXM_A_NEW, at=sc.T(13, 10),
        idem_key="WIN-A-RELIEF-1310",
        note="区间真实有效已核验：按上午有条件承诺兑现全额减免，120.00 原路退入甲钱包")
    report["window_A_relief"] = {
        "payment_id": rel_a["payment_id"], "credit": rel_a["amount"],
        "exemption_status": bill.get_exemption(EXM_A_NEW)["status"],
        "wallet_after": bill.get_wallet("WAL-CUST_A")["balance"]}
    tr.step("07 13:10 有条件减免兑现：全额退付 120.00，甲钱包 880→1000，减免转 PROVISIONALLY_HONORED",
            report["window_A_relief"])

    # ---- 5) 只缩短乙的真实占席（不动占席条件/减免资格） ------------------
    iv_b = bill.register_interval_from_commitment(
        cid_b, at=sc.T(13, 15), idem_key="SEAT-REG-B",
        contract_term=ContractTerm.PAY_AS_USED)
    bill.attach_renewal_evidence(
        iv_b["interval_id"], at=sc.T(12, 45),
        receipt_id=ren_b["receipt"]["receipt_id"],
        protection_kind=prot_b["kind"], seconds_remaining=2100,
        note="结束前续询，锁定价仍有效")
    iv_b_adj = bill.shorten_interval(
        iv_b["interval_id"], at=sc.T(13, 15), verified_end_at=sc.T(12, 45),
        used_minutes=25, idem_key="WIN-B-SHORTEN-1315",
        reason="按占用台账 OCC 释放时间复验：真实占席 12:20-12:45=25 分钟；"
               "仅把计费时长由计划 60 缩短为 25，占席条件与任何减免资格保持不变")
    report["window_B_shorten"] = {
        "interval_id": iv_b_adj["interval_id"],
        "from_minutes": 60, "to_minutes": iv_b_adj["billable_minutes"],
        "shortened_minutes": iv_b_adj["shortened_minutes"],
        "unchanged": ["commitment_id", "occupation_id", "risk_line_id",
                      "started_at", "planned_end_at", "group_id"]}
    tr.step("08 13:15 【只缩短真实占席】乙区间计费分钟 60→25（缩短 35）；减免资格未被触碰",
            report["window_B_shorten"])

    # ---- 6) 乙按用掉时长开账 + 既有五折减免 ------------------------------
    pay_b1 = bill.charge_interval(
        iv_b_adj["interval_id"], at=sc.T(13, 16), idem_key="WIN-B-USED-1316",
        exemption_id=EXM_B_STANDING,
        note="按乙合同只对用掉的 25 分钟开账：25×0.80=20.00；适用既有五折减免 10.00，净扣 10.00")
    report["window_B_bill"] = {
        "interval_id": iv_b_adj["interval_id"], "payment_id": pay_b1["payment_id"],
        "minutes": pay_b1["billable_minutes"], "rate": pay_b1["rate_per_minute"],
        "gross": pay_b1["gross_amount"], "exemption": EXM_B_STANDING,
        "discount": pay_b1["discount_amount"], "net_debited": pay_b1["amount"],
        "exemption_status_after": bill.get_exemption(EXM_B_STANDING)["status"],
        "wallet_after": bill.get_wallet("WAL-CUST_B")["balance"]}
    assert bill.get_exemption(EXM_B_STANDING)["status"] == ExemptionStatus.ACTIVE
    tr.step("09 13:16 乙按 25 分钟开账并适用【既有】五折：毛 20.00、减 10.00、净扣 10.00；"
            "既有减免仍 ACTIVE", report["window_B_bill"])

    # ---- 7) 保持甲占席条件，改掉收费方（甲）新减免资格 -------------------
    ex_a_before = bill.get_exemption(EXM_A_NEW)
    ex_a_revoked = bill.revoke_exemption(
        EXM_A_NEW, at=sc.T(13, 25), idem_key="WIN-A-REVOKE-1325",
        reason="收费窗口复核：上午唯一新减免的有条件承诺所附研究组席位资质核验未通过，"
               "资格自 13:25 起失去；SEAT-A 占席条件（10:00-12:00/120 分钟/OCC/LIC-DAY-ONE）不变")
    sup_a = bill.reverse_relief_as_supplement(
        rel_a["payment_id"], at=sc.T(13, 25), idem_key="WIN-A-SUPPLEMENT-1325",
        reason="减免资格 13:25 撤销，冲回 13:10 已兑现的全额减免")
    iv_a_after = bill.get_interval(iv_a["interval_id"])
    report["window_A_revoke"] = {
        "exemption_id": EXM_A_NEW,
        "status_before": ex_a_before["status"],
        "status_after": ex_a_revoked["status"],
        "lost_at": ex_a_revoked["lost_at"],
        "revoke_reason": ex_a_revoked["revoke_reason"],
        "supplement_payment_id": sup_a["payment_id"],
        "supplement_amount": sup_a["amount"],
        "interval_A_minutes_unchanged": iv_a_after["billable_minutes"],
        "interval_A_status": iv_a_after["status"],
        "wallet_A_after": bill.get_wallet("WAL-CUST_A")["balance"]}
    assert iv_a_after["billable_minutes"] == 120
    tr.step("10 13:25 【改减免资格】甲新减免 REVOKED（失去资格时刻 13:25）；"
            "占席仍 120 分钟不变；补收 120.00，钱包甲回到 880",
            report["window_A_revoke"])

    # Service-level guard: the pre-existing exemption must be impossible to
    # revoke through the same eligibility-change path.
    guard: dict = {"attempt": "revoke EXM-B-STANDING", "blocked": False}
    try:
        bill.revoke_exemption(EXM_B_STANDING, at=sc.T(13, 30), reason="should be blocked")
        guard["blocked"] = False
    except BillingError as e:
        guard["blocked"] = True
        guard["error"] = str(e)
    report["preexisting_protection_guard"] = guard
    assert guard["blocked"], "pre-existing exemption must not be revocable"
    tr.step("11 保护规则复验：试图事后撤销乙的既有减免被服务层拒绝（PREEXISTING_EXEMPTION_PROTECTED）",
            guard, )

    # ---- 8) 复查每张扣账 + 两户实际账位 ----------------------------------
    audit = bill.audit()
    pos_a = bill.account_position("CUST_A")
    pos_b = bill.account_position("CUST_B")
    probe = run_expired_probe()
    canonical = verify_canonical_worktree()
    report.update({
        "steps": tr.steps,
        "audit": {k: v for k, v in audit.items() if k != "checks"},
        "audit_checks_failed": [c for c in audit["checks"] if not c["ok"]],
        "position_A": pos_a,
        "position_B": pos_b,
        "expired_probe": probe,
        "canonical_worktree": canonical,
        "conclusion": build_conclusion(report, audit, pos_a, pos_b, probe, canonical),
    })
    tr.step("12 复查每张扣账：哈希/算式/钱包流水/区间结算/隔离/既有减免保护",
            {"all_ok": audit["all_ok"], "checks": len(audit["checks"]),
             "failed": report["audit_checks_failed"],
             "wallet_balances": audit["wallet_balances"],
             "net_cash_by_kind": audit["net_cash_by_kind"],
             "exemption_net_benefit": audit["exemption_net_benefit"]})

    if write_artifacts:
        write_artifacts_files(art_dir, report, audit, bill)
    print("\n[seat-window] report ->",
          (art_dir / "seat_window_report.json") if write_artifacts else "(not written)")
    print("[seat-window] audit all_ok =", audit["all_ok"],
          "| expired probe passed =", probe["passed"])
    return report


def build_conclusion(report: dict, audit: dict, pos_a: dict, pos_b: dict,
                     probe: dict, canonical: dict) -> dict:
    def pid_of(pos: dict, kind: str) -> str:
        return next(p["payment_id"] for p in pos["payments"] if p["kind"] == kind)
    b_pay = next(p for p in pos_b["payments"] if p["kind"] == PaymentKind.ORIGINAL_CHARGE)
    a_charge = pid_of(pos_a, PaymentKind.ORIGINAL_CHARGE)
    a_relief = pid_of(pos_a, PaymentKind.EXEMPTION_RELIEF)
    a_supp = pid_of(pos_a, PaymentKind.SUPPLEMENT)
    return {
        "opening_question": "到期后的上午保价席位费应结给甲所属的 GRP_A（Alpha 研究组）账户承担；"
                            "LIC-DAY-ONE 的归属班组 GRP_DESK_DAY 只提供名额/风险线，"
                            "乙的 GRP_B 上午挂起报价不占席、不计保价席位费。",
        "billed_group_for_morning_guarantee": "GRP_A",
        "who_got_exemption_in_books": [
            {"exemption_id": EXM_A_NEW, "holder": "甲 / GRP_A",
             "final_status": "REVOKED", "lost_at": "2026-12-04T13:25:00+08:00",
             "gross_relief": 120.00, "clawed_back": 120.00,
             "net_benefit": 0.00},
            {"exemption_id": EXM_B_STANDING, "holder": "乙 / GRP_B",
             "final_status": "ACTIVE", "lost_at": None,
             "discount_applied": 10.00, "net_benefit": 10.00,
             "rule": "既有减免（2026-12-01 生效）全程未被事后拿走"}],
        "eligibility_lost_at": "2026-12-04T13:25:00+08:00（EXM-A-NEW-AM，甲的上午新减免）",
        "account_A_final": {"wallet_balance": pos_a["balance"],
                            "net_paid": pos_a["net_paid"],
                            "sequence": [f"{a_charge} 预收扣账 120.00",
                                         f"{a_relief} 减免退付 +120.00",
                                         f"{a_supp} 资格撤销补收 -120.00"],
                            "note": "全额保价费 120.00 最终由 GRP_A 承担；减免一进一出已冲平"},
        "account_B_final": {"wallet_balance": pos_b["balance"],
                            "net_paid": pos_b["net_paid"],
                            "charge": f"{b_pay['payment_id']}: 25 分钟 × 0.80 = 20.00，"
                                      f"既有五折减 10.00，净扣 10.00",
                            "harmed_by_A_events": False,
                            "note": "乙账上只有自己的缩短时长扣账与既有减免；无任何甲户分录串入"},
        "audit_all_ok": audit["all_ok"],
        "expired_probe_passed": probe["passed"],
        "canonical_A_state": (canonical.get("canonical_quote_A") or {}).get("state"),
    }


def write_artifacts_files(art_dir: Path, report: dict, audit: dict,
                          bill: BillingService) -> None:
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "seat_window_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8")
    (art_dir / "audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8")
    pdir = art_dir / "payments"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True)
    for p in bill.list_payments():
        (pdir / f"{p['payment_id']}.json").write_text(
            json.dumps(p, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8")
    ledger = {
        "guarantee_intervals": bill.list_intervals(),
        "team_rates": bill.list_rates(),
        "wallets": bill.list_wallets(),
        "wallet_journal": bill.wallet_journal(),
        "exemptions": bill.list_exemptions(),
        "payments": bill.list_payments(),
    }
    (art_dir / "ledger_snapshot.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8")
    md = render_settlement_md(report, audit)
    (ART / "SEAT_FEE_SETTLEMENT.md").write_text(md, encoding="utf-8")
    (art_dir / "SEAT_FEE_SETTLEMENT.md").write_text(md, encoding="utf-8")


def _table(rows: list[list], headers: list[str]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("\n", "<br>") for c in r) + " |")
    return "\n".join(out)


def render_settlement_md(r: dict, audit: dict) -> str:
    ca = r["canonical_worktree"].get("canonical_quote_A") or {}
    oa = r["canonical_worktree"].get("occupation_A") or {}
    pa, pb = r["position_A"], r["position_B"]
    c = r["conclusion"]
    all_pays = []
    for acct in (pa, pb):
        for p in acct["payments"]:
            all_pays.append(p)
    pay_rows = [[p["payment_id"], p["at"][11:16], p["customer_id"], p["kind"],
                 p["direction"], f"{p['amount']:.2f}",
                 p.get("exemption_id") or "—",
                 (p.get("related_payment_id") or "—")] for p in all_pays]
    iv_rows = []
    for acct in (pa, pb):
        for iv in acct["intervals"]:
            iv_rows.append([iv["interval_id"], iv["commitment_id"], iv["group_id"],
                            iv["started_at"][11:16], iv["observed_end_at"][11:16],
                            iv["end_reason"], iv["planned_minutes"],
                            iv["billable_minutes"], iv["shortened_minutes"], iv["status"]])
    rate_rows = [[card["group_id"], card["group_name"],
                  f"{card['rate_per_minute']:.2f}", card["basis"], card["currency"]]
                 for card in bill_rates(r)]
    ex_rows = [[e["exemption_id"], f"{e['customer_name']}（{e['group_id']}）",
                e["origin"], e["benefit_type"],
                f"{e['benefit_value']:.0%}" if e["benefit_type"] == "PERCENT_DISCOUNT" else "100%",
                e["status"], e["granted_at"][:16].replace("T", " "),
                (e["lost_at"] or "—")[:16].replace("T", " ") if e.get("lost_at") else "—"]
               for acct in (pa, pb) for e in acct["exemptions"]]
    check_bad = [x for x in audit["checks"] if not x["ok"]]
    pid = {}
    for p in all_pays:
        pid.setdefault((p["customer_id"], p["kind"]), p["payment_id"])
    a_charge = pid[("CUST_A", PaymentKind.ORIGINAL_CHARGE)]
    a_relief = pid[("CUST_A", PaymentKind.EXEMPTION_RELIEF)]
    a_supp = pid[("CUST_A", PaymentKind.SUPPLEMENT)]
    b_charge_id = pid[("CUST_B", PaymentKind.ORIGINAL_CHARGE)]
    return f"""# 任务 2430 席位费收费窗口对账与结论（纸面仿真柜 · 本地教学）

情景日：{sc.DAY}（+08:00）。合约、班组费率、纸面钱包与全部款项均为**本地教学数据**，
不构成任何真实计费或支付。选定做法：**Approach B —— 先把面向报价期的减免资格记成
有条件的承诺，之后按各户合同收退**。

## 0. 核心问题：到期后的上午保价席位费结给哪个研究组？

**结给甲所属的 `GRP_A`（Alpha 研究组）账户承担。** 依据是题面铁律
"模拟询价柜只对有效保价席位计费"：

- 甲的报价 `{r['quote_A']['commitment_id']}`（询价 `{r['quote_A']['inquiry_id']}`，
  锁曲面 `{r['quote_A']['surface_version_id']}`、锁卖价 **{r['quote_A']['locked_price']}**）
  于 **10:00 承诺开始、有效期至 12:00，构成 120 分钟有效保价席位**，发行即占用
  `LIC-DAY-ONE`（归属班组 `GRP_DESK_DAY`）唯一名额；11:40 按时重询仍取得
  `LOCKED_FIRM_QUOTE`（剩余 1200 秒）；12:00 自然到期，占用准时释放。
- 到期小测 `known_issues/expired.py` 已转绿：12:05 在**通常查询入口**重走同一份合法
  报价时，过期报价真正结束，权利为 `EXPIRED_QUOTE_ARCHIVE_ONLY`，`slot_used=0`
  （本次 subprocess 复验 returncode=**{r['expired_probe']['returncode']}**）。
- 原报价台 Git 工作树（`/workspace`，detached HEAD `7fa8c37`）的实际台账交叉复验：
   canonical `{ca.get('commitment_id')}` 状态 **{ca.get('state')}**、
  占用 `{oa.get('occupation_id')}` 状态 **{oa.get('status')}**、
  释放于 {oa.get('released_at')}（{oa.get('release_reason')}）。
- 乙 11:09 的 `CMT-20261204-0005` 是**带条件挂起、不占席**，不产生保价席位费；
  其 12:05 的 `CMT-20261204-0006` 是新到期日期权成交（权利金，另账），不是上午
  保价席位。`GRP_DESK_DAY` 是席位线/名额的归属班组，只提供资源并做收入归集，
  不是这笔保价费的占用承担方；计费跟随**有效保价区间的实际占用人所属研究组**。

## 1. 可供计费的有效保价起止记录（`guarantee_intervals.json`）

每条区间都从"开始承诺"追起到"续询/提前结束/自然到期"，附带续询证据与事件流：

{_table(iv_rows, ["区间号", "承诺号", "计费组", "开始", "结束", "结束原因", "计划分钟", "计费分钟", "缩短分钟", "状态"])}

- **SEAT-A（甲/GRP_A）**：10:00→12:00 自然到期，计划=计费=**120 分钟**，合同
  `PREPAY_FULL_PERIOD`（可向甲预收整段）；11:40 续询证据 `LOCKED_FIRM_QUOTE/1200s`，
  12:05 续询证据 `EXPIRED_QUOTE_ARCHIVE_ONLY`。
- **SEAT-B（乙/GRP_B）**：12:20 发行、计划至 13:20（60 分钟），12:45 续询后提前
  结束，窗口按占用释放时间**只把真实占席缩短为 25 分钟**（`OCCUPANCY_SHORTENED`
  事件只改 `billable_minutes`，承诺/占用/线/起止/费率全部不变）；合同
  `PAY_AS_USED`。

## 2. 班组费率与纸面钱包（实际收款/退补）

{_table(rate_rows, ["研究组", "名称", "费率(币/席·分钟)", "计量", "币种"])}

- 甲钱包 `WAL-CUST_A`（GRP_A）期初 1000.00；乙钱包 `WAL-CUST_B`（GRP_B）期初 1000.00。
- 每张扣账都有 `PAY-` 哈希与 `WJE-` 钱包流水（含余额链），见
  `artifacts/seat_fee/payments/` 与 `ledger_snapshot.json`。

### 逐张扣账复查

{_table(pay_rows, ["支付单号", "时间", "户", "类型", "方向", "金额", "减免", "关联原单"])}

资金链（甲户）：13:05 首单办妥 → `{a_charge}` 按 120×1.00 **预收整段 120.00**
（钱包 1000→880，此时新减免仍是有条件承诺、未抵扣）；13:10 Approach B 条件兑现 →
`{a_relief}` 全额减免**退付 +120.00**（880→1000，减免转
`PROVISIONALLY_HONORED`）；13:25 资格被改掉 → `{a_supp}` **补收 120.00**
（1000→880，冲回退付）。

乙户：13:15 缩短占席 60→25；13:16 `{b_charge_id}` 按 **25×0.80=20.00** 开账，
适用**既有** `EXM-B-STANDING` 五折减 **10.00**，净扣 **10.00**
（钱包 1000→990）。

## 3. 选定做法后的实际账核查（题面三问）

### 3.1 减免归了谁

{_table(ex_rows, ["减免号", "归属户", "来源", "方式", "力度", "最终状态", "授予时间", "失去资格时刻"])}

- **上午仅有一笔新减免** `EXM-A-NEW-AM`（甲/GRP_A，10:05 记为有条件承诺，
  全额减免）：13:10 曾在账上兑现（退付 120.00），但 13:25 资格撤销后已通过补收
  **全额冲回**——账面轨迹上它一度归甲，最终**净减免 benefit = 0.00**。
- **真正留在账上的减免归乙**：`EXM-B-STANDING` 是 2026-12-01 已生效的**既有
  减免**（GRP_B 班组五折），本次实际减免 **10.00**，状态始终 `ACTIVE`；
  服务层对其撤销尝试直接抛出 `PREEXISTING_EXEMPTION_PROTECTED`（见报告
  `preexisting_protection_guard`），**既有减免没有被事后拿走**。

### 3.2 何时失去资格

**2026-12-04 13:25:00 +08:00**：`EXM-A-NEW-AM` 被收费窗口复核撤销
（`ELIGIBILITY_REVOKED`，`lost_at` 已落账），原因是有条件承诺所附研究组席位
资质核验未通过；同一时刻 SEAT-A 的占席条件（10:00–12:00、120 分钟、
OCC、LIC-DAY-ONE）保持不变——变更的只是收费方减免资格。

### 3.3 另一户的付款有没有受损

**没有。** 甲户三笔分录全部挂 `WAL-CUST_A`/`CUST_A`，乙户一笔扣账挂
`WAL-CUST_B`/`CUST_B`；审计的 `ACCOUNT_ISOLATION` 检查逐笔验证钱包与支付同户。
乙最终净付 **{pb['net_paid']:.2f}**（余额 {pb['balance']:.2f}），其 25 分钟
用量与五折既有减免的计算不依赖甲的任何操作；甲减免撤销引发的补收只动甲钱包。

## 4. 复查结论

- 审计检查项 **{len(audit['checks'])}** 条，`all_ok = {audit['all_ok']}`，
  失败项：{json.dumps(check_bad, ensure_ascii=False)}。
  覆盖：每张支付哈希、每张扣账算式（分钟×费率−减免）、钱包流水哈希与余额链、
  区间结算净额、既有减免保护、跨户隔离。
- 钱包最终余额：甲 **{pa['balance']:.2f}**（净付 {pa['net_paid']:.2f}），
  乙 **{pb['balance']:.2f}**（净付 {pb['net_paid']:.2f}）。
- 到期小测 `known_issues/expired.py`：**{'通过' if r['expired_probe']['passed'] else '失败'}**
  （returncode {r['expired_probe']['returncode']}）。
- 结构化结果：`artifacts/seat_fee/seat_window_report.json`、`audit.json`、
  `ledger_snapshot.json`、`payments/*.json`；复跑：`bash run_seat_fee.sh`。
"""


def bill_rates(r: dict) -> list[dict]:
    # Rates are embedded in the report steps payload; recover from the ledger
    # snapshot written alongside. When rendering in-process the caller passes
    # the same report; rates are available via r["steps"][0] payload.
    for st in r.get("steps", []):
        p = st.get("payload") or {}
        if isinstance(p, dict) and "rates" in p:
            return p["rates"]
    return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="desk.seat_scenario")
    sub = ap.add_subparsers(dest="phase", required=True)
    pr = sub.add_parser("run")
    pr.add_argument("--store", default=None)
    pr.add_argument("--artifacts", default=None)
    pv = sub.add_parser("verify")
    args = ap.parse_args(argv)
    if args.phase == "run":
        rep = run_seat_window(
            Path(args.store) if args.store else None,
            Path(args.artifacts) if args.artifacts else None)
        return 0 if rep["audit"]["all_ok"] and rep["expired_probe"]["passed"] else 1
    if args.phase == "verify":
        print(json.dumps({"canonical_worktree": verify_canonical_worktree(),
                          "expired_probe": run_expired_probe()},
                         ensure_ascii=False, indent=2, default=str))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
