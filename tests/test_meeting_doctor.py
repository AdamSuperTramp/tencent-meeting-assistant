"""只读 doctor 的接口、脱敏、回执与同次会议校验。"""
import json
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

from meeting_doctor import ledger_path
import business_export

MID = "991888"
TARGET = "oc_fixture"
START = "2026-12-18T21:00:00+08:00"
ROOT = Path(__file__).resolve().parents[1]


class DoctorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.cfg = self.base / "post-meeting-export.json"
        self.write(self.cfg, {"enabled": True, "send_enabled": True, "mode": "live",
                              "target_chat_id": TARGET, "brain_delivery_since": START})
        self.state = self.base / "poller-state/post-meeting-poller-state.json"

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def doctor(self, *args):
        before = {str(p): p.read_bytes() if p.is_file() else None for p in self.base.rglob("*")}
        proc = subprocess.run(
            [str(ROOT / "scripts/doctor.sh"), MID, *args], check=True, capture_output=True, text=True,
            env={**os.environ, "TMA_DATA_DIR": str(self.base),
                 "TMA_OPENCLAW_AUTOMATION_CONFIG": str(self.cfg), "TMA_OPENCLAW_CLI": "/usr/bin/false"},
        )
        after = {str(p): p.read_bytes() if p.is_file() else None for p in self.base.rglob("*")}
        self.assertEqual(before, after)
        for hidden in ("oc_fixture", "SECRET_PAYLOAD", "om_fixture", "cnv_fixture", str(self.base)):
            self.assertNotIn(hidden, proc.stdout)
        return json.loads(proc.stdout)

    def test_completed_with_actual_ledger_vocabulary(self):
        self.write(self.state, {"candidates": {MID: {
            "status": "auto_sent", "scheduled_start": START, "a_ended_confirmed": True,
            "a_ended_why": "exact_match_in_tencent_ended_history",
            "a_confirmed_at": "2026-12-18T22:16:07+08:00", "subject": "SECRET_PAYLOAD",
            "brain_delivery": {"status": "accepted", "conversation_id": "cnv_fixture", "accepted_at": 1797595000},
        }}})
        for kind, status in (("transcript", "file-message-readback-verified"),
                             ("recording_link", "text-message-readback-verified")):
            path = ledger_path(self.base, MID, kind, TARGET)
            self.assertEqual(path.stem, business_export.auto_send_ledger_key(MID, kind, TARGET))
            self.write(path, {"identity": "post-meeting-poller-v1", "meeting_id": MID, "kind": kind,
                              "chat_id": TARGET, "result": {"status": status, "message_id": "om_fixture",
                                                           "text_preview": "SECRET_PAYLOAD"}})
        answer = self.doctor("--scheduled-start", START)
        self.assertEqual(answer["occurrence"], "scheduled_start_matches")
        self.assertEqual(answer["end"]["evidence"], "exact_match_in_tencent_ended_history")
        self.assertEqual({part["status"] for part in answer["feishu"].values()}, {"verified"})
        self.assertEqual(answer["brain"]["status"], "accepted")
        self.assertIsNone(answer["first_blocked_stage"])
        self.assertIsNone(answer["next_due"])

    def test_waiting_and_uncertain_do_not_become_failure_or_verified(self):
        self.write(self.state, {"b_quota_retry_at": "2026-12-18T22:22:00+08:00", "candidates": {MID: {
            "status": "partial", "a_ended_confirmed": True, "next_check_at": "2026-12-18T22:21:00+08:00",
            "b_components": {"transcript": {"status": "verified"}, "recording_link": {"status": "not_ready"}},
            "brain_delivery": {"status": "opening", "reason": "SECRET_PAYLOAD"},
        }}})
        result = self.doctor()
        self.assertEqual(result["feishu"]["transcript"]["status"], "uncertain")
        self.assertEqual(result["feishu"]["recording_link"]["status"], "not_ready")
        self.assertEqual(result["brain"]["status"], "uncertain")
        self.assertEqual(result["first_blocked_stage"], "feishu")
        self.assertEqual(result["next_due"], {"stage": "feishu", "at": "2026-12-18T22:22:00+08:00"})

    def test_quota_backoff_metadata_surfaces_without_changing_status(self):
        self.write(self.state, {"candidates": {MID: {
            "status": "b_gave_up", "a_ended_confirmed": True,
            "b_components": {"transcript": {
                "status": "not_ready",
                "last_error": "SECRET_PAYLOAD",
                "quota_backoff_count": 3,
                "last_quota_at": "2026-12-26T18:27:42+08:00",
            }},
        }}})
        result = self.doctor()
        transcript = result["feishu"]["transcript"]
        self.assertEqual(transcript["status"], "not_ready")
        self.assertEqual(transcript["quota_backoff_count"], 3)
        self.assertEqual(transcript["last_quota_at"], "2026-12-26T18:27:42+08:00")

    def test_missing_corrupt_and_mismatched_occurrences_do_not_guess(self):
        self.assertEqual(self.doctor()["first_blocked_stage"], "poller_state_unavailable")
        self.state.parent.mkdir()
        self.state.write_text("SECRET_PAYLOAD")
        self.assertEqual(self.doctor()["snapshot"], "unreadable")
        self.write(self.state, {"candidates": {MID: {"scheduled_start": START, "a_ended_confirmed": True}}})
        answer = self.doctor("--scheduled-start", "2026-12-25T21:00:00+08:00")
        self.assertEqual(answer["first_blocked_stage"], "occurrence_unverified")
        self.assertEqual(answer["end"]["status"], "unknown")

    def test_paused_no_due_and_case_not_tracked(self):
        self.write(self.state, {"candidates": {}})
        self.assertEqual(self.doctor()["first_blocked_stage"], "meeting_not_tracked")
        self.write(self.state, {"candidates": {MID: {
            "status": "watching", "next_a_check_at": "2026-12-18T21:30:00+08:00",
        }}})
        self.assertEqual(self.doctor()["next_due"]["stage"], "tencent_end")
        self.cfg.with_name("post-meeting-poller.PAUSED").touch()
        answer = self.doctor()
        self.assertEqual(answer["runtime"], "paused")
        self.assertIsNone(answer["next_due"])
