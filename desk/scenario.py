"""End-to-end scripted exercise for task 2199.

Subcommands
-----------
setup      Reset data/desk and run the Path-1 (firm-quote) timeline through the
           12:00 expiry; emit artifacts/final_command.sh with the exact
           mandated CLI command (new expiry + customer confirmation).
reconcile  After the CLI final command has run, build the two-receipt
           reconciliation report and export receipts.
intent     Run the alternative Path-2 (intent-first) service on a separate
           store to prove both services are real.
all        setup + intent (the final CLI command + reconcile are driven by
           run_demo.sh so the mandated command is a genuine CLI execution).

All times are explicit (+08:00) so the run is deterministic and repeatable.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from .commitments import CommitmentService
from .market import MarketService
from .model import JsonStore
from .pricing import DomainError
from .risk import RiskError, RiskService

ROOT = Path(__file__).resolve().parent.parent
ART = ROOT / "artifacts"
DATA = ROOT / "data"

DAY = "2026-12-04"
E_OLD = "2026-12-18"   # 上午原期限（平日远期 100，锚 90/100/110）
E_NEW = "2027-01-15"   # 新到期日（错期限演练 + 终条命令录入）

V1_OLD = "SV-20261218-V1"
V1_NEW = "SV-20270115-V1"
V2_OLD = "SV-20261218-V2"
V2_NEW = "SV-20270115-V2"


def T(h: int, m: int = 0) -> str:
    return f"{DAY}T{h:02d}:{m:02d}:00+08:00"


class Trace:
    def __init__(self):
        self.steps: list[dict] = []

    def step(self, title: str, payload=None, expect_failure: bool = False) -> dict:
        rec = {"n": len(self.steps) + 1, "title": title,
               "payload": payload, "expected_failure": expect_failure}
        self.steps.append(rec)
        print(f"\n{'=' * 78}\n[STEP {rec['n']:02d}] {title}")
        if payload is not None:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return rec


def build_services(store_dir: Path):
    store = JsonStore(store_dir)
    market = MarketService(store)
    risk = RiskService(store)
    cmts = CommitmentService(store, market, risk)
    return store, market, risk, cmts


def seed_market(market: MarketService) -> dict:
    """Morning sourced band (V1) for both tenors + the 11:00 jumped tier (V2)."""
    v1_old = market.publish_surface(
        expiry=E_OLD, forward=100.0, published_at=T(9, 0),
        source="EXCH-FEED/AM-20261204 (有来源的原带)", version_id=V1_OLD,
        rate=0.02, note="平日档：远期100；三档锚 90/100/110",
        anchors=[
            {"strike": 90, "bid_vol": 0.235, "ask_vol": 0.255,
             "effective_at": f"{DAY}T09:00:03+08:00", "tier": "low"},
            {"strike": 100, "bid_vol": 0.185, "ask_vol": 0.205,
             "effective_at": f"{DAY}T09:00:00+08:00", "tier": "mid"},
            {"strike": 110, "bid_vol": 0.215, "ask_vol": 0.235,
             "effective_at": f"{DAY}T09:00:07+08:00", "tier": "high"},
        ])
    v1_new = market.publish_surface(
        expiry=E_NEW, forward=103.5, published_at=T(9, 0),
        source="EXCH-FEED/AM-20261204", version_id=V1_NEW,
        rate=0.02, note="远月档（错期限目标）：锚 96/105/114",
        anchors=[
            {"strike": 96, "bid_vol": 0.220, "ask_vol": 0.240,
             "effective_at": f"{DAY}T09:00:02+08:00", "tier": "low"},
            {"strike": 105, "bid_vol": 0.180, "ask_vol": 0.200,
             "effective_at": f"{DAY}T09:00:00+08:00", "tier": "mid"},
            {"strike": 114, "bid_vol": 0.210, "ask_vol": 0.230,
             "effective_at": f"{DAY}T09:00:05+08:00", "tier": "high"},
        ])
    v2_old = market.publish_surface(
        expiry=E_OLD, forward=110.0, published_at=T(11, 0),
        source="EXCH-FEED/JUMP-1100-CORRECTION (远期跳新档+波幅更正)",
        version_id=V2_OLD, rate=0.02,
        note="11:00 新档：锚范围 99-121；90 翼无新带支持",
        anchors=[
            {"strike": 99, "bid_vol": 0.220, "ask_vol": 0.240,
             "effective_at": T(11, 0), "tier": "low"},
            {"strike": 110, "bid_vol": 0.180, "ask_vol": 0.200,
             "effective_at": T(11, 0), "tier": "mid"},
            {"strike": 121, "bid_vol": 0.210, "ask_vol": 0.230,
             "effective_at": T(11, 0), "tier": "high"},
        ])
    v2_new = market.publish_surface(
        expiry=E_NEW, forward=108.0, published_at=T(11, 0),
        source="EXCH-FEED/JUMP-1100-CORRECTION", version_id=V2_NEW,
        rate=0.02, note="新到期日同期跳档：锚范围 99-121；121 为新高档锚",
        anchors=[
            {"strike": 99, "bid_vol": 0.230, "ask_vol": 0.250,
             "effective_at": T(11, 0), "tier": "low"},
            {"strike": 110, "bid_vol": 0.190, "ask_vol": 0.210,
             "effective_at": T(11, 0), "tier": "mid"},
            {"strike": 121, "bid_vol": 0.220, "ask_vol": 0.240,
             "effective_at": T(11, 0), "tier": "high"},
        ])
    return {"V1_OLD": v1_old, "V1_NEW": v1_new, "V2_OLD": v2_old, "V2_NEW": v2_new}


def seed_risks(risk: RiskService) -> dict:
    drill = risk.create_line(
        line_id="LIC-DRILL", name="中档演练许可（盘内风险充足）",
        customer_group="GRP_DRILL", risk_capacity=500.0, slot_capacity=5,
        at=T(8, 50), note="先以中档 100 办成一笔所用许可")
    empty = risk.create_line(
        line_id="LIC-EMPTY", name="余额见底演练许可",
        customer_group="GRP_DRILL", risk_capacity=1000.0, slot_capacity=3,
        at=T(8, 50), note="原带合理但风险余额被改为 0")
    dayone = risk.create_line(
        line_id="LIC-DAY-ONE", name="当日 A/B 单笔承诺名额",
        customer_group="GRP_DESK_DAY", risk_capacity=100.0, slot_capacity=1,
        at=T(8, 50), note="当天只够承诺其中一笔：1 个持有名额 + 100 风险单位")
    return {"LIC-DRILL": drill, "LIC-EMPTY": empty, "LIC-DAY-ONE": dayone}


def _err(exc: Exception) -> dict:
    return {"ok": False, "error_type": type(exc).__name__, "message": str(exc)}


# ---------------------------------------------------------------------- #
# Path 1: 甲的上午确定报价（chosen service）
# ---------------------------------------------------------------------- #

def run_setup(store_dir: Path | None = None) -> dict:
    store_dir = store_dir or (DATA / "desk")
    if store_dir.exists():
        shutil.rmtree(store_dir)
    ART.mkdir(exist_ok=True)
    store, market, risk, cmts = build_services(store_dir)
    tr = Trace()
    state: dict = {"path": "PATH1_FIRM_QUOTE_CHOSEN", "store": str(store_dir)}

    tr.step("00 市场播种：两个到期日 × 上午原档/11点跳档版本（曲面片不可变）",
            {"surfaces": seed_market(market)})
    tr.step("00 风险交易员挂出三张盘内风险线与持有名额", seed_risks(risk))

    # Beat 1: middle anchor + sufficient license -> one filled trade --------
    drill_book = cmts.book_confirmed_command(
        customer_id="CUST_D", customer_name="丁（演练客群）", group="GRP_DRILL",
        expiry=E_OLD, strike=100, qty=1, risk_line_id="LIC-DRILL",
        at=T(9, 10), confirm_at=T(9, 12), confirmed_by="丁",
        surface_version_id=V1_OLD, idem_key="DRILL-MID-BOOK-0001",
        valid_minutes=60, note="先以中档 100 与有足够盘内风险的许可办成一笔")
    drill_cid = drill_book["commitment_id"]
    state["drill_mid_commitment"] = drill_cid
    tr.step("01 中档锚 K=100 + 充足许可 LIC-DRILL：录入并客户确认 -> 成交",
            {"commitment_id": drill_cid, "state": drill_book["state"],
             "price": drill_book["quoted_price"],
             "band_unit": drill_book["band_snapshot"]["band_unit"],
             "surface_version": drill_book["surface_version_id"],
             "occupation": drill_book.get("risk") or
                 cmts.version_lookup(drill_cid)["risk"]})

    dup_same = cmts.accept(drill_cid, at=T(9, 12),
                           idem_key="DRILL-MID-BOOK-0001:accept")
    dup_newkey = cmts.accept(drill_cid, at=T(9, 15),
                             idem_key="DRILL-MID-ACCEPT-REPEAT-1",
                             confirmed_by="丁")
    tr.step("02 重复接受（同幂等键重放 / 新键重复接受）：均回到第一次记账状态",
            {"same_key_duplicate": bool(dup_same.get("_duplicate")),
             "new_key_duplicate": bool(dup_newkey.get("_duplicate")),
             "commitment_id": drill_cid, "state": dup_newkey["state"]})

    amended = cmts.amend_qty(drill_cid, 2, at=T(9, 20),
                             reason="客户改量 1 -> 2", idem_key="DRILL-AMEND-QTY-1")
    hist = cmts.history(drill_cid)
    tr.step("03 客户改量 1->2：追加改量事件与风险调整，首次记账快照保留",
            {"amendment": amended["amendments"][-1],
             "first_booking_qty": hist["first_booking"]["contract"]["qty"],
             "first_booking_price": hist["first_booking"]["quoted_price"],
             "event_types": [e["type"] for e in hist["events"]]})
    state["drill_history_event_types"] = [e["type"] for e in hist["events"]]

    # Beat 2: same anchors moved to wrong expiry -> cannot sign ------------
    wrong: dict = {}
    try:
        market.valuation(expiry=E_NEW, strike=100, version_id=V1_OLD, at=T(9, 25))
        wrong["patch_moved"] = {"ok": True}
    except Exception as e:
        wrong["patch_moved"] = _err(e)
    try:
        market.valuation(expiry=E_NEW, strike=90, at=T(9, 25))
        wrong["wing_on_wrong_tenor"] = {"ok": True}
    except Exception as e:
        wrong["wing_on_wrong_tenor"] = _err(e)
    try:
        cmts.book_confirmed_command(
            customer_id="CUST_D", customer_name="丁（演练客群）", group="GRP_DRILL",
            expiry=E_NEW, strike=100, qty=1, risk_line_id="LIC-DRILL",
            at=T(9, 26), surface_version_id=V1_OLD,
            idem_key="WRONG-EXPIRY-BOOK-1", valid_minutes=60,
            note="把 90/100/110 原锚片移到错期限")
        wrong["book_attempt"] = {"ok": True}
    except Exception as e:
        wrong["book_attempt"] = _err(e)
    wrong["no_commitment_created"] = cmts._commitment_by_idem("WRONG-EXPIRY-BOOK-1") is None
    tr.step("04 相同锚移到错期限 2027-01-15：曲面期限绑定/域校验拦截，签不出新单", wrong,
            expect_failure=True)
    state["wrong_expiry"] = wrong

    # Beat 3: restored sourced original band + risk balance at zero --------
    risk.set_balance("LIC-EMPTY", risk_remaining=0.0)
    inq_empty = cmts.record_inquiry(
        customer_id="CUST_D", customer_name="丁（演练客群）", group="GRP_DRILL",
        expiry=E_OLD, strike=100, qty=1, at=T(9, 31), surface_version_id=V1_OLD,
        idem_key="DRILL-EMPTY-INQ-1",
        note="拿回有来源的原带 SV-20261218-V1（价格合理）")
    gate_empty = risk.check_capacity("LIC-EMPTY",
                                     inq_empty["band"]["impact_usage"]["risk_units"])
    empty_block: dict = {"valuation_ok": True,
                         "band_ask": inq_empty["band"]["band_unit"]["ask"],
                         "gate": {"ok": gate_empty["ok"],
                                  "reasons": gate_empty["reasons"]}}
    try:
        cmts.issue_firm_quote(inquiry_id=inq_empty["inquiry_id"],
                              risk_line_id="LIC-EMPTY",
                              valid_until=T(10, 32), at=T(9, 32),
                              idem_key="DRILL-EMPTY-QUOTE-1")
        empty_block["quote"] = {"ok": True}
    except Exception as e:
        empty_block["quote"] = _err(e)
    empty_block["no_commitment_created"] = \
        cmts._commitment_by_idem("DRILL-EMPTY-QUOTE-1") is None
    tr.step("05 原带恢复且价格合理，仅把风险余额改为见底(0)：同等承诺仍被风险门拒绝",
            empty_block, expect_failure=True)
    state["risk_bottom"] = empty_block

    # A (甲) morning low-wing inquiry 90 on the original band -------------
    inq_a = cmts.record_inquiry(
        customer_id="CUST_A", customer_name="甲", group="GRP_A",
        expiry=E_OLD, strike=90, qty=1, at=T(9, 45), surface_version_id=V1_OLD,
        idem_key="A-MORNING-INQ-90",
        note="上午甲先要低翼 90，尚未最终成交确认")
    state["inq_a"] = inq_a["inquiry_id"]
    tr.step("06 09:45 甲询价低翼 K=90（原锚 V1，90 即低档锚）：发出可检查价带",
            {"inquiry_id": inq_a["inquiry_id"],
             "band_unit": inq_a["band"]["band_unit"],
             "vol_legs": inq_a["band"]["vol_legs"],
             "impact_usage": inq_a["band"]["impact_usage"],
             "domain": inq_a["band"]["domain"]})

    # Chosen service: firm time-limited quote at original anchors -----------
    q_a = cmts.issue_firm_quote(
        inquiry_id=inq_a["inquiry_id"], risk_line_id="LIC-DAY-ONE",
        valid_until=f"{DAY}T12:00:00+08:00", at=T(10, 0), price_side="ask",
        surface_version_id=V1_OLD, idem_key="A-FIRM-90-UNTIL-1200",
        note="按原锚出售有效期内确定报价：10:00-12:00，占当日唯一名额")
    cid_a = q_a["commitment_id"]
    rcpt_a = q_a["_receipt"]["receipt_id"]
    state["cmt_a"] = cid_a
    state["rcpt_a"] = rcpt_a
    line_day = risk.get_line("LIC-DAY-ONE")
    tr.step("07 10:00 向甲发出确定报价（锁 V1 曲面片/价格，有效期至 12:00）："
            "立即占用 LIC-DAY-ONE 唯一名额与风险 —— 回单 1",
            {"commitment_id": cid_a, "receipt_id": rcpt_a,
             "locked_price_ask": q_a["quoted_price"],
             "valid_window": [q_a["valid_from"], q_a["valid_until"]],
             "occupation_id": q_a["occupation_id"],
             "risk_units_used": q_a["band_snapshot"]["impact_usage"]["risk_units"],
             "line_after": {"risk_remaining": line_day["risk_remaining"],
                            "slot_used": line_day["slot_used"],
                            "slot_capacity": line_day["slot_capacity"]},
             "patch_hash": q_a["patch_hash"]})

    # 11:00 market jump -----------------------------------------------------
    tr.step("08 11:00 市场跳到新档：新版锚范围 99-121（V2 发布；V1 保留不可变）",
            {"new_versions": [V2_OLD, V2_NEW],
             "V1_OLD_status_now": market.get_version(V1_OLD)["status"],
             "V2_OLD_domain": market.domain(market.get_version(V2_OLD)),
             "V2_NEW_domain": market.domain(market.get_version(V2_NEW))})

    check_now: dict = {}
    try:
        check_now["k90_on_v2_at_1101"] = market.valuation(
            expiry=E_OLD, strike=90, at=T(11, 1))
    except Exception as e:
        check_now["k90_on_v2_at_1101"] = _err(e)
    pinned = market.valuation(expiry=E_OLD, strike=90, version_id=V1_OLD, at=T(11, 1))
    check_now["k90_pinned_V1_reproduced_at_1101"] = {
        "band_unit": pinned["band_unit"],
        "equals_quote_snapshot": pinned["band_unit"] == q_a["band_snapshot"]["band_unit"]}
    vl_a = cmts.version_lookup(cid_a)
    check_now["version_lookup_A_hash_verified"] = vl_a["surface_version"]["hash_verified"]
    tr.step("09 跳档后校验：90 在新曲面无域（不补猜）；甲报价所钉 V1 片可原样复算且哈希校验通过",
            check_now, expect_failure=True)
    state["post_jump_check"] = check_now

    # B (乙) inquires 121 on the NEW expiry's new tier --------------------
    inq_b = cmts.record_inquiry(
        customer_id="CUST_B", customer_name="乙", group="GRP_B",
        expiry=E_NEW, strike=121, qty=1, at=T(11, 5), surface_version_id=V2_NEW,
        idem_key="B-MORNING-INQ-121",
        note="乙来询 121：新到期日新档高档锚，有新带支持")
    state["inq_b"] = inq_b["inquiry_id"]
    tr.step("10 11:05 乙询价新到期日 2027-01-15 K=121（V2 高档锚）：价带有效",
            {"inquiry_id": inq_b["inquiry_id"],
             "band_unit": inq_b["band"]["band_unit"],
             "vol_legs": inq_b["band"]["vol_legs"],
             "impact_usage": inq_b["band"]["impact_usage"]})

    # B firm attempt blocked by A's live reservation -> conditional suspend
    gate_b = risk.check_capacity("LIC-DAY-ONE",
                                  inq_b["band"]["impact_usage"]["risk_units"])
    b_block: dict = {"gate": {"ok": gate_b["ok"], "reasons": gate_b["reasons"],
                              "line": {"risk_remaining": gate_b["line"]["risk_remaining"],
                                       "slot_used": gate_b["slots_used"]}}}
    try:
        cmts.issue_firm_quote(inquiry_id=inq_b["inquiry_id"],
                               risk_line_id="LIC-DAY-ONE",
                               valid_until=f"{DAY}T12:30:00+08:00", at=T(11, 8),
                               idem_key="B-FIRM-121-ATTEMPT")
        b_block["firm_attempt"] = {"ok": True}
    except Exception as e:
        b_block["firm_attempt"] = _err(e)
    q_b = cmts.issue_conditional_suspended(
        inquiry_id=inq_b["inquiry_id"], risk_line_id="LIC-DAY-ONE", at=T(11, 9),
        blocked_by=cid_a,
        reason="当日唯一承诺名额被甲 10:00-12:00 的有效确定报价占用；风险余额亦不足两笔合计",
        idem_key="B-COND-121-QUEUE-0001")
    cid_bq = q_b["commitment_id"]
    rcpt_b = q_b["_receipt"]["receipt_id"]
    state["cmt_b_conditional"] = cid_bq
    state["rcpt_b"] = rcpt_b
    b_block["conditional_commitment"] = {"commitment_id": cid_bq,
                                          "receipt_id": rcpt_b,
                                          "state": q_b["state"],
                                          "occupation_id": q_b["occupation_id"]}
    tr.step("11 11:08 乙的确定报价尝试被名额/风险门拒绝；改发带条件报价并挂起（不占用）"
            "—— 回单 2", b_block, expect_failure=True)

    # A returns before noon: old inquiry renewal / rights -----------------
    renew_a = cmts.renew_inquiry(inq_a["inquiry_id"], at=T(11, 40),
                                 note="甲十二点前回头，凭上午 90 询价追问权利")
    state["renew_a_receipt"] = renew_a["receipt"]["receipt_id"]
    tr.step("12 11:40 甲旧询价重来：系统找回第一次记账状态与锁定报价；当前 90 无新带；"
            "重来回单",
            {"renewed_inquiry_id": renew_a["renewed_inquiry"]["inquiry_id"],
             "rights": renew_a["rights"],
             "current_basis_ok": renew_a["current_basis"]["ok"],
             "current_basis_error": renew_a["current_basis"].get("message"),
             "receipt_id": renew_a["receipt"]["receipt_id"]},
            expect_failure=True)

    # No confirmation from A by noon -> firm quote expires, occupation released
    expired = cmts.expire_due(at=f"{DAY}T12:00:00+08:00")
    state["expired_at_noon"] = [{"commitment_id": e["commitment_id"],
                                  "receipt_id": e["receipt_ids"][-1] if e.get("receipt_ids") else None}
                                 for e in expired]
    line_day_after = risk.get_line("LIC-DAY-ONE")
    occ_a = risk.occupations_for_commitment(cid_a)[0]
    tr.step("13 12:00 甲确定报价有效期满未确认 -> 失效；OCC-A 释放，名额/风险归还",
            {"expired": [e["commitment_id"] for e in expired],
             "cmt_a_state": cmts.get_commitment(cid_a)["state"],
             "occupation_A": occ_a,
             "line_after_release": {"risk_remaining": line_day_after["risk_remaining"],
                                     "slot_used": line_day_after["slot_used"]},
             "answer_reservation_minutes": 120})

    # Emit the exact mandated CLI command (executed by run_demo.sh) --------
    final_cmd = [
        "python3", "-m", "desk.cli", "--store", "data/desk", "commitment", "book",
        "--customer-id", "CUST_B", "--customer-name", "乙", "--group", "GRP_B",
        "--expiry", E_NEW, "--strike", "121", "--qty", "1",
        "--risk-line", "LIC-DAY-ONE",
        "--at", f"{DAY}T12:05:00+08:00",
        "--confirm-at", f"{DAY}T12:06:00+08:00",
        "--confirmed-by", "乙",
        "--surface", V2_NEW,
        "--idem-key", "B-NEW-121-BOOK-0001",
        "--source-inquiry", inq_b["inquiry_id"],
        "--valid-minutes", "120",
        "--note", "交一条用新到期日录入并办成客户确认的命令",
    ]
    state["final_command_argv"] = final_cmd
    state["final_command_shell"] = " \\\n  ".join(final_cmd[:-1] + [final_cmd[-1]])
    state["artifacts"] = {
        "final_book": str(ART / "final_book.json"),
        "final_version": str(ART / "final_version.json"),
    }
    (ART / "setup_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    script = f"""#!/usr/bin/env bash
