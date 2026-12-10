"""多段录制命名回归：仅使用合成资料，不访问个人目录或网络。"""
import bootstrap
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import business_export as service


class MultiSegmentNamingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for patch in (mock.patch.object(service, 'SOURCE', Path(temp.name)),
                      mock.patch.object(service, 'permitted', return_value={})):
            patch.start()
            self.addCleanup(patch.stop)
        self.rows = [
            {'record_file_id': '800002', 'subject': '合成排期会议',
             'meeting_start_time': '2026-01-02T13:44:00+00:00'},
            {'record_file_id': '800001', 'subject': '合成排期会议',
             'meeting_start_time': '2026-01-02T21:00:00+08:00'},
        ]
        self.sources = [{'record_file_id': row['record_file_id']} for row in self.rows]

    def name(self, kind='transcript'):
        with mock.patch.object(service, 'live_search_records', return_value=self.rows):
            return service.native_name('900001', kind, self.sources)

    def test_combined_transcript_uses_earliest_local_start(self):
        name, evidence = self.name()
        self.assertEqual(name, '20260102210000-合成排期会议-逐字稿文本.md')
        self.assertEqual({p['record_file_id'] for p in evidence}, {'800001', '800002'})
        self.assertTrue(all(p['combined_recordings'] for p in evidence))
        self.rows.reverse()
        self.assertEqual(self.name()[0], name)

    def test_combined_minutes_use_same_rule(self):
        self.assertEqual(self.name('minutes')[0], '20260102210000-合成排期会议-纪要文本.md')

    def test_single_recording_name_unchanged(self):
        self.rows = self.rows[1:]
        self.sources = self.sources[1:]
        name, evidence = self.name()
        self.assertEqual(name, '20260102210000-合成排期会议-逐字稿文本.md')
        self.assertNotIn('combined_recordings', evidence[0])

    def test_conflicting_titles_remain_rejected(self):
        self.rows[0]['subject'] = '其他合成会议'
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.name()

    def test_explicit_conflicting_names_remain_rejected(self):
        self.rows[0]['transcript_file_name'] = '20260102214400-合成排期会议-逐字稿文本.md'
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.name()

    def test_missing_source_metadata_remains_rejected(self):
        self.sources.append({'record_file_id': '800003'})
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.name()

    def test_missing_timezone_remains_rejected(self):
        self.rows[0]['meeting_start_time'] = '2026-01-02T21:44:00'
        with self.assertRaisesRegex(ValueError, 'timezone'):
            self.name()


if __name__ == '__main__':
    unittest.main()
