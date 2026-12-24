"""纯函数准入边界校验：避免业务模块重复动态重载入口桥。"""
from __future__ import annotations

import json


def non_main_agent_isolated(agent):
    if not isinstance(agent, dict):
        return False
    tools = agent.get('tools')
    if not isinstance(tools, dict):
        return False
    allow = tools.get('allow')
    if not isinstance(allow, list) or not all(isinstance(x, str) and x.strip() for x in allow):
        return False
    for item in allow:
        low = item.strip().lower()
        if low in ('*', 'bundle-mcp', 'tencent-meeting') or 'mcp' in low or 'tencent-meeting' in low:
            return False
    return True


def exclusive_owner(cfg, owner, trusted_group_ids):
    if not isinstance(cfg, dict):
        return False
    channels = cfg.get('channels', {})
    feishu = channels.get('feishu', {})
    gp = feishu.get('groupPolicy')
    groups_ok = (gp == 'disabled') or (
        gp == 'allowlist'
        and feishu.get('requireMention') is True
        and isinstance(feishu.get('groupAllowFrom'), list)
        and all(isinstance(x, str) and x.startswith('oc_') for x in feishu.get('groupAllowFrom', []))
        and set(feishu.get('groupAllowFrom', [])) == trusted_group_ids
        and bool(trusted_group_ids)
    )
    entries = cfg.get('agents', {}).get('entries', {})
    agents_ok = (
        isinstance(entries, dict)
        and 'main' in entries
        and all(non_main_agent_isolated(v) for k, v in entries.items() if k != 'main')
    )
    return (
        feishu.get('enabled') is True
        and feishu.get('dmPolicy') == 'allowlist'
        and feishu.get('allowFrom') == [owner]
        and groups_ok
        and not any(k != 'feishu' and v.get('enabled', False)
                    for k, v in channels.items() if isinstance(v, dict))
        and agents_ok
    )


def guard(config_path, owner, trusted_group_ids):
    try:
        cfg = json.loads(config_path.read_text())
        ok = exclusive_owner(cfg, owner, trusted_group_ids)
        tools = cfg.get('agents', {}).get('entries', {}).get('main', {}).get('tools', {})
        ok = ok and set(tools.get('allow', [])) in ({'bundle-mcp'}, {'bundle-mcp', 'feishu_app_scopes'})
    except Exception:
        ok = False
    if not ok:
        raise PermissionError('Owner-only admission boundary changed; team MCP identity adapter is not implemented')