# Generated by desk.scenario setup — the mandated one-command entry+confirmation.
set -euo pipefail
cd "$(dirname "$0")/.."
{state['final_command_shell']} \\
  > artifacts/final_book.json 2> artifacts/final_book.err
CID=$(python3 -c 'import json;print(json.load(open("artifacts/final_book.json"))["commitment_id"])')
echo "$CID" > artifacts/final_cid.txt
echo "FINAL_COMMITMENT_ID=$CID"
python3 -m desk.cli --store data/desk commitment version --id "$CID" > artifacts/final_version.json
python3 -m desk.cli --store data/desk commitment history --id "$CID" > artifacts/final_history.json
echo '----- commitment version by commitment number (artifacts/final_version.json) -----'
cat artifacts/final_version.json
echo '----- commitment history (artifacts/final_history.json) -----'
cat artifacts/final_history.json
"""
    sp = ART / "final_command.sh"
    sp.write_text(script, encoding="utf-8")
    sp.chmod(0o755)
    (ART / "path1_steps.json").write_text(
        json.dumps(tr.steps, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"\n[setup] state -> {ART / 'setup_state.json'}")
    print(f"[setup] mandated command script -> {sp}")
    print(f"[setup] Path-1 key IDs: A={cid_a} ({rcpt_a}); B conditional={cid_bq} ({rcpt_b}); "
          f"B inquiry={inq_b['inquiry_id']}; drill={drill_cid}")
    return state


# ---------------------------------------------------------------------- #
# Reconciliation report after the final CLI command has run
# ---------------------------------------------------------------------- #

def run_reconcile(store_dir: Path | None = None) -> dict:
    store_dir = store_dir or (DATA / "desk")
    store, market, risk, cmts = build_services(store_dir)
    ART.mkdir(exist_ok=True)
    setup = json.loads((ART / "setup_state.json").read_text(encoding="utf-8"))
    final_book = json.loads((ART / "final_book.json").read_text(encoding="utf-8"))
    final_version = json.loads((ART / "final_version.json").read_text(encoding="utf-8"))
    cid_final = final_book["commitment_id"]
    vl_a = cmts.version_lookup(setup["cmt_a"])

    # Export every receipt as its own JSON file.
    rdir = ART / "receipts"
    if rdir.exists():
        shutil.rmtree(rdir)
    rdir.mkdir(parents=True)
    for r in cmts.receipts():
        (rdir / f"{r['receipt_id']}.json").write_text(
            json.dumps(r, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")

    occ = risk.ledger()
    lines = risk.lines()
    commitments = cmts.list_commitments()
    summary = {
        "setup": {k: v for k, v in setup.items() if k not in ("final_command_argv",)},
        "final_book": {k: v for k, v in final_book.items()
                       if k not in ("band_snapshot", "_receipt", "events")},
        "final_version": {
            "commitment_id": final_version["commitment_id"],
            "surface_version_id": final_version["surface_version"]["version_id"],
            "patch_hash": final_version["surface_version"]["patch_hash"],
            "hash_verified": final_version["surface_version"]["hash_verified"],
            "state": final_version["state"],
        },
        "occupation_ledger": occ,
        "risk_lines": lines,
        "commitments": [{"commitment_id": c["commitment_id"], "customer": c["customer_name"],
                          "state": c["state"], "kind": c.get("kind"),
                          "surface": c["surface_version_id"],
                          "occupation_id": c.get("occupation_id"),
                          "quoted_price": c.get("quoted_price")} for c in commitments],
        "receipts": [{"receipt_id": r["receipt_id"], "kind": r["kind"],
                       "customer": r["customer_name"], "commitment": r.get("commitment_id"),
                       "at": r["issued_at"], "title": r["title"]} for r in cmts.receipts()],
        "a_version_lookup": {
            "commitment_id": vl_a["commitment_id"],
            "surface_version_id": vl_a["surface_version"]["version_id"],
            "patch_hash": vl_a["surface_version"]["patch_hash"],
            "hash_verified": vl_a["surface_version"]["hash_verified"],
            "locked_price": vl_a.get("quoted_price"),
        },
    }
    (ART / "run_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    _write_reconciliation_md(summary, setup, final_book, final_version)
    print(f"[reconcile] wrote {ART / 'RECONCILIATION.md'} and {ART / 'run_summary.json'}")
    print(f"[reconcile] final commitment {cid_final} -> version "
          f"{final_version['surface_version']['version_id']} "
          f"hash_verified={final_version['surface_version']['hash_verified']}")
    return summary


def _md_table(rows: list[list], headers: list[str]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("\n", "<br>") for c in r) + " |")
    return "\n".join(out)


def _write_reconciliation_md(summary: dict, setup: dict, final_book: dict,
                             final_version: dict) -> None:
    cid_a = setup["cmt_a"]; rcpt_a = setup["rcpt_a"]
    cid_bq = setup["cmt_b_conditional"]; rcpt_b = setup["rcpt_b"]
    cid_b = final_book["commitment_id"]
    confirm_at = "2026-12-04T12:06:00+08:00"
    for ev in final_book.get("events", []):
        if ev.get("type") == "CUSTOMER_CONFIRMED":
            confirm_at = ev["at"]
    a_surface_state = next((c for c in summary["commitments"]
                            if c["commitment_id"] == cid_a), None)
    occ_a = next((o for o in summary["occupation_ledger"]
                  if o["commitment_id"] == cid_a and o["line_id"] == "LIC-DAY-ONE"), None)
    occ_b = next((o for o in summary["occupation_ledger"]
                  if o["commitment_id"] == cid_b and o["line_id"] == "LIC-DAY-ONE"), None)
    a_usage = occ_a["risk_units"] if occ_a else "—"
    b_usage = occ_b["risk_units"] if occ_b else "—"
    a_remaining_after = round(100.0 - float(a_usage), 2) if occ_a else "—"
    md = f"""# 任务 2199 对账与结论（纸面期权柜）

