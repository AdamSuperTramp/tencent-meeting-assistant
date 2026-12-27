"""合成时间线，腾讯、飞书、企业大脑全部使用本地替身。"""
import datetime as dt
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import bootstrap
import post_meeting_poller as p

START = dt.datetime(2026, 10, 1, 9, tzinfo=p.TZ)
MID = '99000371'
TARGET = 'oc_fixture'


def at(minutes):
    return START + dt.timedelta(minutes=minutes)


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.config = self.base / 'config.json'
        self.cfg = dict(enabled=True, send_enabled=True, mode='live', target_chat_id=TARGET,
                        adaptive_polling_enabled=True, brain_delivery_since=p.iso(at(-120)))
        self.origin = dict(mark='company', created_from_chat_id=TARGET, created_at=p.iso(at(-60)),
                           start_time=p.iso(START), end_time=p.iso(at(60)))
        self.reg = {'mark': 'company'}
        self.detail = {'meeting_id': MID, 'status': '无状态'}
        self.history = {'meeting_id': MID, 'start_time': p.iso(START)}
        self.calls = []
        self.send = mock.Mock()
        self.brain = mock.Mock()
        self.log = mock.Mock()
        for module, name, value in (
            (p, 'BASE', self.base), (p, 'STATE_PATH', self.base / 'poller-state/state.json'),
            (p, 'CONFIG_PATH', self.config), (p, 'DEFAULT_TARGET', TARGET), (p, 'log', self.log),
            (p, 'load_config', lambda: (self.cfg, self.config)),
            (p, 'load_registry_meetings', lambda: {MID: self.reg}),
            (p.e, 'load_feishu_created_provenance', lambda: {'meetings': {MID: self.origin}}),
            (p.e, 'mcp_call', self.remote), (p.e, 'allowed_group_chat_ids', lambda: {TARGET}),
            (p.e, 'load_auto_send_ledger', lambda *args: (None, '', None)),
            (p.e, 'poller_deliver_component', self.send), (p.brain_delivery, 'deliver', self.brain),
        ):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def remote(self, name, args):
        self.calls.append(name)
        if name == 'get_meeting':
            return {'meeting_info_list': [self.detail]}
        if name == 'get_user_ended_meetings':
            return {'meeting_info_list': [self.history]}
        raise AssertionError(name)

    def tick(self, minutes):
        with mock.patch.object(p, 'now_sh', return_value=at(minutes)):
            return p.run_once()

    def candidate(self):
        return p.load_state()['candidates'][MID]

    def test_adaptive_cadence_and_long_watch(self):
        self.detail['status'] = '进行中'
        self.tick(19)
        self.assertFalse(self.calls)
        self.assertEqual(self.candidate()['a_arm_at'], p.iso(at(20)))
        self.assertEqual(self.candidate()['a_deadline_at'], p.iso(at(240)))
        for minute, follow in [(20, 30), (30, 40), (60, 70), (120, 130), (230, 240)]:
            self.tick(minute)
            self.assertEqual(self.candidate()['next_a_check_at'], p.iso(at(follow)))
        self.tick(241)
        self.assertEqual(self.candidate()['status'], 'a_gave_up')
        self.assertEqual(self.calls, ['get_meeting'] * 5)

    def test_switch_off_and_other_origin_keep_original_window(self):
        self.cfg['adaptive_polling_enabled'] = False
        self.tick(10)
        self.assertEqual(self.candidate()['a_arm_at'], p.iso(at(20)))
        self.cfg['adaptive_polling_enabled'] = True
        self.origin['created_from_chat_id'] = 'oc_other'
        self.tick(12)
        self.assertEqual(self.candidate()['a_deadline_at'], p.iso(at(260)))
        self.assertFalse(self.calls)

    def test_active_recording_veto_even_when_history_claims_ended(self):
        self.detail['records'] = [{'state': '转码完成'}, {'state': '录制中'}]
        self.tick(60)
        self.assertEqual(self.calls, ['get_meeting'])
        self.history['records'] = self.detail.pop('records')
        self.tick(70)
        self.assertNotIn('a_ended_confirmed', self.candidate())
        self.send.assert_not_called()
        self.history['records'] = [{'state': '转码中'}]
        self.tick(133)
        self.assertEqual(self.candidate()['b_anchor_at'], p.iso(at(133)))
        self.assertEqual(self.send.call_count, 2)

    def test_cancel_and_wrong_occurrence_do_not_advance(self):
        self.history['start_time'] = p.iso(at(-1440))
        self.tick(60)
        self.detail['status'] = '已取消'
        self.tick(70)
        self.assertEqual(self.candidate()['status'], 'cancelled_skip')
        self.send.assert_not_called()

    def test_quota_covers_history_and_next_cycle(self):
        with mock.patch.object(p.e, 'mcp_call', side_effect=[
                {'meeting_info_list': [self.detail]}, p.e.PollerQuotaError('fixture')]):
            self.tick(60)
        self.tick(64)
        self.assertFalse(self.calls)
        self.tick(65)
        self.assertEqual(self.send.call_count, 2)

    def test_transient_errors_back_off_and_reset(self):
        with mock.patch.object(p.e, 'mcp_call', side_effect=TimeoutError):
            for minute, follow in [(40, 41), (41, 43), (43, 48), (48, 58)]:
                self.tick(minute)
                self.assertEqual(self.candidate()['next_a_check_at'], p.iso(at(follow)))
        self.detail['status'] = '进行中'
        self.tick(58)
        self.assertNotIn('a_failures', self.candidate())
        self.assertEqual(self.candidate()['next_a_check_at'], p.iso(at(68)))

    def test_idle_and_already_sent_are_quiet(self):
        self.tick(0)
        self.log.reset_mock()
        with mock.patch.object(p, 'atomic_state_write') as write:
            self.assertTrue(self.tick(1)['idle'])
            write.assert_not_called()
            self.log.assert_not_called()
        self.send.side_effect = lambda mid, kind, target, comp, **kw: comp.update(status='verified')
        self.tick(60)
        self.send.reset_mock()
        self.tick(61)
        self.assertTrue(self.tick(62)['idle'])
        self.send.assert_not_called()

    @staticmethod
    def missing(mid, kind, target, comp, **kw):
        if kind == 'recording_link':
            comp.update(status='verified')
        else:
            comp.update(status='not_ready', last_error='ValueError:transcript_not_generated')

    def test_last_slot_with_drift_and_sleep_through_first_late_slot(self):
        self.send.side_effect = self.missing
        self.tick(60)
        self.tick(90.8)
        self.assertEqual(self.candidate()['b_last_slot_seconds'], 1800)
        self.assertEqual(self.candidate()['status'], 'b_gave_up')
        self.send.reset_mock()
        self.tick(136)
        self.tick(137)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[1], 'transcript')
        self.assertEqual(self.candidate()['late_material_retry']['last_slot'], 4500)
        self.tick(301)
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn('late_material_retry', self.candidate())

    def test_restart_before_timeout_can_recover_but_never_reopen_sealed_job(self):
        self.send.side_effect = self.missing
        self.tick(60)
        self.send.reset_mock()
        self.tick(142)
        self.assertEqual(self.send.call_count, 1)
        self.tick(316)
        self.assertNotIn('late_material_retry', self.candidate())
        self.tick(320)
        self.assertEqual(self.send.call_count, 1)

    def test_brain_runs_while_feishu_is_in_flight_and_both_checkpoints_survive(self):
        started = threading.Event()
        sent = threading.Event()

        def brain(mid, export, job, save):
            job.update(status='uploading')
            save()
            started.set()
            if sent.wait(2):
                job.update(status='accepted')
                save()

        def feishu(mid, kind, target, comp, *, checkpoint, **kw):
            if kind == 'transcript':
                comp.update(status='ready', ready_payload={'export_id': 'd' * 24})
                checkpoint()
                if not started.wait(2):
                    raise TimeoutError()
                sent.set()
            comp.update(status='verified')
            checkpoint()

        self.send.side_effect = feishu
        self.brain.side_effect = brain
        out = self.tick(60)
        self.assertFalse(out['brain_pending'])
        self.assertEqual(self.candidate()['brain_delivery']['status'], 'accepted')
        self.assertEqual(self.candidate()['status'], 'auto_sent')
        p.run_brain_delivery()
        self.brain.assert_called_once()

    def test_worker_error_preserves_feishu_and_stops_uncertain_resend(self):
        def brain(mid, export, job, save):
            job.update(status='opening')
            save()
            raise TimeoutError()

        def send(mid, kind, target, comp, *, checkpoint, **kw):
            comp.update(status='ready', ready_payload={'export_id': 'd' * 24})
            checkpoint()
            comp.update(status='verified')
            checkpoint()

        self.brain.side_effect = brain
        self.send.side_effect = send
        self.tick(60)
        p.run_brain_delivery()
        self.brain.assert_called_once()
        self.assertEqual(self.candidate()['status'], 'auto_sent')
        self.assertEqual(self.candidate()['brain_delivery']['status'], 'opening')

    def test_brain_retry_cost_and_reset_on_changed_failure(self):
        job = {}
        with mock.patch.object(p.brain_delivery.time, 'time', return_value=100):
            for delay in (300, 600, 1200, 1800, 3600, 3600):
                p.brain_delivery.retry_later(job, 'HTTP_400')
                self.assertEqual(job['retry_at'], 100 + delay)
            p.brain_delivery.retry_later(job, 'connection_unavailable')
            self.assertEqual(job['retry_at'], 160)

    def test_last_quota_keeps_proven_source_pending_for_late_retry(self):
        self.send.side_effect = self.missing
        self.tick(60)
        self.send.side_effect = p.e.PollerQuotaError('fixture')
        self.tick(90.1)
        cand = self.candidate()
        self.assertEqual(cand['late_material_retry']['pending'], ['transcript'])
        self.assertEqual(cand['b_components']['transcript']['quota_backoff_count'], 1)
        self.assertEqual(cand['b_components']['transcript']['last_quota_at'], p.iso(at(90.1)))
        self.assertEqual(p.load_state()['b_quota_retry_at'], p.iso(at(95.1)))

    def test_brain_excludes_untrusted_or_uncertain_and_skips_until_retry(self):
        candidate = {'a_ended_confirmed': True, 'b_components': {
            'transcript': {'ready_payload': {'export_id': 'f' * 24}}}}
        state = {'candidates': {MID: candidate}}

        def due():
            return any(p.pending_brain_jobs(self.cfg, state, {MID: self.origin}, {MID: self.reg}))
        self.assertTrue(due())
        for phase in ('accepted', 'opening', 'uploading', 'uncertain'):
            candidate['brain_delivery'] = {'status': phase}
            self.assertFalse(due())
        candidate['brain_delivery'] = {'status': 'retry', 'retry_at': p.time.time() + 60}
        self.assertFalse(due())
        candidate.pop('brain_delivery')
        self.origin['created_from_chat_id'] = 'oc_other'
        self.assertFalse(due())
        self.origin['created_from_chat_id'] = TARGET
        self.reg['mark'] = 'private'
        self.assertFalse(due())
        self.reg['mark'] = 'company'
        self.config.with_name('post-meeting-poller.PAUSED').touch()
        self.assertFalse(due())

    def test_short_meeting_keeps_twenty_minute_arm_and_four_hour_deadline(self):
        self.origin['end_time'] = p.iso(at(10))
        self.tick(19)
        self.assertFalse(self.calls)
        self.assertEqual(self.candidate()['a_arm_at'], p.iso(at(20)))
        self.assertEqual(self.candidate()['a_deadline_at'], p.iso(at(240)))

    def test_restart_does_not_replay_consumed_last_slot(self):
        self.send.side_effect = self.missing
        self.tick(60)
        state = p.load_state()
        state['candidates'][MID]['b_last_slot_seconds'] = 1800
        p.atomic_state_write(state)
        self.send.reset_mock()
        self.tick(90.5)
        self.send.assert_not_called()
        self.assertEqual(self.candidate()['late_material_retry']['pending'], ['transcript'])
