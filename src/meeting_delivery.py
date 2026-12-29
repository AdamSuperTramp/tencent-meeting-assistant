"""会后资料进度和按项补查，复用既有发送账本。"""
import datetime
import fcntl
import json

KINDS = ("transcript", "recording_link")
VERIFIED = {
    "transcript": "file-message-readback-verified",
    "recording_link": "text-message-readback-verified",
}
LABELS = {
    "verified": "已送达",
    "not_ready": "资料尚未就绪",
    "ready": "资料已就绪，等待发送",
    "uncertain": "发送结果待核对",
    "delivery_failed": "发送失败，可补查",
    "quota_backoff": "接口限流，等待重试",
    "pending": "尚未检查",
}


TRANSCRIPT_LABELS = {
    "ValueError:transcript_generating": "腾讯会议正在生成逐字稿",
    "ValueError:transcript_api_error": "腾讯逐字稿接口返回错误",
    "ValueError:transcript_invalid_response": "腾讯逐字稿响应格式异常",
}


def delivery_error(ex):
    """仅保存固定诊断信息，避免记录接口原文。"""
    detail = str(ex).lower()
    reason = next((label for needle, label in (
        ("tencent transcript generating", "transcript_generating"),
        ("tencent transcript api error", "transcript_api_error"),
        ("unexpected transcript response", "transcript_invalid_response"),
        ("no complete readable", "transcript_not_generated"),
        ("metadata incomplete", "source_metadata_incomplete"),
        ("incomplete transcript", "transcript_incomplete"),
        ("readback", "delivery_readback_unverified"),
        ("blind resend", "delivery_outcome_uncertain"),
        ("timed out", "delivery_timeout"),
        ("hash mismatch", "prepared_source_changed"),
        ("filename", "native_filename_unavailable"),
    ) if needle in detail), "operation_failed")
    return type(ex).__name__ + ":" + reason


def authorize(service, args):
    if not set(args).issubset({"meeting_id", "kind", "target_chat_id"}):
        raise ValueError("参数不支持")
    mid = str(args.get("meeting_id", ""))
    dest = service.resolve_delivery_target(args.get("target_chat_id"))
    service.permitted(mid)
    target = service.AI_GROUP_CHAT_ID
    if dest["kind"] == "group" and dest["chat_id"] != target:
        raise PermissionError("请在会后自动投递目标群或本人私聊查询")
    return mid, target


def read_status(service, mid, target, state):
    cand = state.get("candidates", {}).get(mid, {})
    components = {}
    for kind in KINDS:
        comp = cand.get("b_components", {}).get(kind, {})
        ledger, _, _ = service.load_auto_send_ledger(mid, kind, target)
        result = (ledger or {}).get("result", {})
        status = comp.get("status", "pending")
        if result.get("status") == VERIFIED[kind]:
            status = "verified"
        elif ledger:
            status = "uncertain"
        if status == "pending" and cand.get("status") in ("auto_sent", "b_gave_up"):
            status = "unknown_legacy"
        label = LABELS.get(status, "历史记录不完整，需补查核对")
        if kind == "transcript" and status == "not_ready":
            label = TRANSCRIPT_LABELS.get(comp.get("last_error"), label)
        components[kind] = {
            "status": status,
            "label": label,
            "verified_at": comp.get("sent_verified_at"),
        }
    brain = cand.get("brain_delivery")
    if brain:
        phase = brain.get("status")
        label = {
            "accepted": "逐字稿已交给大脑",
            "retry": "等待自动重试",
            "uploading": "上传回执待核对",
            "opening": "新会话回执待核对",
            "uncertain": "提交结果待核对",
        }.get(phase, "等待提交")
        components["brain_transcript"] = {"status": phase, "label": label}
    return {
        "meeting_id": mid,
        "tracking_status": cand.get("status", "not_tracked"),
        "components": components,
        "reply_instruction": "分别说明逐字稿、录播和已有的大脑投递状态。历史记录不完整时说明需核对。",
    }


