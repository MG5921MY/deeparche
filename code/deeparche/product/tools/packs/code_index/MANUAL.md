# MANUAL —— code_index（向量化代码索引）

> 包内唯一正文源（`product/tools/packs/code_index/MANUAL.md`）；产品文档
> 只放指针，不复制正文。

## 1. 它做什么

把工作区代码切块 → 调 **embedding 接口** → 建立本地向量索引；查询时按
**语义相似度**返回相关代码位置。它是**显式工具**（index/query/status/reset
四个动作）——没有后台守护、没有自动索引。

**与其它检索工具的分工**：

| 工具 | 能力 | 适用 |
|------|------|------|
| `repo_map` | 结构（文件/符号地图） | "这个项目有哪些文件/入口" |
| `file_grep` | 文本精确匹配 | "这个名字/字符串在哪出现" |
| **`code_index`** | **语义近似** | "处理重试逻辑的代码在哪"（不知道确切命名） |

## 2. 配置（`deeparche.toml`）

```toml
[tools.code_index]
base_url = "https://api.siliconflow.cn/v1"   # OpenAI 兼容 embeddings 端点（含 /v1）
model = "BAAI/bge-m3"                        # embedding 模型名
api_key = "${SILICONFLOW_API_KEY}"          # 凭证环境变量（只从环境读）
# 可选（默认见 defaults.toml）：
# include = ["*.py", "*.md"]   # 扫描 glob（默认代码/文档类）
# exclude = ["*_test.py"]      # 追加排除
# top_k = 5                    # query 默认条数
# min_score = 0.35             # 相似度下限（0..1）
# dimension = 0                # 向量维度（0/缺省 = 从模型自动检测；正数 = 强制校验）
# batch = 16                   # 每请求条数
# index_dir = ".deeparche/code_index"
# lock_timeout_s = 30.0        # index/reset 跨进程锁等待（秒）
```

**隐私提示**：`index` 动作会把命中的代码块**文本**发送到 `base_url` 指向的
服务做嵌入——请确认该服务可信；`.env`/密钥类文件已在 skip 约定内，但请
自行检查 `include/exclude`。凭证只从环境变量读，**不进索引文件/日志/输出**。

## 3. 动作

| action | 说明 |
|--------|------|
| `index` | 扫描（include/exclude + 产品 skip 目录约定 + **工作区 ignore 文件**如 `.gitignore`——与文件工具同源）→ 行窗口切块（默认 60 行/重叠 10）→ 批量嵌入 → 落盘；同模型重跑按块哈希**复用**未变向量（增量） |
| `query` | `text=` 问题/关键词 → 余弦相似度 → top_k（`min_score` 过滤）→ `path:行区间 + score + 片段`（超预算自动落盘——路径引用） |
| `status` | 有无索引/块数/文件数/维度/模型/创建时间/大小（**不打印 key**） |
| `reset` | 删除本工具索引目录（显式；返回释放空间） |

## 4. 存储与边界

- 索引目录：`<work_dir>/.deeparche/code_index/`（`manifest.json` 元数据 +
  `vectors.f32` float32 行主序）——零新依赖、可整目录删除、可被 `reset` 清理；
- 扫描范围：`include/exclude` glob + 产品 skip 目录约定 + **工作区 ignore 文件**
  （`.gitignore` / `.deeparcheignore`——`[tools].ignore_files` 单源，
  **与 `file_grep`/`file_glob`/`file_list` 同一套语义**）；命中 ignore 的目录
  **整树跳过** ⇒ 用 `.gitignore` 表达"这不是项目内容"即可控制索引范围；
- 上限：`max_chunks`（默认 8000，超出**报错**不静默截断）、
  `max_file_bytes`（默认 200 KB，超出跳过——计数在 index 结果可见）、
  二进制/非 UTF-8 文件跳过（计数可见）；
- 失败语义：未配置/凭证缺失/网络失败/响应异常/模型或维度不一致 → **可见
  错误**（不回退空结果）；索引损坏 → 提示 `reset` 后重建；
- 不是向量数据库：无并发写保护（单写者假设）、无检索服务化、无自动更新
  钩子——代码变更后请重跑 `index`（增量复用使重跑便宜）。

## 5. 缓存与铁律

- 工具调用是**独立请求**（不进主会话消息）——主会话 system/tools 字节零影响；
- 工具描述为稳定契约（无动态数量/版本号）——发行说明中记录缓存纪元；
- 输出遵循"可见截断/落盘"约定（`store_preview`——与其它工具同一策略）。