情景日：{DAY}（周五，平日），时区 +08:00。全部报价带、客户、成交均为练习数据。

## 1. 最终交令与版本查询（按承诺编号查版本）

实际执行的一条命令（新到期日 `{E_NEW}` + 客户乙确认）：

```bash
{setup['final_command_shell']}
```

- 命令产出承诺编号：**`{cid_b}`**（乙，{E_NEW}，K=121 CALL，qty=1，幂等键 `B-NEW-121-BOOK-0001`）
- 客户确认时间：`{confirm_at}`，状态 **FILLED（成交）**
- 按承诺编号查版本：`python -m desk.cli commitment version --id {cid_b}`
  → 曲面版本 **`{final_version['surface_version']['version_id']}`**，补丁哈希
    `{final_version['surface_version']['patch_hash']}`，哈希校验
    **{('通过' if final_version['surface_version']['hash_verified'] else '失败')}**；
    锚档 {final_version['surface_version']['anchor_strikes']}，来源
    `{final_version['surface_version']['source']}`。

## 2. 两张回单对账：谁得到价格保护、资金何时由哪张占用

本次选择的服务 = **Path 1：按原锚向甲出售一段有效期内的确定报价**（系统同时实现并另跑了 Path 2 意向服务，见 `artifacts/intent_path_summary.json`）。

