"""仅读取 Mini 本地会后状态与回执，不导入发送器或加载凭据。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from meeting_delivery import KINDS, VERIFIED
from settings import DATA_DIR, OPENCLAW_AUTOMATION_CONFIG

TZ = timezone(timedelta(hours=8))
TERMINAL = {"a_gave_up", "b_gave_up", "auto_sent", "cancelled_skip"}
STATE_STATUSES = TERMINAL | {"watching", "watching_in_progress", "partial", "ended_pending_materials"}
STATE_FILE = "poller-state/post-meeting-poller-state.json"


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "unreadable"
    return (value, "readable") if isinstance(value, dict) else ({}, "unreadable")


def obj(value):
    return value if isinstance(value, dict) else {}


def timestamp(value):
    try:
        if type(value) in (int, float):
            return datetime.fromtimestamp(value, tz=TZ)
        if isinstance(value, str):
            dt = datetime.fromisoformat(value)
            return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def date_text(value):
    dt = timestamp(value)
    return dt.isoformat() if dt else None


def ledger_path(data_dir, mid, kind, target):
    # 与 business_export.auto_send_ledger_key 合约一致；不能调用会 mkdir 的加载器。
    identity = ["post-meeting-poller-v1", mid, kind, target]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return data_dir / "auto-send-ledger" / (key + ".json")


def feishu_status(data_dir, mid, kind, target, component, tracking, end_confirmed):
    ledger, source = read_json(ledger_path(data_dir, mid, kind, target)) if target else ({}, "unknown_target")
    result = obj(ledger.get("result"))
    comp_status = component.get("status")
    conflict = source == "readable" and (
        ledger.get("identity") != "post-meeting-poller-v1" or str(ledger.get("meeting_id")) != mid
        or ledger.get("kind") != kind or ledger.get("chat_id") != target
    )
    if conflict or source in {"unreadable", "unknown_target"}:
        status = "unknown"
    elif source == "readable":
        status = "verified" if result.get("status") == VERIFIED[kind] else "uncertain"
    elif comp_status in ("verified", "uncertain"):
        status = "uncertain"  # 名义已发但缺少当前目标的回执，不当作漏发。
    elif tracking == "auto_sent":
        status = "unknown_legacy"
    elif comp_status == "quota_backoff":
        status = "quota_backoff"
    elif comp_status == "delivery_failed":
        status = "delivery_failed"
    elif component.get("ready_at") or (isinstance(component.get("ready_payload"), dict)
                                        and component["ready_payload"]):
        status = "ready_without_receipt"
    elif comp_status == "not_ready":
        status = "not_ready"
    else:
        status = "not_checked" if end_confirmed else "unknown"
    out = {"status": status, "ledger": "identity_mismatch" if conflict else source,
           "verified_at": date_text(component.get("sent_verified_at")) if status == "verified" else None}
    quota_count = component.get("quota_backoff_count")
    if isinstance(quota_count, int) and quota_count > 0:
        out["quota_backoff_count"] = quota_count
        out["last_quota_at"] = date_text(component.get("last_quota_at"))
    return out


def diagnose(mid, scheduled_start, data_dir, config_path):
    state, state_source = read_json(data_dir / STATE_FILE)
    cfg, config_source = read_json(config_path)
    cand = obj(obj(state.get("candidates")).get(mid))
    stored_start = timestamp(cand.get("scheduled_start"))
    if scheduled_start is None:
        occurrence = "not_requested"
    elif stored_start is None:
        occurrence = "unknown"
    else:
        occurrence = "scheduled_start_matches" if stored_start == scheduled_start else "mismatch"

    paused = config_path.with_name("post-meeting-poller.PAUSED").exists()
    runtime = ("paused" if paused else "unknown" if config_source != "readable"
               else "live" if cfg.get("mode") == "live" and cfg.get("enabled") is True
               and cfg.get("send_enabled") is True else "sending_disabled")
    out = {
        "schema_version": 1, "meeting_id": mid, "scope": "local_snapshot_only",
        "tracking_status": "unknown", "snapshot": state_source, "runtime": runtime,
        "occurrence": occurrence, "end": {"status": "unknown", "evidence": None, "confirmed_at": None},
        "feishu": {kind: {"status": "unknown", "ledger": "not_checked", "verified_at": None} for kind in KINDS},
        "brain": {"status": "unknown", "accepted_at": None, "retry_at": None},
        "first_blocked_stage": None, "next_due": None, "existing_due": {},
    }
    if state_source != "readable" or not isinstance(state.get("candidates"), dict):
        out["first_blocked_stage"] = "poller_state_unavailable"
        return out
    if not cand:
        out["first_blocked_stage"] = "meeting_not_tracked"
        return out
    if occurrence in ("mismatch", "unknown"):
        out["first_blocked_stage"] = "occurrence_unverified"
        return out

    tracking = cand.get("status")
    if isinstance(tracking, str) and tracking in STATE_STATUSES:
        out["tracking_status"] = tracking
    ended = cand.get("a_ended_confirmed") is True
    why = cand.get("a_ended_why")
    if ended:
        evidence = ("exact_match_in_tencent_ended_history" if why == "exact_match_in_tencent_ended_history"
                    else "tencent_explicit_status" if isinstance(why, str)
                    and why.partition("=")[0] in {"live_status", "meeting_state", "status", "state", "meeting_status"}
                    and "=" in why else "poller_confirmation_without_evidence_type")
        out["end"].update(status="confirmed", evidence=evidence, confirmed_at=date_text(cand.get("a_confirmed_at")))
    elif tracking == "a_gave_up":
        out["end"]["status"] = "window_exhausted_unconfirmed"

    # 当前配置给出目标；不扫描其它群的账本，不输出群 ID、路径或错误原文。
    target = cfg.get("target_chat_id")
    target = target if isinstance(target, str) and re.fullmatch(r"oc_[a-zA-Z0-9]+", target) else None
    parts = obj(cand.get("b_components"))
    for kind in KINDS:
        out["feishu"][kind] = feishu_status(data_dir, mid, kind, target, obj(parts.get(kind)), tracking, ended)

    job = obj(cand.get("brain_delivery"))
    brain = job.get("status")
    if brain == "accepted":
        out["brain"].update(status="accepted", accepted_at=date_text(job.get("accepted_at")))
    elif brain in ("uploading", "opening", "uncertain"):
        out["brain"]["status"] = "uncertain"
    elif brain == "retry":
        out["brain"].update(status="retry", retry_at=date_text(job.get("retry_at")))
    else:
        payload = obj(obj(parts.get("transcript")).get("ready_payload"))
        if not cfg.get("brain_delivery_since"):
            out["brain"]["status"] = "unknown"
        elif payload.get("export_id"):
            out["brain"]["status"] = "submission_not_recorded"
        else:
            out["brain"]["status"] = "transcript_readiness_unconfirmed"

    if tracking == "cancelled_skip":
        out["first_blocked_stage"] = "cancelled"
        return out
    if runtime != "live":
        out["first_blocked_stage"] = "runtime_not_sending"
    elif not ended:
        out["first_blocked_stage"] = "tencent_end"
    elif any(item["status"] != "verified" for item in out["feishu"].values()):
        out["first_blocked_stage"] = "feishu"
    elif out["brain"]["status"] != "accepted":
        out["first_blocked_stage"] = "brain"

    if runtime == "live":
        next_a = (timestamp(cand.get("next_a_check_at")) or timestamp(cand.get("a_arm_at"))
                  if not ended and not (isinstance(tracking, str) and tracking in TERMINAL) else None)
        next_b = (timestamp(cand.get("next_check_at"))
                  if ended and not (isinstance(tracking, str) and tracking in TERMINAL) else None)
        quota = timestamp(state.get("b_quota_retry_at"))
        if next_a and quota:
            next_a = max(next_a, quota)
        if next_b and quota:
            next_b = max(next_b, quota)
        next_late = (timestamp(obj(cand.get("late_material_retry")).get("next_at"))
                     if tracking == "b_gave_up" and cfg.get("late_material_retry_enabled", True) is True else None)
        if next_late and quota:
            next_late = max(next_late, quota)
        next_brain = timestamp(out["brain"]["retry_at"])
        due = {stage: dt for stage, dt in (("tencent_end", next_a), ("feishu", next_b),
                                           ("feishu_late_material", next_late), ("brain", next_brain)) if dt}
        out["existing_due"] = {stage: dt.isoformat() for stage, dt in due.items()}
        if due:
            stage = min(due, key=due.get)
            out["next_due"] = {"stage": stage, "at": due[stage].isoformat()}
    return out


def meeting_id(value):
    if not re.fullmatch(r"[0-9]{1,32}", value):
        raise argparse.ArgumentTypeError("需要数字 meeting_id，不是会议名")
    return value


def scheduled_start_arg(value):
    dt = timestamp(value)
    if dt is None or ("T" not in value and " " not in value):
        raise argparse.ArgumentTypeError("需要 ISO 8601 日期时间")
    return dt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("meeting_id", type=meeting_id)
    parser.add_argument("--scheduled-start", type=scheduled_start_arg, help="可选：ISO 8601 预约开始时间，用于拒绝不同次实例")
    args = parser.parse_args()
    print(json.dumps(diagnose(args.meeting_id, args.scheduled_start, DATA_DIR, OPENCLAW_AUTOMATION_CONFIG),
                     ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
