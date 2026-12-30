"""
产品路径约定（单源——平台零约定：S3 2026-09-12）。

产品的本地级目录布局集中在此：会话/环境缓存/记忆/快照/临时输出/技能目录；
平台层（core/llm/orch/builtin）不感知这些约定，由产品装配显式传入。
"""

from pathlib import Path

LOCAL_DIR = ".deeparche"                       # 本地级目录名（项目/工作区内）
SESSIONS_DIR = Path(LOCAL_DIR) / "sessions"    # FileSessionStore 默认目录
MEMORY_DIRNAME = "memory"                      # 记忆根目录（record + documents）
MEMORY_RECORD_FILENAME = "memory.json"         # 结构化 record（ToolStateStore(tool="memory")）
MEMORY_DOCUMENTS_DIRNAME = "documents"         # Markdown 文档根（memory_docs）
MEMORY_LOCK_FILENAME = "memory.lock"           # record 跨进程锁（存在不代表占用）
SNAPSHOT_DIRNAME = "snapshot"                  # git 快照仓库目录
AUDIT_FILENAME = "audit.log"                   # 权限审计日志文件名
INPUT_HISTORY_FILENAME = "input_history"       # 输入历史（workspace-scoped，JSONL）
INPUT_HISTORY_LOCK_FILENAME = "input_history.lock"  # 输入历史跨进程锁（存在不代表占用）
TMP_DIRNAME = "tmp"                            # 工具大输出临时落盘目录
ATTACHMENTS_DIRNAME = "attachments"            # 会话目录内附件子目录
UPLOADS_DIRNAME = "uploads"                    # 会话输入附件子目录（InputAttachment）
IGNORE_FILENAME = ".deeparcheignore"           # 文件工具忽略文件名（gitignore 语法）
CAPABILITIES_SNAPSHOT = "capabilities.snapshot.json"  # 能力快照（跨会话变更对比）
# 注（2026-10-13）：`GOAL_FILENAME` / `goal_path()` 已删除——goal 于 R4 改**会话级**
# （落点 `<sessions_dir>/<sid>/.state/goal.json`，由 `product/orch/session_store.py`
# 的旁路产物名册整体携带）；工作区级 `goal.json` 落点废弃 ⇒ 该常量与函数**无调用者**
# （死代码，非"保留兼容"——路线要求不做旧版本兼容）。

# 技能默认发现目录（用户全局 + 项目级——相对目录按 work_dir 解析）
SKILL_DIRS = ("~/.deeparche/skills", ".deeparche/skills")


def local_path(work_dir: str | Path, *parts: str) -> Path:
    """本地级目录下的路径（<work_dir>/.deeparche/<parts...>）。"""
    return Path(work_dir).joinpath(LOCAL_DIR, *parts)


def sessions_dir(work_dir: str | Path) -> Path:
    """会话目录（<work_dir>/<本地级>/sessions）——**锚 `work_dir` 的单源**。

    2026-10-13 新增：此前各消费方各写 `Path(work_dir) / SESSIONS_DIR`（会话存储构造、
    会话级工具状态落点、goal 重启保护、跨工作区复制……）。表达式重复即漂移风险
    （锚写错一处 ⇒ 读写不同源），故收成函数。
    """
    return Path(work_dir) / SESSIONS_DIR


def capabilities_snapshot_path(work_dir: str | Path) -> Path:
    """能力快照文件（跨会话变更对比——skills/mcp 的快照对比单源）。"""
    return local_path(work_dir, CAPABILITIES_SNAPSHOT)


def env_cache_dir(work_dir: str | Path) -> Path:
    """环境快照持久缓存目录（<work_dir>/<本地级>/env）。"""
    return local_path(work_dir, "env")


def session_uploads_dir(work_dir: str | Path, session_id: str) -> Path:
    """会话内输入附件目录（`<sessions>/<sid>/attachments/uploads`，**单源**）。

    只服务 InputAttachment（对话输入附件）：附件是会话状态的一部分，位于
    会话目录内，随会话 copy/move/fork/delete 一起搬迁；不是通用文件管理器。
    调用方必须已校验 `session_id` 为合法路径分量。
    """
    return (sessions_dir(work_dir) / session_id / ATTACHMENTS_DIRNAME
            / UPLOADS_DIRNAME)


def memory_dir(work_dir: str | Path) -> Path:
    """项目记忆根目录（<work_dir>/<本地级>/memory：record + documents）。"""
    return local_path(work_dir, MEMORY_DIRNAME)


def memory_record_path(work_dir: str | Path) -> Path:
    """项目结构化 record 文件（<work_dir>/.deeparche/memory/memory.json）。"""
    return memory_dir(work_dir) / MEMORY_RECORD_FILENAME


def memory_docs_dir(work_dir: str | Path) -> Path:
    """项目 Markdown 文档根（<work_dir>/.deeparche/memory/documents）。"""
    return memory_dir(work_dir) / MEMORY_DOCUMENTS_DIRNAME


def memory_lock_path(work_dir: str | Path) -> Path:
    """项目 record 跨进程锁文件（<work_dir>/.deeparche/memory/memory.lock）。"""
    return memory_dir(work_dir) / MEMORY_LOCK_FILENAME


def global_memory_dir() -> Path:
    """用户级（global）记忆根：`<user_root>/.deeparche/global/memory`。

    复用 `product.orch.config.user_config_dir()` 单源（`Path.home()/.deeparche`）；
    位于工作区外，与项目 `memory_dir(work_dir)` 不重叠（即使 work_dir=HOME）。
    """
    from deeparche.product.orch.config import user_config_dir
    return user_config_dir() / "global" / MEMORY_DIRNAME


def global_memory_record_path() -> Path:
    """全局结构化 record 文件（`<user_root>/.deeparche/global/memory/memory.json`）。"""
    return global_memory_dir() / MEMORY_RECORD_FILENAME


def global_memory_docs_dir() -> Path:
    """全局 Markdown 文档根（`<user_root>/.deeparche/global/memory/documents`）。"""
    return global_memory_dir() / MEMORY_DOCUMENTS_DIRNAME


def global_memory_lock_path() -> Path:
    """全局 record 跨进程锁文件。"""
    return global_memory_dir() / MEMORY_LOCK_FILENAME


def tools_tmp_dir(work_dir: str | Path) -> Path:
    """工具超预算输出落盘目录（<work_dir>/<本地级>/tmp）。

    2026-09-13 由 shell_tmp_dir 更名（语义泛化——服务全部内置工具的
    统一落盘；路径不变——目录内文件不会被检索（.deeparche 在 skip_dirs））。
    """
    return local_path(work_dir, TMP_DIRNAME)