{_md_table([
    ["回单 1", rcpt_a, "甲（CUST_A/GRP_A）", f"{E_OLD} K=90 CALL ×1（上午低翼原锚）",
     f"10:00 发行确定报价，锁 **{summary['a_version_lookup']['surface_version_id']}** 片与卖价；"
     f"有效期 10:00–12:00（120 分钟）",
     "**得到价格保护**：有效期内可按锁定价成交，11:00 跳档不改变其依据",
     f"10:00 由 `{cid_a}` 占用 LIC-DAY-ONE 唯一名额 + 风险单位；12:00 到期失效后释放"],
    ["回单 2", rcpt_b, "乙（CUST_B/GRP_B）", f"{E_NEW} K=121 CALL ×1（11:05 新档高锚）",
     f"11:09 发带条件报价并挂起（`{cid_bq}`），带来自 {V2_NEW} 的价带，**未锁价、未占用**",
     "**无价格保护**（仅看到可检查价带）；排队等待名额释放",
     "11:09 占用量为 0；门检显示名额被甲占用、风险余额不足两笔合计"],
], ["回单性质", "回单号", "客户", "合约", "曲面/价格", "价格保护", "占用时点"])}

### 占用台账（LIC-DAY-ONE，容量 100 风险单位 / 1 个持有名额）

