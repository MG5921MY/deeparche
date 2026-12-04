# 协议规范 · 阅读索引（防误读）

> 更新：2026-09-18。本目录文档多来自 **真实端点实测** 与官方文档摘录；
> 使用时仍须 **用当前代码与真实调用验证**（协议会因端点/SDK 演变）。

## 权威顺序（冲突时）

1. **当前代码 + 全量/协议守卫测试**（`llm/adapter.py`、`llm/stream_parser.py`、`test_adapter_protocol` 等）
2. **用户/项目定稿**（如 subagent 默认值以 `orch/subagent_config.py` 为准：`max_concurrent=8`，`max_total=0`，`max_turns_max=0`）
3. 本目录文档的 **实测结论与官方协议事实**（usage 字段、缓存端点分层、流式 usage 位置等）
4. 文档中的 **历史 SDK 版本号、旧默认值草稿**——仅作考古，**禁止当现状**

## 按主题选读

| 主题 | 文档 | 防误读要点 |
|------|------|------------|
| LLM 缓存策略 | **11**（先读 §0 项目缓存定案） | Anthropic tools 失效 ≠ 全网；DeepSeek/MiMo 实测优先 |
| compatible usage / thinking | **01** + **02** | 流式 usage **任意块**都要收；还有 `reasoning_effort` |
| responses / claude wire | 03–06 | 字段以 SDK/实测为准；claude 推理 token 名是 thinking_tokens |
| MCP | 07 | 连接/远程见 builtin 与 example.toml |
| Skills / FC / structured | 08–10 | 与 adapter 保守 schema 子集一致 |
| 用户工具 | **12**（§8/§9 已校准） | 取消分路径；禁止误读为「禁止热重载」 |
| 子代理 | **13**（§5 默认已校准） | 对外契约 vs 实现签名演进；默认值以代码为准 |

## 与后续任务

- R4-2：不改 tools schema / system；对外子代理契约不变 → 13 可作为验收依据  
- F8：未实施前，12 §8 已写明后台 **不保证** 协作取消  
- 改文档时：**追加校准说明**，不要删掉实测证据段落  
