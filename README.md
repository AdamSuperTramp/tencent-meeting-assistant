# 腾讯会议助手

这是一个运行在本机 OpenClaw Gateway 上的飞书腾讯会议助手项目。OpenClaw 负责飞书 WebSocket 通道、Agent 和 MCP 宿主；本仓库负责腾讯会议桥接、隐私与来源登记、资料导出、消息投递及会后自动化。

## 架构

```mermaid
flowchart LR
    F[飞书私聊 / 白名单群] --> G[OpenClaw Gateway]
    G --> A[腾讯会议助手 Agent]
    A --> O[owner_only_bridge]
    O --> E[business_export]
    O --> B[tencent_meeting_mcp_bridge]
    B --> T[腾讯会议官方 MCP]
    E --> L[飞书文件/消息投递与回读]
    J[macOS LaunchAgent] --> P[post_meeting_poller]
    P --> E
    P --> T
```

## 功能

- 预约、改期、查询和取消腾讯会议。
- 查询会议纪要、逐字稿和录播信息。
- 按当前飞书会话交付 Markdown 纪要/逐字稿或录播链接卡片，并验证投递结果。
- 为助手创建的公司会议保存来源记录；手动和自动导出使用登记和发送账本。
- 会后轮询器等待明确的会议结束状态及逐字稿、录播链接就绪，再按配置投递。

## 目录

- `src/`：生产代码。
- `tests/`：离线测试，必须使用合成数据。
- `prompts/assistant-rules.md`：OpenClaw 工作区行为规则的源文件，部署时与运行工作区保持同一份。
- `config/runtime.example.json`：路径配置示例。
- `config/runtime.local.json`：本机路径、内部 ID 等设置；不纳入 Git。
- `scripts/deploy.sh`：生成轮询器 LaunchAgent 配置并部署。
- `scripts/`：状态检查、部署、暂停/恢复入口。

会议数据、密钥、OpenClaw 配置、投递账本和日志不属于仓库，路径由本机 `config/runtime.local.json` 管理。首次在新机器部署前，先按示例建立本机配置并确认数据目录和服务身份。

## 当前本机部署

本机部署由 `scripts/deploy.sh` 管理：OpenClaw MCP 指向 `src/owner_only_bridge.py`，会后轮询器由 `ai.openclaw.post-meeting-poller` 每分钟唤醒。当前飞书通道使用一个私聊白名单和两个群白名单，群聊需 @ 助手。会后自动发送开关由 `~/.openclaw/automations/post-meeting-export.json` 控制。

旧的验收记录保存在原数据目录，部分记录描述的是早期关闭状态；实时行为以本机 OpenClaw 配置和自动化配置为准。查看 [架构与运行说明](docs/architecture-and-operations.md)。

## 只读会后诊断

在 Mini 的项目目录运行：

```sh
./scripts/doctor.sh 991888 --scheduled-start '2026-12-18T21:00:00+08:00'
```

请替换成需要核对的腾讯 `meeting_id` 与预约开始时间。参数 `--scheduled-start` 可选；用于核对轮询器记录的预约时间、拒绝读取不匹配或无法核对的实例。它不等于对腾讯子会议 ID 的再次核验；有复用 ID 或改期争议时必须另行从腾讯确认同一次实例。仓库原有账本的键是会议 ID、资料类型及目标群，不是预约时间。未传时间时输出 `occurrence: not_requested`，不可当成已确认同次。

命令只读本地轮询状态、会后自动化配置与当前目标群的两份发送回执，并输出版本化 JSON，不读取凭据文件、导出正文或源日志，不联网、不补发、不创建账本。飞书 `verified` 仅指本地已有匹配的回读回执；`uncertain` 或 `unknown` 不代表漏发，须到原目的地对账。大脑 `accepted` 仅指接收，不代表索引。诊断会省略错误原文、消息 ID、群 ID、正文及链接。

`first_blocked_stage` 是优先调查入口，不是确认故障，也不是补发授权。大脑可独立于飞书处理；`existing_due` 与 `next_due` 只反映本地现有时间点（可能已过），无记录就不猜测新排程。机器不可达时仍无法使用本命令；输出也不是实时外部验收。


### 资料迟到后的有限补查

常规模式的资料窗口为确认结束后 30 分钟。只有本版本新进入超时、已核实公司登记与原目标群来源、且本地预约时间相同的会议，才对明确「逐字稿未生成／录播未就绪」的未送达项登记有限补查。复用 Mini 的现有轮询器和发送账本，不增加定时任务。以结束确认时间为基准，在 +45、+60、+90、+120 分钟各最多处理一次，错过不补跑多轮，+135 分钟停止。诊断命令以 `feishu_late_material` 单独显示登记时间。

历史超时不会自动重新登记；已发、结果不明、权限不明、改期或已取消均不会自动重发。暂停、关闭发送和限流仍生效。取得逐字稿后，企业大脑交付沿用原独立队列和原回执规则。如需关掉这项补查，可在 Mini 的现有会后自动化配置中设 `"late_material_retry_enabled": false`，不影响普通 30 分钟窗口。

## 按需轮询

在会后自动化配置中开启 `"adaptive_polling_enabled": true` 后，目标群内登记完整的公司会议在预约开始后 20 分钟首次检查，之后固定每 10 分钟检查一次，开始后 4 小时停止。腾讯仍显示录制中时继续等待。新逐字稿就绪后可并发投递飞书和企业大脑。第 30 分钟查询有 90 秒唤醒余量，明确未就绪的缺项按第 45、60、75、90、120、180、240 分钟补查，最迟第 255 分钟截止。关闭此开关恢复常规时间表。详见[运行说明](docs/architecture-and-operations.md#结束检查)。
