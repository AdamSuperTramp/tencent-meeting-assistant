"""在合成本机目录中验证部署静默配置、备份及暂停状态，不启动服务。"""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DeployHeartbeatTests(unittest.TestCase):
    def test_deploy_preserves_pause_and_unrelated_settings(self):
        for paused in (False, True):
            with self.subTest(paused=paused), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                repo = base / 'repo'
                home = base / 'home'
                for directory in (repo / 'scripts', repo / 'config', repo / 'prompts',
                                  home / '.openclaw/workspace', home / '.openclaw/automations',
                                  home / 'Library/LaunchAgents', base / 'bin'):
                    directory.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / 'scripts/deploy.sh', repo / 'scripts/deploy.sh')
                (repo / 'prompts/assistant-rules.md').write_text('合成的新规则\n')
                prompt = home / '.openclaw/workspace/AGENTS.md'
                prompt.write_text('合成的旧规则\n')
                config = home / '.openclaw/openclaw.json'
                original = {
                    'mcp': {'servers': {'tencent-meeting': {'command': 'old-python', 'args': ['old.py']}}},
                    'agents': {'defaults': {'heartbeat': {'every': '30m'}}, 'entries': {
                        'main': {'heartbeat': {'every': '10m', 'target': 'owner', 'timeoutSeconds': 90}},
                        'other': {'heartbeat': {'every': '1h', 'target': 'owner'}},
                    }},
                    'channels': {'feishu': {'enabled': True, 'allowFrom': ['ou_fixture']}},
                }
                config.write_text(json.dumps(original))
                (repo / 'config/runtime.local.json').write_text(json.dumps({
                    'openclaw_config': str(config), 'python': '/synthetic/python3',
                }))
                plist = home / 'Library/LaunchAgents/ai.openclaw.post-meeting-poller.plist'
                plist.write_bytes(plistlib.dumps({'Label': 'ai.openclaw.post-meeting-poller'}))
                pause = home / '.openclaw/automations/post-meeting-poller.PAUSED'
                if paused:
                    pause.touch()
                automation = home / '.openclaw/automations/post-meeting-export.json'
                automation.write_text('{"enabled":false,"send_enabled":false}')
                launchctl = base / 'bin/launchctl'
                launchctl.write_text('#!/bin/sh\nexit 0\n')
                launchctl.chmod(0o755)
                env = dict(os.environ, HOME=str(home), PATH=str(base / 'bin') + ':' + os.environ['PATH'])
                subprocess.run(['/bin/bash', str(repo / 'scripts/deploy.sh')], env=env,
                               check=True, capture_output=True, text=True)
                actual = json.loads(config.read_text())
                self.assertEqual(actual['agents']['entries']['main']['heartbeat'], {
                    'every': '0m', 'target': 'none', 'timeoutSeconds': 90,
                })
                self.assertEqual(actual['agents']['defaults'], original['agents']['defaults'])
                self.assertEqual(actual['agents']['entries']['other'], original['agents']['entries']['other'])
                self.assertEqual(actual['channels'], original['channels'])
                self.assertEqual(pause.exists(), paused)
                self.assertEqual(automation.read_text(), '{"enabled":false,"send_enabled":false}')
                backups = list(config.parent.glob('openclaw.json.pre-tma-*'))
                self.assertEqual(len(backups), 1)
                self.assertEqual(json.loads(backups[0].read_text()), original)
                self.assertEqual(prompt.read_text(), '合成的新规则\n')
                self.assertEqual(list(prompt.parent.glob('AGENTS.md.pre-tma-*'))[0].read_text(), '合成的旧规则\n')
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