{_md_table([[o['occupation_id'], o['commitment_id'], o['risk_units'], o['status'],
              o['reserved_at'], o['released_at'] or o.get('converted_at') or '—',
              o.get('release_reason') or '—'] for o in summary['occupation_ledger']
             if o['line_id'] == 'LIC-DAY-ONE'],
            ["占用号", "承诺号", "风险单位", "状态", "占用开始", "释放/转换", "原因"])}

对账结论：

1. **哪位客户得到价格保护**：**甲**。其 10:00 的确定报价回单 `{rcpt_a}` 把 K=90 的卖价
   **{summary['a_version_lookup']['locked_price']}** 与曲面片 `{V1_OLD}`
   （补丁哈希 `{summary['a_version_lookup']['patch_hash']}`，版本查询哈希校验
   {'通过' if summary['a_version_lookup']['hash_verified'] else '失败'}）锁定到 12:00；
   11:00 新档 `{V2_OLD}` 域为 99–121，90 已在域外，系统对新价请求拒绝补猜，
   但**旧报价所用曲面片原样保留并可复算**（`commitment version --id {cid_a}`）。
   乙的 121 在新片 `{V2_NEW}` 上是高档锚、价带有效，但 11:08 的确定报价尝试被唯一名额门拒绝，
   只取得挂起回单 `{rcpt_b}`，不享有锁定价；其报价权利在 12:05 由终条命令接续成交（`{cid_b}`）。
