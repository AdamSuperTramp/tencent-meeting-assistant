"""合成会后材料迟到用例，不接触发送端或本机生产状态。"""
import bootstrap
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import post_meeting_poller as poller
import business_export as service

MID = "991890"
CHAT = "oc_fixture"
START = datetime(2026, 12, 19, 21, 0, tzinfo=poller.TZ)
ANCHOR = START + timedelta(hours=1)
ERRORS = {"transcript": "ValueError:transcript_not_generated", "recording_link": "records_not_ready"}


class LateMaterialTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cfg = {"enabled": True, "send_enabled": True, "mode": "live", "target_chat_id": CHAT}
        self.prov = {MID: {"mark": "company", "created_from_chat_id": CHAT, "start_time": START.isoformat()}}
        self.reg = {MID: {"mark": "company"}}
        self.candidate = {
            "status": "partial", "a_ended_confirmed": True, "scheduled_start": START.isoformat(),
            "b_anchor_at": ANCHOR.isoformat(),
            "b_components": {kind: {"status": "not_ready", "last_error": error} for kind, error in ERRORS.items()},
        }
        self.state = {"candidates": {MID: self.candidate}}
        self.config_path = Path(temporary.name) / "cfg.json"
        for module, name, value in [
            (poller, "CONFIG_PATH", self.config_path),
            (poller, "DEFAULT_TARGET", CHAT),
            (poller, "log", mock.Mock()),
            (poller, "atomic_state_write", mock.Mock()),
            (service, "allowed_group_chat_ids", mock.Mock(return_value={CHAT})),
            (service, "load_auto_send_ledger", mock.Mock(return_value=(None, "", None))),
        ]:
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.deliver = mock.Mock()
        patcher = mock.patch.object(service, "poller_deliver_component", self.deliver)
        patcher.start()
        self.addCleanup(patcher.stop)

    def timeout(self, minutes=31):
        with mock.patch.object(poller, "now_sh", return_value=ANCHOR + timedelta(minutes=minutes)):
            return poller.process_candidate(MID, {}, self.prov[MID], self.cfg, self.state,
                                            registry_entry=self.reg[MID])

    def tick(self, minutes):
        with mock.patch.object(poller, "now_sh", return_value=ANCHOR + timedelta(minutes=minutes)):
            return poller.poll_late_material(self.state, self.prov, self.reg, self.cfg)

    def test_late_only_missing_piece_and_state_is_once_per_slot(self):
        self.candidate["b_components"]["recording_link"] = {"status": "verified"}
        self.assertEqual(self.timeout()["action"], "b_gave_up")
        self.assertEqual(self.candidate["late_material_retry"]["pending"], ["transcript"])
        self.assertIsNone(self.tick(44))
        self.deliver.assert_not_called()
        self.assertIsNotNone(self.tick(47))
        self.assertIsNone(self.tick(47))
        self.assertEqual(self.deliver.call_count, 1)

        def arrives(mid, kind, target, comp, **kw):
            self.assertEqual((mid, kind, target), (MID, "transcript", CHAT))
            self.assertFalse(kw["dry_run"])
            comp.update(status="verified", ready_payload={"export_id": "fixture"})
        self.deliver.side_effect = arrives
        self.assertIsNotNone(self.tick(61))
        self.assertEqual(self.candidate["status"], "auto_sent")
        self.assertNotIn("late_material_retry", self.candidate)
        self.assertIsNone(self.tick(90))
        self.assertEqual(self.deliver.call_count, 2)

    def test_last_regular_slot_can_enroll_without_reopening_history(self):
        self.candidate["b_last_slot_seconds"] = 1500
        self.assertEqual(self.timeout(30)["action"], "b_gave_up")
        self.assertIn("late_material_retry", self.candidate)
        self.candidate.pop("late_material_retry")
        self.deliver.reset_mock()
        self.assertIsNone(self.tick(60))
        self.deliver.assert_not_called()

    def test_unknown_failure_not_planned_and_old_b_gave_up_untouched(self):
        self.candidate["b_components"]["transcript"]["last_error"] = "RuntimeError:operation_failed"
        self.candidate["b_components"]["recording_link"]["status"] = "uncertain"
        self.timeout()
        self.assertNotIn("late_material_retry", self.candidate)
        self.assertIsNone(self.tick(45))
        self.deliver.assert_not_called()

    def test_disallow_cancel_reschedule_private_expired_paused(self):
        for scenario in ("paused", "private", "cancelled", "rescheduled", "expired", "disabled", "old"):
            with self.subTest(scenario=scenario):
                self.candidate.pop("late_material_retry", None)
                self.candidate["status"] = "partial"
                self.reg[MID] = {"mark": "company"}
                self.prov[MID]["start_time"] = START.isoformat()
                self.config_path.with_name("post-meeting-poller.PAUSED").unlink(missing_ok=True)
                self.cfg.pop("late_material_retry_enabled", None)
                self.timeout(46 if scenario == "old" else 31)
                if scenario == "paused":
                    self.config_path.with_name("post-meeting-poller.PAUSED").touch()
                elif scenario == "private":
                    self.reg[MID]["mark"] = "private"
                elif scenario == "cancelled":
                    self.reg[MID]["cancelled"] = True
                elif scenario == "rescheduled":
                    self.prov[MID]["start_time"] = (START + timedelta(days=7)).isoformat()
                elif scenario == "disabled":
                    self.cfg["late_material_retry_enabled"] = False
                self.assertIsNone(self.tick(136 if scenario == "expired" else 45))
        self.deliver.assert_not_called()

    def test_skip_missed_slots_and_respect_quota_before_and_during(self):
        self.timeout()
        self.state["b_quota_retry_at"] = (ANCHOR + timedelta(minutes=90)).isoformat()
        self.assertIsNone(self.tick(88))
        self.deliver.assert_not_called()
        self.deliver.side_effect = service.PollerQuotaError("fixture")
        self.assertIsNotNone(self.tick(91))
        self.assertEqual(self.deliver.call_count, 1)
        marker = self.candidate["late_material_retry"]
        self.assertEqual(marker["last_slot"], 90 * 60)
        self.assertEqual(marker["pending"], ["transcript", "recording_link"])
        self.assertEqual(marker["next_at"], (ANCHOR + timedelta(minutes=120)).isoformat())
        self.assertIsNone(self.tick(96))
        self.assertEqual(self.deliver.call_count, 1)


    def test_uncertain_piece_drops_out_even_if_other_piece_remains_unready(self):
        self.timeout()
        def previous_send(_mid, kind, _target, comp, **_kwargs):
            if kind == "transcript":
                comp.update(status="uncertain")
        self.deliver.side_effect = previous_send
        self.assertIsNotNone(self.tick(45))
        self.assertEqual(self.candidate["late_material_retry"]["pending"], ["recording_link"])
        self.assertIsNotNone(self.tick(60))
        self.assertEqual([call.args[1] for call in self.deliver.call_args_list],
                         ["transcript", "recording_link", "recording_link"])

    def test_pause_mid_loop_preserves_remaining_pending_and_idle_check(self):
        self.timeout()
        self.assertFalse(poller.late_material_due(self.state, self.cfg, ANCHOR + timedelta(minutes=35)))
        self.assertTrue(poller.late_material_due(self.state, self.cfg, ANCHOR + timedelta(minutes=45)))

        def pause_after_first(_mid, _kind, _target, _comp, **_kwargs):
            poller.CONFIG_PATH.with_name("post-meeting-poller.PAUSED").touch()

        self.deliver.side_effect = pause_after_first
        self.assertIsNotNone(self.tick(45))
        self.assertEqual(self.candidate["late_material_retry"]["pending"], ["transcript", "recording_link"])
