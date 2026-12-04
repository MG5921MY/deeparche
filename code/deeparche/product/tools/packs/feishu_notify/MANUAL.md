# MANUAL —— feishu_notify（飞书出站通知）

> 包内唯一正文源；产品文档只放指针。当前活动飞书面只有本工具包；
> 飞书入站渠道已归档（`code/archived/feishu_channel/`，不维护）。

## 1. 能力

| 工具 | 用途 |
|------|------|
| `feishu_send` | text / markdown / post / card；target / 显式 chat_id/open_id；reply / thread / mentions |
| `feishu_send_media` | 本地图片 / 文件 / 音频 / 视频（视频原生 media 消息） |
| `feishu_targets` | 列出 enabled 命名目标 |

CLI：`/feishu targets list|discover|test <name>`、`/feishu pair ...`。

**不做**：入站、常驻长连接、渠道会话；配对是本地短 WS（见 §5），不建队列/会话。

## 2. 配置（唯一来源）

```toml
[tools.feishu_notify]
mode = "app"                       # app | webhook | auto
app_id = "${FEISHU_APP_ID}"
app_secret = "${FEISHU_APP_SECRET}"
base_url = "https://open.feishu.cn"
timeout_s = 10
default_target = "team"
max_chars = 4000
max_file_bytes = 31457280
max_image_bytes = 10485760
max_opus_bytes = 31457280
max_video_bytes = 31457280
default_title = "DeepArche 通知"
card_template = "blue"
webhook = "${FEISHU_WEBHOOK_URL}"
webhook_secret = "${FEISHU_WEBHOOK_SECRET}"

[tools.feishu_notify.targets.team]
kind = "chat"                      # chat | user
id = "${FEISHU_TEAM_CHAT_ID}"
label = "研发群"
description = "研发团队通知"
tags = ["team", "dev"]
enabled = true

[tools.feishu_notify.targets.me]
kind = "user"
id = "${FEISHU_ME_USER_ID}"
label = "我"
enabled = true
```

规则：

- `${VAR}` 从环境变量解析；也允许明文；缺失时发送可见报错；
- `enabled=false` 的 target 不暴露、不可发送；
- `default_target` 必须是 enabled target；
- target 与显式 `chat_id`/`open_id` 互斥；`chat_id`/`open_id` 互斥；
- webhook 只支持群推送、text/simple card；不支持 reply/thread/mentions/媒体；
- secret 不进入日志/异常/工具返回。

## 3. `feishu_send`

```json
{
  "content": "正文（必填）",
  "format": "text | markdown | post | card",
  "title": "仅 post/card",
  "target": "命名目标",
  "chat_id": "显式群（管理员）",
  "open_id": "显式私聊（管理员）",
  "reply_to_message_id": "回复目标消息",
  "reply_in_thread": false,
  "mentions": ["ou_xxx"],
  "card_json": {"elements": []}
}
```

- `text`：纯文本；
- `markdown`：飞书卡片 `lark_md`；
- `post`：飞书富文本；
- `card`：默认卡片或 `card_json` 覆盖；
- 模型优先使用 `target`；`chat_id/open_id` 仅管理员/兼容。

## 4. `feishu_send_media`

```json
{
  "image_paths": ["a.png"],
  "file_paths": ["report.pdf"],
  "audio_path": "voice.opus",
  "video_path": "clip.mp4",
  "cover_path": "cover.png",
  "text": "可选说明（先发文本）",
  "target": "team",
  "reply_to_message_id": "...",
  "reply_in_thread": false
}
```

- 四类媒体必须且只能给一类；
- 只接受 **work_dir 内本地文件**，拒绝 URL/目录；
- 按类别上限：图片 `max_image_bytes`（≤10MB）、文件 `max_file_bytes`、`.opus` `max_opus_bytes`、视频 `max_video_bytes`（各≤30MB）；超限可见错误；
- `.opus` 原样以 audio 消息发送；其他音频自动转 Ogg/Opus（av/libopus，
  48kHz）后以 audio 消息发送；转换失败可见，不静默回退 file（可显式用
  `file_paths` 作为文件发送）；
- `.mp4` 视频以 `msg_type=media` 原生视频消息发送；可选 `cover_path`（仅视频、work_dir 内本地图片、受 `max_image_bytes` 限制）作为封面：先上传 image 得到 image_key，再发 media；封面失败零 caption/video；不自动抽帧、不伪造封面；未给 cover_path 时 payload 仍只有 file_key；
- 媒体路径进入审批资源声明。

## 5. CLI

```text
/feishu targets list          # 列出 enabled 目标（不返回 secret）
/feishu targets discover      # 调 list_chats（只读，不启动长连接）
/feishu targets test <name>   # 向目标发送测试消息
/feishu pair <name> <chat|user> [label]
                              # 启动一次性短 WS 配对（5 分钟/5 次尝试）
/feishu pair status           # pending/success/timeout/cancelled/idle
/feishu pair cancel           # 关闭短 WS；不写 target
/feishu help                  # 用法
```

- `targets list` 的 `status` 列：`ready` / `missing FEISHU_*` / `missing id`；
  只显示环境变量名或通用提示，不显示真实 chat_id/open_id；
- 群聊配对：请在目标群中 **@本机器人** 后发送 `pair <code>`；群聊通常需要 @
  才会转发，若发送后无响应，请确认 @ 的是本机器人；
- 私聊配对：请在目标用户私聊中发送 `pair <code>`（不需要 @）。

配对成功后写入**同一配置来源层**：

```dotenv
# <source_dir>/.env
FEISHU_TEAM_CHAT_ID=oc_xxx
FEISHU_ME_USER_ID=ou_xxx
```

```toml
[tools.feishu_notify.targets.team]
kind = "chat"
id = "${FEISHU_TEAM_CHAT_ID}"
label = "研发群"
enabled = true
```

- `<name>`：小写字母/数字/连字符；`<name>` 中的 `-` 在 env 键中变 `_`；
- `chat` → `CHAT_ID`，`user` → `USER_ID`（解析为 open_id）；
- **首个 target 自动默认**：仅当配置中 target 条目数为 0、`default_target`
  为空、且本次是新建 target 时，`target` 与 `default_target` 在同一次 TOML
  原子写中落盘；第二个 target 不自动默认；`--no-default` 可仅对本次配对退出；
- 已存在 target → 显示旧 kind/label/掩码 ID 并要求确认；不静默覆盖；
- 配对码只显示在本地终端；不写飞书/日志；
- 单实例锁与监听互斥；死 pid / 超时 / 损坏超 grace 的 stale lock 自动清理，
  活跃锁可见拒绝；
- 不写输入队列、不建会话、不常驻；

## 6. 权限与安全

- App Bot 需要发消息权限；discover 需要 `im:chat` 类只读权限；
- 目标必须是机器人可见的群/用户；
- 发送内容会外发到飞书（第三方）；不要在通知中放 secret；
- 错误信息只含业务码/HTTP 状态/脱敏片段。
