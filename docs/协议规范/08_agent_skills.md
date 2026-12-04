# 协议规范 08：Agent Skills（SKILL.md 开放标准）

> 版本：2026-08-19（补充——发现机制 08-16 已落地：锚定+声明——
> 第 6 节"差距（待校准）"已过时——见 .tasks/DONE/发现机制明确化-20260816.md）


> 依据：agentskills.io 开放标准 + Anthropic 官方公告 + Claude Code skills 文档（人工抓取原文）+ 本项目技能目录现状

## 1. 标准定位

Agent Skills = 把指令/元数据/资源打包为目录的技能，让 agent 按需加载。**跨工具开放标准**（Claude Code/Claude.ai/Agent SDK 等实现）；Claude Code 在其上扩展额外字段。

## 2. SKILL.md 格式（frontmatter 字段）

| 字段 | 必填 | 约束 |
|---|---|---|
| `name` | ✅ | ≤64 字符；仅小写字母/数字/连字符；不得以连字符开头/结尾；**不得含 `--`**；**必须与父目录名一致** |
| `description` | ✅ | 1-1024 字符；说明"做什么+何时用"（模型匹配依据） |
| `license` | ❌ | 许可证名或捆绑许可证文件名 |
| `compatibility` | ❌ | ≤500 字符；环境要求（目标产品/系统包/网络） |
| `metadata` | ❌ | 任意 key-value（author/version 等） |
| `allowed-tools` | ❌ | 空格分隔预批准工具（Experimental） |

- 结构：YAML frontmatter（`---` 定界）+ Markdown 正文；正文建议 **<5000 tokens / 500 行**
- 宽松解析：name 与目录名不符/超长 → 警告仍加载；description 缺失或 YAML 不可解析 → 跳过

## 3. 目录结构

```
skill-name/
├── SKILL.md          # 必需：元数据 + 指令
├── scripts/          # 可选：可执行代码（自包含/文档化依赖/友好报错）
├── references/       # 可选：文档（REFERENCE.md 等）
├── assets/           # 可选：模板/图片/数据
└── ...               # 任意附加文件
```
文件引用用**相对路径**（相对技能根）；建议引用不超过一层。

## 4. 发现与三层渐进披露

> 2026-08-18 官网校监：**三层披露与具体数字（~100 tokens/<5000 tokens/<500 行）为
> agentskills.io 官方标准原文** ✓（"Metadata (~100 tokens): ... loaded at startup"/
> "Instructions (< 5000 tokens recommended)"/"Keep your main SKILL.md under 500 lines"）。
> 以下"扫描细节"（.git 跳过/深度 4-6 层/≤2000 目录）与冲突规则（项目覆盖用户）在
> agentskills.io 开放标准**未找到**——来自 Claude Code 实现文档（非开放标准——
> 来源标注：本项目扫描实现参考 Claude Code 行为）。

**扫描**：找含 SKILL.md 的子目录；跳过 .git/node_modules；深度 4-6 层；≤2000 目录；项目级覆盖用户级；冲突告警。（Claude Code 实现细节——非开放标准）

| 层级 | 时机 | 成本 | 内容 |
|---|---|---|---|
| **L1 元数据** | 启动常驻 | ~100 tokens/技能 | name + description（system prompt 匹配依据） |
| **L2 指令** | 激活时 | <5000 tokens | 完整 SKILL.md 正文 |
| **L3 资源** | 引用时才读 | 按需 | scripts/references/assets |

目录约定：项目级 `<project>/.agents/skills/`、用户级 `~/.agents/skills/`（互操作约定）；`~/.claude/skills/` 等客户端特定目录为兼容变体。

## 5. Claude Code 扩展字段（v2.1.x）

`when_to_use`（追加 description，合计截断 1536 字符）、`argument-hint`/`arguments`（命名参数）、`disable-model-invocation`、`user-invocable`（默认 true）、`allowed-tools`/`disallowed-tools`（当轮授权）、`context: fork`（子代理）、`agent`、`background`；字符串替换 `$ARGUMENTS`/`$name`/`${CLAUDE_SKILL_DIR}` 等；`!`+反引号动态上下文注入。

## 6. 本项目处理（现状与差距）

- 现状：`main.py` 读 `[skills] directories` 配置的目录（~/.config/deeparche/skills 等），横幅显示发现数
- **差距**（待校准）：
  1. frontmatter 校验（name 约束/description 范围/目录名一致）未实现
  2. 三层渐进披露（L1 常驻 ~100 tokens、L2 激活读正文、L3 按需）未实现——当前一次性加载
  3. 冲突规则（项目级覆盖用户级）未实现
  4. 扫描跳过（.git/node_modules）与深度限制未实现
- 工具注册：`skill` 工具存在（技能激活入口）——详见 cli/main.py

## 7. 结论

Skills 是文件系统开放标准（无需 SDK）——校准成本低、收益明确（token 常驻成本 ~100 tokens/技能 vs 一次性全载）。