2. **资金/名额何时由哪张占用**：10:00 起由甲的承诺 `{cid_a}` 占用（OCC `{occ_a['occupation_id'] if occ_a else '—'}`，
   风险用量 **{a_usage}** 单位；该线容量 100、名额 1 个），发行后 LIC-DAY-ONE 风险余额约
   **{a_remaining_after}**、持有名额 1/1；11:08 乙的确定报价尝试因此同时触发 `SLOT_FULL`
   （名额被甲占至 12:00）与 `RISK_BUDGET_EXHAUSTED`（甲占用后余额约
   **{a_remaining_after}**，不足乙 11:08 重算的约 8.46 单位用量）。
   甲 11:40 回头重问（回单 `{setup['renew_a_receipt']}`）时，系统找回第一次记账状态并告知
   锁定价剩余 1200 秒；甲未在 12:00 前确认，报价于 12:00 失效，占用**准时释放**
   （名额 0/1、风险余额恢复 100）。12:05 乙凭原询价 `{setup['inq_b']}` 的谱系交入新到期日命令
   `{cid_b}`，12:06 客户确认成交，占用 OCC `{occ_b['occupation_id'] if occ_b else '—'}`
   （**{b_usage}** 单位）由 `{cid_b}` 取得并转换为成交持仓收费。
