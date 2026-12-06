"""Shared types, time handling, canonical hashing and a tiny JSON event store."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

CST = dt.timezone(dt.timedelta(hours=8), name="CST")  # scenario market timezone


def parse_ts(value: str | dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        out = value
    else:
        out = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if out.tzinfo is None:
        out = out.replace(tzinfo=CST)
    return out.astimezone(CST)


def iso(ts: dt.datetime) -> str:
    return ts.astimezone(CST).isoformat(timespec="seconds")


def day(date_str: str) -> dt.date:
    return dt.date.fromisoformat(date_str)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=_json_default)


def _json_default(o: Any) -> Any:
    if isinstance(o, (dt.datetime, dt.date)):
        return o.isoformat()
    if hasattr(o, "as_dict"):
        return o.as_dict()
    raise TypeError(f"not JSON serializable: {type(o)!r}")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def patch_hash(payload: dict) -> str:
    """Stable identity for an immutable surface patch."""
    return "PATCH-" + sha256_text(canonical_json(payload))[:12].upper()


def new_id(prefix: str, seq: int) -> str:
    return f"{prefix}-{seq:04d}"


class JsonStore:
    """Minimal append-friendly JSON document store with a process lock.

    Layout under `root`:
      market_versions.json   -> list[SurfaceVersion dict] (immutable once added)
      inquiries.json         -> list[Inquiry dict]
      commitments.json       -> list[Commitment dict] (current snapshot + events)
      occupations.json       -> list[Occupation dict]
      risk_lines.json        -> list[RiskLine dict]
      receipts.json          -> list[Receipt dict]
      counters.json          -> id sequences

    The seat-fee billing layer (desk.billing) adds its own optional documents
    (guarantee_intervals / team_rates / wallets / wallet_journal /
    exemptions / payments) and creates them lazily via BillingService.
    """

    FILES = ("market_versions", "inquiries", "commitments", "occupations",
             "risk_lines", "receipts")

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        for name in self.FILES:
            p = self.path(name)
            if not p.exists():
                p.write_text("[]\n", encoding="utf-8")
        cp = self.root / "counters.json"
        if not cp.exists():
            cp.write_text(json.dumps({"seq": {}}, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")

    def path(self, name: str) -> Path:
        return self.root / f"{name}.json"

    def load_list(self, name: str) -> list[dict]:
        with self._lock:
            return json.loads(self.path(name).read_text(encoding="utf-8"))

    def save_list(self, name: str, rows: list[dict]) -> None:
        tmp = self.path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=_json_default) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self.path(name))

    def append(self, name: str, row: dict) -> dict:
        rows = self.load_list(name)
        rows.append(row)
        self.save_list(name, rows)
        return row

    def update(self, name: str, key: str, key_value: str, patch: dict) -> dict:
        rows = self.load_list(name)
        for i, row in enumerate(rows):
            if row.get(key) == key_value:
                row.update(patch)
                rows[i] = row
                self.save_list(name, rows)
                return row
        raise KeyError(f"{name}:{key}={key_value} not found")

    def next_seq(self, namespace: str) -> int:
        with self._lock:
            cp = self.root / "counters.json"
            counters = json.loads(cp.read_text(encoding="utf-8"))
            seq = counters.setdefault("seq", {})
            n = int(seq.get(namespace, 0)) + 1
            seq[namespace] = n
            cp.write_text(json.dumps(counters, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
            return n

    def reset(self) -> None:
        for name in self.FILES:
            self.save_list(name, [])
        (self.root / "counters.json").write_text(
            json.dumps({"seq": {}}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---- Domain statuses -------------------------------------------------------

class SurfaceStatus:
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"  # a newer version exists for the same expiry


class InquiryStatus:
    RECORDED = "RECORDED"          # band shown, intent captured
    QUOTED = "QUOTED"              # converted into a conditional/firm quote
    REJECTED = "REJECTED"
    RENEWED = "RENEWED"            # old inquiry re-presented


class CommitmentState:
    FIRM_QUOTED = "FIRM_QUOTED"          # 确定报价已发，正在占用名额/风险
    CONDITIONAL_SUSPENDED = "CONDITIONAL_SUSPENDED"  # 带条件报价，挂起等待额度
    INTENT = "INTENT"                   # 仅收意向（Path 2），不占用
    FILLED = "FILLED"                   # 客户确认 -> 成交
    EXPIRED = "EXPIRED"                 # 报价有效期满 -> 失效
    CANCELLED = "CANCELLED"

    TERMINAL = {FILLED, EXPIRED, CANCELLED}
    LIVE_RESERVING = {FIRM_QUOTED}      # holds a risk occupation + slot


class OccStatus:
    HELD = "HELD"          # reservation active (firm quote) or backing a fill
    RELEASED = "RELEASED"   # quote expired/cancelled -> capacity returned
    CONVERTED = "CONVERTED"  # reservation converted into a booked trade charge


class ReceiptKind:
    FIRM_QUOTE = "FIRM_QUOTE_RECEIPT"
    CONDITIONAL_QUOTE = "CONDITIONAL_QUOTE_RECEIPT"
    INTENT = "INTENT_RECEIPT"
    FILL = "FILL_RECEIPT"
    EXPIRY = "EXPIRY_RECEIPT"
    REINQUIRY = "REINQUIRY_RECEIPT"
    REJECTION = "REJECTION_RECEIPT"