def status(service, args):
    mid, target = authorize(service, args)
    path = service.BASE / "poller-state/post-meeting-poller-state.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    return read_status(service, mid, target, state)


def retry(service, args):
    from post_meeting_poller import (
        ended_history_match, explicit_meeting_ended,
        eligible_for_auto_send, local_start_time, now_sh,
    )
    from tencent_client import PollerQuotaError
    mid, target = authorize(service, args)
    kind = args.get("kind")
    if kind not in (*KINDS, "missing"):
        raise ValueError("请选择 transcript、recording_link 或 missing")
    cfg = json.loads(service.OPENCLAW_AUTOMATION_CONFIG.read_text())
    paused = service.OPENCLAW_AUTOMATION_CONFIG.with_name("post-meeting-poller.PAUSED")
    if paused.exists() or not cfg.get("enabled") or not cfg.get("send_enabled") or cfg.get("mode") != "live":
        raise PermissionError("会后投递当前已暂停或关闭")
    folder = service.BASE / "poller-state"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "poller.run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("正在检查会后资料，请稍后补查") from None
        path = folder / "post-meeting-poller-state.json"
        state = json.loads(path.read_text()) if path.exists() else {"version": 1, "candidates": {}}
        provenance = service.load_feishu_created_provenance().get("meetings", {}).get(mid, {})
        if not eligible_for_auto_send(mid, provenance, cfg)[0] or cfg.get("target_chat_id") != target:
            raise PermissionError("该会议未授权向自动投递目标群发送")
        cand = state.setdefault("candidates", {}).setdefault(mid, {})
        if not cand.get("a_ended_confirmed"):
            info = service.mcp_call("get_meeting", {"meeting_id": mid, "is_compact": True})
            rows = (info or {}).get("meeting_info_list") or []
            meta = next((row for row in rows if isinstance(row, dict) and str(row.get("meeting_id") or "") == mid), None)
            ended_ok, why = explicit_meeting_ended(meta)
            if not ended_ok and why == "no_explicit_ended_status" and meta is not None:
                start = local_start_time(mid, provenance, {}, cand)
                history = ended_history_match(mid, meta, start, now_sh(), lambda n, a: service.mcp_call(n, a))
                if history is not None:
                    ended_ok, why = True, "exact_match_in_tencent_ended_history"
            if not ended_ok:
                raise RuntimeError("尚未确认会议已结束")
            confirmed = now_sh().isoformat()
            cand["a_ended_confirmed"] = True
            cand["a_ended_why"] = why
            cand["a_confirmed_at"] = cand.get("a_confirmed_at") or confirmed
        selected = KINDS if kind == "missing" else (kind,)
        for item in selected:
            comp = cand.setdefault("b_components", {}).setdefault(item, {})
            if comp.get("status") == "verified":
                continue
            def checkpoint():
                service._atomic_json_write(path, state)
            try:
                service.poller_deliver_component(mid, item, target, comp, checkpoint=checkpoint)
            except PollerQuotaError:
                state["b_quota_retry_at"] = (now_sh() + datetime.timedelta(seconds=300)).isoformat()
                if not (comp.get("status") == "not_ready" and comp.get("last_error")):
                    comp.update(status="quota_backoff", last_error="quota500246")
            except Exception as ex:
                ledger, _, _ = service.load_auto_send_ledger(mid, item, target)
                comp["last_error"] = delivery_error(ex)
                comp["status"] = "uncertain" if ledger else "delivery_failed" if comp.get("ready_at") else "not_ready"
            checkpoint()
        if all(cand.get("b_components", {}).get(item, {}).get("status") == "verified" for item in KINDS):
            cand["status"] = "auto_sent"
            cand["next_check_at"] = None
            cand.pop("late_material_retry", None)
            cand.pop("b_incomplete", None)
        state["updated_at"] = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat()
        service._atomic_json_write(path, state)
        return read_status(service, mid, target, state)