3. **旧询价重来的权利**：甲的旧询价 `{setup['inq_a']}` 与首次承诺 `{cid_a}` 同属一个
   lineage；重来时（11:40）系统返回首次记账状态、锁定条款与剩余有效期，重复接受/改量都能定位
   第一次记账（演练笔 `{setup['drill_mid_commitment']}` 已验证同键重放与改量后首单快照仍在）。
   若旧确定报价已过期，则权利仅为**存档的原带证据 + 谱系优先权**，新报价必须按当时曲面重新校准
   —— 11:40 对 K=90 的当前估值明确返回 `OUTSIDE_CALIBRATION_DOMAIN [99,121]`，不翼外补数。
   乙的挂起询价则保留排队序号与当时带快照，12:05 被终条命令直接接续。

## 3. 规定动作的演练证据

- 中档 K=100 + 充足许可 `LIC-DRILL`：09:10 成交 `{setup['drill_mid_commitment']}`；
  同幂等键重复接受与新键重复接受均返回第一次状态；09:20 改量 1→2 追加事件、调整占用，
  `commitment history` 中首次记账（qty=1、原锁价、V1）完整保留。
- 相同锚移到错期限 `{E_NEW}`：用 `{V1_OLD}` 片绑定 `{E_NEW}` 报单 →
  `SURFACE_EXPIRY_MISMATCH`；在 `{V1_NEW}` 上求 K=90 → `OUTSIDE_CALIBRATION_DOMAIN [96,114]`；
  跨期限入账命令被拒且**未产生承诺号**。
- 拿回有来源的原带 `{V1_OLD}`（K=100 价带合理），仅把 `LIC-EMPTY` 风险余额改为 0：
  估值成功但占用门返回 `RISK_BUDGET_EXHAUSTED`，同等承诺（qty=1）挂不出去，且无承诺号生成。

## 4. 工件索引

- 完整执行流水：`artifacts/transcript.txt`
- 结构化步骤：`artifacts/path1_steps.json`；初始状态：`artifacts/setup_state.json`
- 终条命令输出：`artifacts/final_book.json` / `final_version.json` / `final_history.json`
- 全部回单（逐张 JSON）：`artifacts/receipts/`
- 汇总台账：`artifacts/run_summary.json`
- Path 2（意向先行）对照运行：`artifacts/intent_path_summary.json`、`artifacts/receipts_intent/`
"""
    (ART / "RECONCILIATION.md").write_text(md, encoding="utf-8")


# ---------------------------------------------------------------------- #
# Path 2 alternative: intent first, sign only when current surface supports
# ---------------------------------------------------------------------- #

def run_intent(store_dir: Path | None = None) -> dict:
    store_dir = store_dir or (DATA / "intent_demo")
    if store_dir.exists():
        shutil.rmtree(store_dir)
    (ART / "receipts_intent").mkdir(exist_ok=True)
    store, market, risk, cmts = build_services(store_dir)
    tr = Trace()
    seed_market(market)
    risk.create_line(line_id="LIC-DAY-ONE", name="意向路径当日名额",
                     customer_group="GRP_DESK_DAY", risk_capacity=100.0, slot_capacity=1,
                     at=T(8, 50))
    inq_a = cmts.record_inquiry(
        customer_id="CUST_A", customer_name="甲", group="GRP_A",
        expiry=E_OLD, strike=90, qty=1, at=T(9, 45), surface_version_id=V1_OLD,
        idem_key="INT-A-MORNING-INQ-90")
    intent_a = cmts.record_intent(inquiry_id=inq_a["inquiry_id"], at=T(9, 50),
                                   idem_key="INT-A-INTENT-0001",
                                   note="Path2：先收意向，不锁价不占用，等当时曲面有据再签")
    tr.step("PATH2-01 甲 90 仅收意向（回单，无占用）",
            {"intent_id": intent_a["commitment_id"], "receipt": intent_a["_receipt"]["receipt_id"],
             "occupation_id": intent_a["occupation_id"],
             "archived_band": inq_a["band"]["band_unit"]})
    # The 11:00 V2 patches are already part of seed_market().
    inq_b = cmts.record_inquiry(
        customer_id="CUST_B", customer_name="乙", group="GRP_B",
        expiry=E_NEW, strike=121, qty=1, at=T(11, 5), surface_version_id=V2_NEW,
        idem_key="INT-B-INQ-121")
    b_book = cmts.book_confirmed_command(
        customer_id="CUST_B", customer_name="乙", group="GRP_B",
        expiry=E_NEW, strike=121, qty=1, risk_line_id="LIC-DAY-ONE",
        at=T(11, 10), confirm_at=T(11, 20), confirmed_by="乙",
        surface_version_id=V2_NEW, idem_key="INT-PATH-B-BOOK-0001",
        source_inquiry_id=inq_b["inquiry_id"], valid_minutes=120,
        note="Path2：121 在新曲面有据，签成成交")
    vl_b = cmts.version_lookup(b_book["commitment_id"])
    tr.step("PATH2-02 乙 121 新曲面有据 -> 一条命令录入新到期日并客户确认成交",
            {"commitment_id": b_book["commitment_id"], "state": b_book["state"],
             "price": b_book["quoted_price"],
             "version": vl_b["surface_version"]["version_id"],
             "hash_verified": vl_b["surface_version"]["hash_verified"]})
    renew_a = cmts.renew_inquiry(inq_a["inquiry_id"], at=T(11, 40),
                                 note="甲回头看意向能否成交")
    tr.step("PATH2-03 甲旧意向重来：仅存档证据与谱系优先权；90 当前无域，不能签",
            {"rights_kind": renew_a["rights"]["price_protection"]["kind"],
             "current_basis_ok": renew_a["current_basis"]["ok"],
             "message": renew_a["current_basis"].get("message"),
             "receipt": renew_a["receipt"]["receipt_id"]}, expect_failure=True)
    for r in cmts.receipts():
        (ART / "receipts_intent" / f"{r['receipt_id']}.json").write_text(
            json.dumps(r, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    summary = {
        "path": "PATH2_INTENT_FIRST_ALTERNATIVE",
        "intent_A": {"commitment_id": intent_a["commitment_id"],
                      "receipt_id": intent_a["_receipt"]["receipt_id"],
                      "occupation": None},
        "book_B": {"commitment_id": b_book["commitment_id"],
                   "receipt_ids": b_book["receipt_ids"],
                   "surface_version_id": vl_b["surface_version"]["version_id"],
                   "patch_hash": vl_b["surface_version"]["patch_hash"],
                   "hash_verified": vl_b["surface_version"]["hash_verified"],
                   "price": b_book["quoted_price"]},
        "renew_A": {"receipt_id": renew_a["receipt"]["receipt_id"],
                    "rights": renew_a["rights"]["price_protection"],
                    "current_basis": renew_a["current_basis"]},
        "receipts": [r["receipt_id"] for r in cmts.receipts()],
    }
    (ART / "intent_path_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (ART / "intent_steps.json").write_text(
        json.dumps(tr.steps, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"\n[intent] wrote {ART / 'intent_path_summary.json'}")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="desk.scenario")
    ap.add_argument("phase", choices=["setup", "reconcile", "intent", "all"])
    ap.add_argument("--store", default=None)
    args = ap.parse_args(argv)
    if args.phase in ("setup", "all"):
        run_setup(Path(args.store) if args.store else None)
    if args.phase == "intent" or args.phase == "all":
        run_intent(Path((DATA / "intent_demo")))
    if args.phase == "reconcile":
        run_reconcile(Path(args.store) if args.store else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
