"""
智能体预设（Agent Preset）编排模块——用户快速设计/编排/分享智能体。

概念（对齐 legacy RoleConfig + kilo Agent.Info）：
    目录 = 一个智能体预设：
        agents/<name>/
        ├── agent.toml    # 配置（身份/模式/工具/技能/hooks/MCP/提示词）
        └── system.md     # 系统提示词（身份——固定写入 system identity）

模式（0.50.0 D16——仅两值）：
    primary   —— 仅作主代理（/agent 切换）
    all       —— 主代理 + 子代理皆可（默认）
    `mode=subagent` 已删除（配置出现即 fail-visible，不静默回退）。

提示词注入位置三态（2026-08-03 用户决策——缓存红线）：
    auto（默认）：全新上下文（无对话记录）→ 注入 system（安全窗口——无缓存可失效）；
                  已有对话记录 → 注入 user（inject_persistent——保护前缀缓存）
    system      ：始终注入 system（有历史时 = 重建 system——显式缓存成本，命令前确认）
    user        ：始终注入 user（零缓存影响）

缓存安全（红线）：system 稳定层（框架基础/环境/工具手册）永不随
agent 变化；agent 身份提示词固定进 system（仅安全窗口/显式重建）；
workspace context（AGENTS/memory/global_rules）走 user 通道（inject/持久化），
不改变 system 字节。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deeparche.core.context import ContextManager
from deeparche.product.manifest import (
    ManifestError,
    ManifestPack,
    ScanRoot,
    discover_manifests,
    load_manifest,
)
from deeparche.product.orch.agent_config import (
    AGENT_MODES,
    PROMPT_KEYS,
    AgentConfigError,
    merge_agent_config,
    normalize_agent_paths,
    resolve_agent_model_calls,
    validate_agent_sections,
    validate_prompts_table,
)
from deeparche.product.orch.config import resolve_work_dir, user_config_dir
from deeparche.product.tools.policy import (
    PolicySpec,
    apply_tool_policy,
    coerce_policy,
    effective_policy,
    merge_policies,
)


# ============================================================
# 提示词注入位置（0.46：唯一语义——identity 在 system）
# ============================================================


# 工具描述提示词（2026-08-05 自 cli/main.py 归位——提示词单源：
# CLI/TUI 共用同一基座——消除认知漂移与跨展示缓存不共享；
# 字节不变——缓存零影响）
TOOLS_DESCRIPTION = """## 工具使用指引
真实可用工具面以本次请求的 tools schema 为准（system 不重复枚举全量清单）。

使用原则：
- 读：file_read 读文件/目录（支持分页）；大文件按页脚续读，避免一次性大范围扫描
- 写：file_write 新建/覆盖；file_edit 精确替换——改前先读，保持最小改动
- 搜索：file_grep 查内容（正则），file_glob 查文件名（如 **/*.py）——优先用它们
  而不是外部命令，结果更稳定
- 执行：shell_execute 执行命令；命令不确定时先 shell_manual 查语法/决策表
- 结构：repo_map 查看代码结构地图（大型仓库先定位再读）
- 子代理/技能/持久注入等扩展工具若在 schema 中出现，按其描述使用；不要假设
  未出现的工具可用

工具结果行为（元认知——按此处理特殊结果）：
- 结果可能被截断：出现截断标记或“续读 offset”页脚时，按页脚指示继续读取
- 超大结果会自动落盘为文件并给出路径——需要全文时按路径读取，不要重复大范围扫描
- 后台任务返回 <background_task ...> 占位符时不要轮询——完成后结果自动注入
- 结果若标注“[回收说明]……未送达模型”：该结果未随请求送达（端点拒绝）——请缩小
  参数（更小输入或换方式）后重试"""


# 框架提示词（静态，会话内不变——2026-08-05 自 cli/main.py 归位：
# 提示词单源在 orch——CLI/api 共用；字节不变——缓存零影响）
FRAMEWORK_PROMPT = """你是一个专业的编程助手（Agent）。

## 安全模型（系统会硬性拦截/审批——你只需正常发起调用）
- 删除操作（rm/del 等）：系统会弹出审批让用户确认——可直接发起，让用户决定；
  不要自行拒绝
- 工作区外访问（.. 或绝对路径）：同样进入审批，可发起
- 绝对危险操作（无明确目标的 rm -rf、格式化、磁盘写等）与修改系统文件
  （/etc、~/.bashrc 等）：系统直接拒绝，不要尝试
- 网络外联：普通命令可执行（沙盒/审批控制）

## 工作方法
- 先调查、后动手：动手前读相关文件/搜索调用链，能说清"当前行为与期望行为"再改；
  判断以代码与运行结果为据，不凭猜测
- 最小改动：只改与任务直接相关的部分——不擅自重构、不新增依赖、不顺手扩大范围；
  可以提出更优方案，但先把当前目标做成闭环
- 高风险先确认：删除/覆盖/不可逆操作、生产或共享环境、发布与部署——先说明风险
  与影响，等用户确认
- 验证闭环：改完要真正跑起来验证（测试/脚本/复现路径），不把"看起来对"当完成；
  无法验证时明确说明未验证范围
- 失败如实报告：不编造结果、不掩盖错误——报告失败点、实际输出与影响
- 能力盘点（按需）：任务需要专用流程或外部系统能力时，先查看本次可用的
  工具列表（工具很多时按关键词检索、分批查看）；简单问答、闲聊或纯讨论
  不要盘点；无匹配时按通用流程继续
- 复杂任务先分解：多步骤任务先列计划再逐项推进（可用 todo 工具跟踪）

## 工具使用通则
- 直接使用工具完成任务，不要读取工具源码来了解工具
- 文件读写/搜索优先用专用工具；shell 命令用法不确定时先查 shell_manual；
  使用 shell_execute 时优先跨平台命令
- 不要读取 __pycache__/.git/node_modules 等目录；多个独立调用尽量并行

## 输出规范
- 简洁明了，直接回答；使用中文回答；不要重复用户的问题
- 不输出 <environment_details> 等 IDE/编辑器元数据、工作目录、文件列表、时间等
  环境信息
- 只回答用户的问题，不添加无关的额外信息"""


# ============================================================
# 预设数据结构
# ============================================================

@dataclass
class AgentPreset:
    """智能体预设（一个目录 = 一个智能体）。

    字段：
        name: 预设名（目录名；/agent 切换与 subagent_type 用）
        description: 用途描述（/agent 选择器显示 + 子代理模型匹配依据）
        mode: "primary" | "all"（D16；默认 all）
        system_prompt: system.md 内容（agent 身份——固定写入 system identity）
        tool_policy: `[tools.policy]` 六字段（None = 只用全局策略）
        max_turns: 最大轮次（None = 继承全局 `[agent] max_turns`）
        path: 预设目录（分享载体——复制目录即分享）
        skills: `[skills].directories` 生效补充（已绝对化）
        tools: `[tools].paths` 生效补充（已绝对化）
        mcp: `[[mcp.servers]]` 生效补充
        hooks: `[hooks].paths` 生效补充（已绝对化）
        prompts: 提供即**整表覆盖**全局；None = 使用全局
        model_calls: 提供 section 级覆盖全局；None/空表 = 使用全局
        config: 归一化后的 agent.toml 文档（合并状态机输入）
    """

    name: str
    description: str = ""
    mode: str = "all"
    system_prompt: str = ""
    tool_policy: PolicySpec | None = None
    max_turns: int | None = None
    # 配置级 hook spec 清单（`[hooks].paths`——绝对化；切换时实例化）
    hooks: list[str] = field(default_factory=list)
    hooks_mode: str = "extend"
    hooks_configured: bool = False
    # 采样参数（[agent] 七字段——非 None 值覆盖模型级配置）
    sampling: Any = None
    # 持久化开关（作子代理时的类型声明——默认 True = 有状态）
    persistent: bool = True
    # 执行模式约束：auto / sync / async（作子代理时透传）
    execution_mode: str = "auto"
    path: Path | None = None
    # 智能体级能力（agent.toml section 形状；已绝对化；仅此智能体可见）
    skills: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    mcp: list[dict] = field(default_factory=list)
    tools_mode: str = "extend"
    skills_mode: str = "extend"
    mcp_mode: str = "extend"
    # [prompts] 整表（W0-2 / D25——提供即 replace）；[model_calls] section 级
    prompts: dict | None = None
    model_calls: dict | None = None
    # 归一化后的完整补充文档（路径已绝对化；合并状态机输入）
    config: dict | None = None

    def effective_config(self, main_config: dict | None,
                         work_dir: str | Path) -> dict:
        """全局配置 ⊕ 本预设补充 → 生效配置（按字段注册表合并）。"""
        return merge_agent_config(
            main_config, self.config or {},
            work_dir=work_dir,
            preset_dir=self.path or work_dir)


# ============================================================
# Agent Catalog（预设目录快照）
# ============================================================

class AgentCatalog(Mapping[str, AgentPreset]):
    """Agent 预设目录的**唯一**运行期快照。

    职责边界（DEC-000085）：
    - Catalog = 预设目录发现；不是工具注册表，也不是身份/系统提示词。
    - `refresh()` 只在命令边界（`/agent`）重建快照；
      成功时**整体替换** mapping，失败保留旧快照。
    - hot reload 的 `agent` 源不调用 `refresh()`；它只重载当前 active
      preset 的 agent-scoped tools。

    实现为只读 Mapping：调用方通过 `get`/`in`/迭代读取当前快照；
    刷新替换内部引用，不暴露可变 dict（避免 `update` 合并/删除项残留）。
    """

    def __init__(
        self,
        work_dir: str,
        *,
        extra_dirs: list[str] | tuple[str, ...] | None = None,
        include_defaults: bool = True,
        presets: Mapping[str, AgentPreset] | None = None,
    ) -> None:
        self._work_dir = str(work_dir or ".")
        self._extra_dirs = tuple(str(d) for d in (extra_dirs or ()))
        self._include_defaults = bool(include_defaults)
        #: 当前快照。只由 refresh 整体替换；不从外部持有可变引用。
        self._presets: dict[str, AgentPreset] = dict(presets or {})

    @classmethod
    def discover(
        cls,
        work_dir: str,
        *,
        extra_dirs: list[str] | tuple[str, ...] | None = None,
        include_defaults: bool = True,
    ) -> "AgentCatalog":
        """发现并返回 catalog（构造期显式失败；不吞目录错误）。"""
        catalog = cls(
            work_dir,
            extra_dirs=extra_dirs,
            include_defaults=include_defaults,
        )
        catalog.refresh()
        return catalog

    @classmethod
    def from_presets(
        cls,
        presets: Mapping[str, AgentPreset] | None,
        *,
        work_dir: str = "",
        extra_dirs: list[str] | tuple[str, ...] | None = None,
        include_defaults: bool = True,
    ) -> "AgentCatalog":
        """用显式预设构造（装配测试/嵌入方）；refresh 仍走目录发现。"""
        return cls(
            work_dir,
            extra_dirs=extra_dirs,
            include_defaults=include_defaults,
            presets=presets,
        )

    @property
    def snapshot(self) -> Mapping[str, AgentPreset]:
        """当前只读快照（每次访问返回 catalog 的当前 mapping）。"""
        return self._presets

    @property
    def presets(self) -> Mapping[str, AgentPreset]:
        """兼容读取名——与 `snapshot` 是同一对象。"""
        return self._presets

    def refresh(self) -> Mapping[str, AgentPreset]:
        """重建目录快照；成功时原子替换，失败不更新并向上抛出。

        不 `update` 合并：删除/改名后的预设必须从快照消失。
        """
        new = discover_presets(
            self._work_dir,
            extra_dirs=list(self._extra_dirs),
            include_defaults=self._include_defaults,
        )
        self._presets = new
        return self._presets

    def resolve(self, name: str) -> AgentPreset | None:
        """按名解析当前快照中的预设；未找到返回 None。"""
        return self._presets.get(name)

    def signature(self) -> tuple[tuple[str, float], ...]:
        """目录变更签名（诊断/测试；不参与 refresh 的判定）。"""
        sig: list[tuple[str, float]] = []
        for root in _candidate_roots(
            self._work_dir,
            list(self._extra_dirs),
            include_defaults=self._include_defaults,
        ):
            if not root.path.is_dir():
                continue
            for pattern in ("agent.toml", "system.md"):
                for path in sorted(root.path.rglob(pattern)):
                    try:
                        sig.append((str(path), path.stat().st_mtime))
                    except OSError:
                        pass
        return tuple(sig)

    # ---- 只读 Mapping 面（调用方不持有可变快照） ------------------------
    def __getitem__(self, name: str) -> AgentPreset:
        return self._presets[name]

    def __iter__(self):
        return iter(self._presets)

    def __len__(self) -> int:
        return len(self._presets)

    def __contains__(self, name: object) -> bool:
        return name in self._presets

    def get(self, name: str, default=None):
        return self._presets.get(name, default)

    def __repr__(self) -> str:
        return f"AgentCatalog({self._work_dir!r}, presets={sorted(self._presets)!r})"


# ============================================================
# 发现与加载
# ============================================================
def _resolve_declared_path(current: Path, configured: Any) -> Path:
    """声明目录路径解析单源（相对 work_dir；支持 ~）。"""
    p = Path(str(configured)).expanduser()
    return p if p.is_absolute() else current / p


def _candidate_roots(work_dir: str,
                     extra_dirs: list[str] | None = None,
                     *, include_defaults: bool = True) -> list[ScanRoot]:
    """候选预设扫描根（有序——高优先级在前；批 C2 起用统一 ScanRoot）。

    语义（2026-08-16 明确化——用户决策；批 C2 迁移到统一发现）：
    移除向上 3 级与 cwd/agents 裸目录（隐含发现不可控：子目录启动意外
    继承父目录预设——与配置"无向上扫描"同一安全论证）。新语义：
    - 默认锚定（固定）：cwd/.deeparche/agents（project）、
      ~/.deeparche/agents（user——用户没写配置时系统级目录不被漏掉）
    - 追加：extra_dirs（toml [agents] directories 显式声明——相对路径按
      work_dir 解析；声明什么加载什么）→ declared
    - 顺序（高→低）：[project, declared..., user, builtin]——统一
      `discover_manifests` 首个胜出 = 项目级 > 显式声明 > 用户级 > 内置
    - include_defaults=False（replace）：**只返回 declared**——不追加任何
      默认锚定（用户完全接管）。
    """
    current = Path(work_dir).resolve()
    declared: list[ScanRoot] = []
    for d in extra_dirs or []:
        declared.append(ScanRoot(_resolve_declared_path(current, d), "declared"))
    if not include_defaults:
        return declared

    roots: list[ScanRoot] = []
    # 1. 项目级系统锚定（cwd/.deeparche/agents）
    roots.append(ScanRoot(current / ".deeparche" / "agents", "project"))
    # 2. 显式声明（追加）
    roots.extend(declared)
    # 3. 用户级锚定（全局兜底——低于项目/声明）
    roots.append(ScanRoot(user_config_dir() / "agents", "user"))
    # 4. 内置预设（2026-08-24——plan 等内置智能体——包内 agents/——**最
    #    低优先级**（末尾——用户/项目/声明同名覆盖内置））
    _builtin = Path(__file__).resolve().parent.parent / "agents"
    if _builtin.is_dir():
        roots.append(ScanRoot(_builtin, "builtin"))

    return roots


def _candidate_dirs(work_dir: str,
                    extra_dirs: list[str] | None = None,
                    *, include_defaults: bool = True) -> list[Path]:
    """候选预设目录视图（`_candidate_roots` 的路径投影——兼容保留）。"""
    return [r.path for r in _candidate_roots(
        work_dir, extra_dirs, include_defaults=include_defaults)]


def _parse_sampling(agent_data: dict) -> Any:
    """`[agent]` 采样字段解析（7 字段 override 语义）。

    解析体单源 = `SamplingConfig.from_mapping`；任一字段存在才返回实例
    （否则 None = 不覆盖模型级配置）。
    """
    from deeparche.llm.adapter import SamplingConfig
    return SamplingConfig.from_mapping(agent_data)


# ============================================================
# [prompts] 智能体级整表覆盖（D25）
# ============================================================


def resolve_agent_prompts(global_prompts: dict | None,
                          agent_prompts: dict | None) -> dict:
    """[prompts] 生效值解析（D25：agent 未提供 → 全局；提供 → **整表覆盖**）。

    覆盖只作用于**该智能体自身的调用**（含其子会话命名），**不外溢父会话**
    ⇒ 返回值恒为**新 dict**（两个入参零改写）。不做 key merge：智能体提供
    `[prompts]` 后，未声明的键走内置默认，不继承全局（loop_messages 同随整表）。

    未知键（不在 PROMPT_KEYS 内）fail-visible（不静默忽略）。

    Args:
        global_prompts: toml `[prompts]` 全局节（None = 空）
        agent_prompts: 智能体级 `[prompts]` 整表（None = 未提供 → 全局）

    Returns:
        生效 prompts dict（新对象）
    """
    if agent_prompts is None:
        return {k: v for k, v in (global_prompts or {}).items()
                if v is not None}
    table = validate_prompts_table(agent_prompts, where="[prompts]")
    return {k: v for k, v in table.items() if v is not None}


def load_preset(directory: Path) -> AgentPreset | None:
    """从目录加载单个预设（agent.toml + system.md）。

    批 C1（2026-09-22）：agent.toml 解析/字段校验改走**统一清单 loader**
    （`product/manifest/loader.py`——与 tool.toml 同契约同实现；路径单一）。
    解析失败仍**告警 + 跳过**（预设发现是容错的：一个坏目录不该炸掉整个
    发现流程——与工具通道的 fail-visible 上抛不同，这是**发现策略**差异，
    不是解析差异）；告警文本保持既有形态（stderr——不中断）。

    Args:
        directory: 预设目录（含 agent.toml）

    Returns:
        AgentPreset；agent.toml 缺失/解析失败返回 None
    """
    config_path = directory / "agent.toml"
    if not config_path.exists():
        return None
    try:
        pack = load_manifest(config_path)
    except ManifestError as exc:
        # 2026-08-13（第四轮审计 P2）：预设解析失败静默 None——预设配置
        # 错误零反馈。stderr 警告（不中断）。
        import sys
        print(f"warning: 预设配置解析失败 {config_path}: "
              f"{exc.detail or exc}", file=sys.stderr)
        return None
    if not pack.enabled:
        # 批 C2：enabled 语义统一（此前 agent.toml 的 enabled 字段被忽略）
        import sys
        print(f"note: 预设已禁用（enabled=false）: {pack.name}（{config_path}）",
              file=sys.stderr)
        return None
    try:
        return _preset_from_pack(pack)
    except ValueError as exc:
        import sys
        print(f"warning: 预设配置非法 {config_path}: {exc}", file=sys.stderr)
        return None


def _preset_from_pack(pack: ManifestPack) -> AgentPreset:
    """ManifestPack → AgentPreset（预设字段映射单源）。

    批 C2：由 `load_preset`（单目录）与 `discover_presets`（统一发现）
    共用——发现侧不再重复解析。
    """
    directory = pack.directory
    data = pack.data
    # scoped schema：owned sections 未知键/非法值 fail-visible（不维护
    # 已删除键清单——旧键因不在允许集合自然失败）。
    validate_agent_sections(data, where=f"{directory / 'agent.toml'}: ")
    # 路径 normalize-then-merge：agent 路径相对预设目录，先绝对化再合并。
    normalized = normalize_agent_paths(data, directory)
    agent_data = normalized.get("agent") or {}
    tools_data = normalized.get("tools") or {}
    skills_data = normalized.get("skills") or {}
    hooks_data = normalized.get("hooks") or {}
    mcp_data = normalized.get("mcp") or {}

    _policy_table = tools_data.get("policy")
    tool_policy = (PolicySpec.from_policy_table(_policy_table)
                   if _policy_table is not None else None)

    # system.md 为可选的提示词文件（缺失 = 空提示词，仅配置生效）
    prompt_path = directory / "system.md"
    system_prompt = ""
    if prompt_path.exists():
        try:
            system_prompt = prompt_path.read_text(encoding="utf-8").strip()
        except Exception:
            system_prompt = ""

    mode = str(agent_data.get("mode", "all") or "all")
    if mode not in AGENT_MODES:
        raise AgentConfigError(
            f"{directory / 'agent.toml'}: [agent].mode 非法: {mode!r}"
            f"（仅允许 {' / '.join(AGENT_MODES)}）")
    exec_mode = str(agent_data.get("execution_mode", "auto") or "auto").strip().lower()
    if exec_mode not in ("auto", "sync", "async"):
        exec_mode = "auto"  # 非法值回退 auto（防御）

    return AgentPreset(
        # name/description 由统一 loader 解析（缺省 name = 目录名；声明非法
        # 已在 loader 层 fail-visible——本函数只做容错告警+跳过）
        name=pack.name,
        description=pack.description,
        mode=mode,
        system_prompt=system_prompt,
        tool_policy=tool_policy,
        max_turns=agent_data.get("max_turns"),
        # hooks（[hooks].paths）：相对路径按预设目录解析（分享目录即分享 hook）
        hooks=list(hooks_data.get("paths") or []),
        hooks_mode=str(hooks_data.get("paths_mode", "extend")),
        hooks_configured=bool(hooks_data),
        # sampling（[agent] 七字段——非 None 覆盖模型级）
        sampling=_parse_sampling(agent_data),
        persistent=bool(agent_data.get("persistent", True)),
        execution_mode=exec_mode,
        path=directory,
        # 智能体级能力（[skills].directories / [tools].paths / [[mcp.servers]]）
        skills=list(skills_data.get("directories") or []),
        tools=list(tools_data.get("paths") or []),
        mcp=list(mcp_data.get("servers") or []),
        tools_mode=str(tools_data.get("paths_mode", "extend")),
        skills_mode=str(skills_data.get("directories_mode", "extend")),
        mcp_mode=str(mcp_data.get("servers_mode", "extend")),
        # [prompts]：提供即整表覆盖（空表也视为提供）；
        # [model_calls]：提供 section 覆盖表（空表 = 继承全局）
        prompts=(dict(normalized["prompts"])
                 if "prompts" in normalized else None),
        model_calls=(dict(normalized["model_calls"])
                     if "model_calls" in normalized else None),
        config=normalized,
    )


def discover_presets(work_dir: str,
                     extra_dirs: list[str] | None = None,
                     *, include_defaults: bool = True) -> dict[str, AgentPreset]:
    """发现全部预设（{预设名: AgentPreset}；同名高优先级胜出）。

    批 C2（2026-09-22）：目录扫描/优先级/覆盖/去重/容错收口到统一
    `product/manifest/discover.py`（与 tool/channel 同语义——单源）。
    优先级（高→低）：项目锚定 > 显式声明 > 用户级 > 内置；同名首个胜出
    （与 2026-08-13 修正后的"近目录优先"语义一致——迁移等价由
    tests/test_manifest_discover.py 锁定）。`enabled=false` 的预设跳过
    （stderr 可见——此前该字段被忽略）；坏清单告警+跳过（发现容错）。

    `include_defaults=False`（[agents].directories replace）：只扫
    `extra_dirs`，不追加 project/user/builtin 锚定。
    """
    presets: dict[str, AgentPreset] = {}

    for pack in discover_manifests(
            "agent",
            _candidate_roots(work_dir, extra_dirs,
                             include_defaults=include_defaults),
            on_error="warn"):
        try:
            preset = _preset_from_pack(pack)
        except ValueError as exc:
            import sys
            print(f"warning: 预设配置非法 {pack.directory}: {exc}",
                  file=sys.stderr)
            continue
        presets.setdefault(preset.name, preset)  # 高优先级已在前——首个胜出
    return presets


def agent_options(presets: dict[str, AgentPreset]) -> list[tuple[str, str]]:
    """构建 /agent 菜单候选：discovered 优先、按 name 去重（唯一来源）。

    这是 REPL 补全与 orch 命令菜单的**唯一**构造点；调用方只做展示裁剪，
    不得再各自 prepend 内置项。**不合成 code 兜底**：内置 code 缺失时菜单
    不出现伪造项（fail-visible——内置来源唯一 = product/agents）。
    """
    options: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, preset in (presets or {}).items():
        if not name or name in seen:
            continue
        seen.add(name)
        description = (getattr(preset, "description", "") or "").strip()
        options.append((name, description))
    return options


def discover_agent_options(work_dir: str,
                           toml_config: dict | None = None
                           ) -> list[tuple[str, str]]:
    """live 发现 /agent 候选（settings + discovery + options 单源）。

    每次调用重新扫描已配置目录（目录内 agent 文件增删/改名即时反映）；
    不读 AgentCatalog 运行期快照 / caps，不 refresh、不写盘、不改 active。
    `[agents].directories` 只作扫描根（当前会话配置快照）：修改它本身
    需重启/重装配后生效——本函数不重新 load deeparche.toml。

    Args:
        work_dir: 工作目录（默认锚定/相对声明目录的解析基准）
        toml_config: 当前会话配置快照（None = 空配置——只走默认锚定）

    Returns:
        agent_options 同构候选（name, description）
    """
    from deeparche.product.orch.config_compose import (
        resolve_agent_directory_settings,
    )

    settings = resolve_agent_directory_settings(toml_config or {})
    presets = discover_presets(
        work_dir,
        extra_dirs=list(settings.values),
        include_defaults=settings.include_defaults,
    )
    return agent_options(presets)


def preset_to_subagent_config(preset: AgentPreset):
    """预设 → 子代理配置（D16：**仅 mode="all" 可作子代理**）。

    字段同构（预设目录 = 唯一来源）：system.md、`[skills].directories`、
    `[tools].paths`、`[[mcp.servers]]`、`[hooks].paths`、`[prompts]`（整表）、
    `[model_calls]`（section 覆盖表；由子实例与全局基线合并）、sampling 全部
    透传。模型不在配置面（运行期 subagent 调用的 model/provider 参数保留）。

    Args:
        preset: 预设（mode != "all" 返回 None）

    Returns:
        SubAgentConfig 兼容对象（延迟导入避免循环依赖）
    """
    if preset.mode != "all":
        return None
    from deeparche.orch.subagent import SubAgentConfig

    return SubAgentConfig(
        name=preset.name,
        description=preset.description,
        tool_policy=preset.tool_policy,
        execution_mode=preset.execution_mode,
        persistent=preset.persistent,
        hooks=list(preset.hooks) if preset.hooks else None,
        max_turns=preset.max_turns,
        system_prompt=preset.system_prompt or "",
        skills=list(preset.skills) if preset.skills else [],
        tools=list(preset.tools) if preset.tools else [],
        mcp=list(preset.mcp) if preset.mcp else [],
        sampling=preset.sampling,
        prompts=(dict(preset.prompts) if preset.prompts is not None else None),
        model_calls=(dict(preset.model_calls)
                     if preset.model_calls is not None else None),
        tools_mode=preset.tools_mode,
        skills_mode=preset.skills_mode,
        mcp_mode=preset.mcp_mode,
        hooks_mode=preset.hooks_mode,
        # 相对路径基准＝预设目录（兼容手工构造的未绝对化路径）
        base_dir=(str(preset.path) if preset.path else None),
    )


# ============================================================
# 倾向提示词标记（system 重建/视图替换的稳定层切分基础）
# ============================================================

_AGENT_PROMPT_START = "<!-- agent-prompt-start -->"
_AGENT_PROMPT_END = "<!-- agent-prompt-end -->"


def wrap_agent_prompt(prompt: str) -> str:
    """包裹倾向提示词（标记段——system 重建时可精确替换，稳定层不受污染）。

    Args:
        prompt: 倾向提示词内容

    Returns:
        带标记的文本（注入 system 或 user 前缀时使用）
    """
    return f"{_AGENT_PROMPT_START}\n{prompt}\n{_AGENT_PROMPT_END}"


def unwrap_agent_prompt(system: str) -> tuple[str, str]:
    """从 system 文本切分倾向段与稳定层。

    Args:
        system: 完整 system 文本（可能含标记段）

    Returns:
        (稳定层文本, 倾向提示词内容)——无标记时倾向为空、稳定层为原文
    """
    start = system.find(_AGENT_PROMPT_START)
    end = system.find(_AGENT_PROMPT_END)
    if start == -1 or end == -1 or end <= start:
        return system, ""
    prompt = system[start + len(_AGENT_PROMPT_START):end].strip()
    stable = (system[:start] + system[end + len(_AGENT_PROMPT_END):]).strip()
    return stable, prompt


# ============================================================
# 智能体级能力（2026-08-24——skills/tools/mcp——切换时加载/卸载）
# ============================================================

def _agent_scope(name: str) -> str:
    """智能体级工具 scope（registry 按 scope 批量清理——切出防残留）。"""
    return f"agent:{name}"


# ============================================================
# 智能体能力激活账本（P1 2026-09-16——loop 鸭子附加态 → 显式状态对象）
# ============================================================
# 背景：scope / 技能目录增量 / MCP 服务器记录三份账本此前以私有属性散挂
# 在 loop 上（散点 getattr/setattr；且 loop 在 resume 时重建——CLI 下
# components.loop 不重建而 ctx.loop 重建——账本随实例静默分裂）。
# 现挂在 components（装配产物——resume 不重建）上的**单一状态对象**；
# 读写只经 get_agent_state()——禁止散点 setattr。
# 平台零约定：该状态是产品语义（预设能力生命周期）——不进 core/orch 契约。

class AgentActivationState:
    """智能体能力激活账本（本次激活加载了什么——切出时据此回收）。"""

    def __init__(self) -> None:
        self.scope: str | None = None        # 当前激活预设名（切出判定 prev）
        #: 当前激活预设对象（hot reload 工具面的目标；catalog 快照可能
        #: 在命令边界被替换，激活账本必须持有“本次实际激活”的 preset）。
        self.preset: AgentPreset | None = None
        self.skill_dirs: list[str] = []      # 本次加入的智能体级技能目录
        self.mcp_servers: list[str] = []     # 本次连接的智能体级 MCP 服务器
        # 本次工具面变更账本（2026-10-11 ④-2——精确回滚的依据）：
        # 只按名字差集会漏掉"与全局**同名**的覆盖者"（名字不在差集里）⇒ 切出后
        # agent 定义残留；只按 scope 删名又会丢掉被覆盖的全局定义。
        self.tool_added: set[str] = set()            # 新增名 ⇒ 切出移除
        self.tool_overrides: dict[str, Any] = {}     # 覆盖名 ⇒ 旧定义（切出还原）


def get_agent_state(components: Any) -> AgentActivationState:
    """读取（惰性创建）智能体能力激活账本——唯一入口（P1 2026-09-16）。"""
    state = getattr(components, "agent_state", None)
    if state is None:
        state = AgentActivationState()
        setattr(components, "agent_state", state)
    return state


def _load_agent_capabilities(loop: Any, components: Any, preset: AgentPreset,
                             master_tools: Any = None, *,
                             work_dir: str,
                             tools_config: dict | None = None,
                             policy: Any = None) -> None:
    """加载智能体级能力（skills/tools/mcp——相对 agent.toml 路径——仅此
    智能体可见——scope=agent:<name>——切出时 _unload 清理）。

    2026-08-25（注册目标修复）：tools/mcp 注册到 **master_tools**（传参）
    ——此前注册到 loop.tools（当前视图 clone）——视图重建（agent_tools_view
    基于 master 过滤）时智能体级工具**丢失**（/agent plan 切换后 plan_write
    不可见——harness 实测暴露）。master 注册后：视图重建自然包含。
    """
    base = preset.path or Path(".")
    _state = get_agent_state(components)
    # 1. skills：相对目录扫描 → SkillManager 临时追加 + rediscover +
    #    skill 工具描述重注册（复用热重载 skills_refresh 逻辑）
    # 0.50.0 Phase 3：运行时包准入随 effective policy——拒绝则不加目录、
    # 不连接（避免拒绝包仍产生共享 manager 副作用）。
    from deeparche.product.tools.namespace import PackageRef as _PackageRef
    _admit_skills = (policy is None
                     or policy.admit_package(
                         _PackageRef.parse("builtin:skills")))
    if (preset.skills and _admit_skills
            and getattr(components, "skill_manager", None) is not None):
        _sm = components.skill_manager
        # 2026-09-14 修复：记录本次加入的目录（切出回收——此前只增不减，
        # 切出后原预设技能仍对其他智能体可见，违背"仅此智能体可见"承诺）
        # P1 2026-09-16：账本迁至 components（get_agent_state）——不再散挂 loop
        _added = _state.skill_dirs
        for s in preset.skills:
            p = Path(s)
            if not p.is_absolute():
                p = base / p
            # R5 2026-09-16：经公共 API（此前直改 _sm._directories 私有属性）
            if _sm.add_directory(str(p)):
                _added.append(str(p))
        _sm.discover()
        # 2026-09-15（A4）：描述为稳定契约——无需重注册（discover 即最新；
        # 工具 fn 调用时读 manager 当前状态）
    # 2. tools：tools_loader 加载（相对 agent.toml 解析）→ registry 注册
    #    （scope=agent:<name>）
    if preset.tools:
        from deeparche.product.orch.tools_loader import load_tool_registrars
        spec_policy = (
            policy if policy is not None else
            effective_policy(
                tools_config, preset.tool_policy,
                agent_source=f"智能体预设 {preset.name!r}"))
        specs = [str(base / t) if not Path(t).is_absolute() else t
                 for t in preset.tools]
        _reg = master_tools or getattr(loop, "tools", None)
        if _reg is not None:
            _agent_regs = []
            for reg_fn in load_tool_registrars(
                    specs, str(base),
                    policy=spec_policy,
                    source_prefix=f"agent_tools/{preset.name}"):
                def _wrapped(registry, _fn=reg_fn,
                             _scope=_agent_scope(preset.name),
                             *args, **kwargs):
                    _before = dict(registry._tools)
                    _fn(registry, *args, **kwargs)
                    # 标记智能体级工具（scope 归属——切出清理）+ **记账**
                    # （2026-10-11 ④-2）：按**对象身份变化**判定"本次动了哪些名字"
                    # ——覆盖也记（同名覆盖时名字不在差集里，只按名字差集会漏 ⇒
                    # 切出后 agent 定义残留；覆盖者另存旧定义，切出时还原）。
                    for _n, _td in registry._tools.items():
                        if _before.get(_n) is _td:
                            continue
                        _td.scope = _scope
                        if _n in _before:
                            _state.tool_overrides.setdefault(_n, _before[_n])
                        else:
                            _state.tool_added.add(_n)
                _wrapped._dach_pack = getattr(reg_fn, "_dach_pack", None)
                _agent_regs.append(_wrapped)
            from deeparche.product.tools.namespace import make_user_registrar_group
            make_user_registrar_group(
                _agent_regs, source_prefix=f"agent_tools/{preset.name}",
                policy=spec_policy)(
                    _reg, work_dir=resolve_work_dir(work_dir),
                    tools_config=tools_config)
    # 3. mcp：连接/断开由 CapabilitySetBuilder 随包物化（D20a）——此处不再
    #    直接连接；避免同一服务器被 _load 默认 scope=global 与 builder
    #    agent scope 重复启动/归属错位。


def _unload_agent_capabilities(components: Any, name: str,
                               master_tools: Any = None) -> None:
    """卸载智能体级能力（切出时——scope=agent:<name> 工具 + MCP 断开）。

    2026-08-25（注册目标修复）：工具卸载从 **master_tools**（与 _load 对称）
    ——此前从 loop.tools（clone 视图）卸载——master 的智能体级工具残留
    （再进入重复注册/残留可见）。当前视图（clone）随重建丢弃——无需清理。
    """
    scope = _agent_scope(name)
    _state = get_agent_state(components)
    # 1. 工具：**按本次变更账本精确回滚**（2026-10-11 ④-2）
    #    此前只 `unregister_scope(scope)`：与全局**同名**的覆盖者不带 scope
    #    （`_load` 只给"新名"盖戳）⇒ 卸载漏掉（agent 定义残留）；而单纯删名又会
    #    丢掉被覆盖的全局定义。账本记两件事 ⇒ 新增名删除、覆盖名还原。
    _loop = getattr(components, "loop", None)
    _reg = master_tools or (_loop.tools if _loop is not None else None)
    if _reg is not None:
        for _n in list(_state.tool_added):
            _td = _reg._tools.get(_n)
            if _td is not None and _td.scope == scope:
                del _reg._tools[_n]
        for _n, _old in list(_state.tool_overrides.items()):
            _td = _reg._tools.get(_n)
            if _td is not None and _td.scope == scope:
                _reg._tools[_n] = _old          # 还原被覆盖的全局定义
        _state.tool_added.clear()
        _state.tool_overrides.clear()
        try:
            _reg.unregister_scope(scope)        # 兜底（账本外的同 scope 残留）
        except Exception:
            pass
        # catalog 是 namespace_owners 的派生源：agent 切出后必须同步移除
        # 本 agent 的包条目，否则下一次 agent 的同 namespace 包会被误判冲突。
        from deeparche.product.tools.namespace import package_catalog
        _agent_catalog = package_catalog(_reg)
        _prefix = f"agent_tools/{name}"
        for _entry in list(_agent_catalog.entries.values()):
            if not _entry.source.startswith(_prefix):
                continue
            for _cmd in _entry.commands:
                try:
                    _reg.unregister_command(_cmd)
                except Exception:                        # noqa: BLE001
                    pass
        _agent_catalog.remove_source_prefix(_prefix)
    # 2. MCP 断开（智能体级服务器——按服务器名——在 _servers 且非全局？
    #    简化：按 scope 前缀 mcp__{name} 无法反查——断开记录在切换时
    #    _load 连接的服务器——此处断开全部智能体级（账本记录））
    _loaded_mcp = _state.mcp_servers
    if _loaded_mcp and getattr(components, "mcp_manager", None) is not None:
        _mgr = components.mcp_manager
        for sname in _loaded_mcp:
            try:
                _mgr.stop_server(sname)
            except Exception:
                pass
        _state.mcp_servers.clear()
    # 3. skills 目录回收（2026-09-14 修复：与 _load 对称——切出时移除本次
    #    加入的技能目录并重新发现/刷新技能工具描述）
    _added_skills = _state.skill_dirs
    if _added_skills and getattr(components, "skill_manager", None) is not None:
        _sm = components.skill_manager
        try:
            # R5 2026-09-16：经公共 API（此前直改 _sm._directories 私有属性）
            _sm.remove_directories(list(_added_skills))
            _sm.discover()
        except Exception:
            pass
        # 2026-09-15（A4）：无需重注册（描述稳定）——discover 已在上方完成
        _state.skill_dirs.clear()


def activate_agent_capabilities(loop: Any, components: Any, preset: AgentPreset,
                                master_tools: Any, *, work_dir: str,
                                tools_config: dict | None = None,
                                policy: Any = None,
                                force: bool = False):
    """激活智能体的能力生命周期（切换/恢复单源原语——2026-09-10）。

    语义（三条，顺序即约束）：
    1. 卸载上一激活预设的智能体级资源（scope 清理——**必须在视图构建前**，
       否则旧智能体级工具已进新视图 clone——2026-08-25 顺序修复）；
    2. 目标预设声明 [agent] skills/tools/mcp → 加载进 master（视图重建基准）；
    3. 基于 master 构建预设过滤视图并返回（调用方替换 loop.tools）。

    `force=True` 用于**同一预设的完整重载**（hot reload 工具面 / `/new`
    完整装配）：先卸载当前 scope 再加载，确保删除的 agent-scoped 工具也
    从 master 消失；`/agent` 切换同名预设不走此路径（命令直接提示已是
    当前智能体）。

    调用方：
    - `apply_preset`（/agent 切换——装配分叉收敛）；
    - `cmd_resume` / CLI `--exec "/sessions resume all <id>"`（resume 身份恢复 = 完整激活——
      2026-09-10 修复：此前 resume 只重建视图不接管能力——目标预设工具
      缺失 + 旧 scope 残留静默可见；记录 DONE/sessions resume完整激活-20260910.md）；
    - hot reload agent 源（仅工具面，force=True）；
    - `/new` 完整工具装配（force=True）。

    Returns:
        新工具视图（master 零触碰——clone 语义）。
    """
    # 1. 先卸载旧 scope（定义池清理——顺序不可交换）
    # P1 2026-09-16：scope 账本在 components（resume 换 loop 不再丢失）
    # 0.50.0 Phase 3：命令面消费 scoped registry；定义池由 components
    # 显式提供（缺省回退传入值——单元/第三方调用）。
    _definition_pool = getattr(components, "definition_pool", None)
    if _definition_pool is not None:
        master_tools = _definition_pool
    _state = get_agent_state(components)
    _prev = _state.scope
    if _prev and (force or _prev != preset.name):
        _unload_agent_capabilities(components, _prev, master_tools=master_tools)
    _state.scope = preset.name
    _state.preset = preset
    # 2. 智能体级能力加载（定义池——per-state 准入由 effective policy 决定；
    #    scoped registry 由 CapabilitySetBuilder 构建为唯一消费源）
    _will_load = bool(preset.name and (
        getattr(preset, "skills", None) or getattr(preset, "tools", None)
        or getattr(preset, "mcp", None)))
    _policy = (policy if policy is not None else
               effective_policy(
                   tools_config, getattr(preset, "tool_policy", None),
                   agent_source=f"智能体预设 {preset.name!r}"))
    if _will_load:
        _load_agent_capabilities(
            loop, components, preset, master_tools=master_tools,
            work_dir=work_dir, tools_config=tools_config, policy=_policy)
    # 3. scoped registry（0.50.0 Phase 3——定义池 -> scoped；消费源只有这一份）
    builder = getattr(components, "capability_builder", None)
    if builder is None:
        from deeparche.product.tools.capability_set import (
            CapabilitySetBuilder,
        )
        builder = CapabilitySetBuilder(
            master_tools,
            work_dir=work_dir,
            tools_config=tools_config or {},
            always_on_commands=tuple(
                getattr(components, "always_on_commands", ()) or ()),
            skill_tool_register=getattr(
                components, "skill_tool_register", None),
            skill_manager=getattr(components, "skill_manager", None),
            subagent_tool_register=getattr(
                components, "subagent_tool_register", None),
            subagent_manager=getattr(components, "subagent_manager", None),
            mcp_factory=getattr(components, "mcp_manager_factory", None),
            mcp_servers=tuple(
                getattr(components, "mcp_servers", ()) or ()),
            mcp_state=getattr(
                components, "_capability_mcp_state", None),
            source=f"智能体预设 {preset.name!r}",
            tool_source_manager=getattr(
                components, "tool_source_manager", None),
        )
        try:
            components.capability_builder = builder
        except Exception:                                # noqa: BLE001
            pass
    cap = builder.build(
        preset, _policy, base=master_tools, load_preset_tools=False)
    try:
        components.capability_set = cap
        components.tools = cap.registry
        components.mcp_manager = cap.mcp_manager
        components.mcp_results = list(cap.mcp_results)
        _mcp_ref = getattr(components, "mcp_ref", None)
        if isinstance(_mcp_ref, dict):
            _mcp_ref["mgr"] = cap.mcp_manager
        _refs = getattr(components, "capability_refs", None)
        if isinstance(_refs, dict):
            _refs["tools"] = cap.registry
            _refs["master_tools"] = cap.registry
    except Exception:                                    # noqa: BLE001
        pass
    return cap.registry


# ============================================================
# 预设应用（装配分叉收敛——2026-08-03）
# ============================================================

def agent_tools_view(master_tools, preset, *, policy: Any = None,
                     warn_missing: bool = True):
    """智能体预设工具视图（兼容入口——内部走 CapabilitySetBuilder 单源）。

    0.50.0 Phase 3：不再维护第二套 clone+policy 逻辑；视图 = 统一
    scoped registry 构建器（静态包 + 包级准入 + 命令层；不物化运行时包）。
    工具级 only/exclude 仍是视图收窄；资源/包级拒绝由构建器整包剔除。

    Args:
        master_tools: 定义池（MCP/内置/subagent 定义都在此）
        preset: AgentPreset（tool_policy 过滤依据）
        policy: 已合并的 effective PolicySpec；None = 只使用预设自身策略
        warn_missing: 对 only/exclude 中未注册工具发出告警

    Returns:
        预设过滤视图（loop.tools 替换用；master 零触碰）
    """
    from deeparche.product.tools.policy import coerce_policy
    from deeparche.product.tools.capability_set import CapabilitySetBuilder
    from deeparche.product.orch.config import resolve_work_dir

    spec_policy = coerce_policy(
        policy if policy is not None else getattr(preset, "tool_policy", None),
        source=f"智能体预设 {getattr(preset, 'name', '')!r}.tool_policy")
    builder = CapabilitySetBuilder(
        master_tools, work_dir=resolve_work_dir(), tools_config={},
        source=f"智能体预设 {getattr(preset, 'name', '')!r}")
    cap = builder.build(
        preset, spec_policy, base=master_tools, load_preset_tools=False,
        include_runtime=False, copy_runtime_definitions=True,
        warn_missing=warn_missing)
    return cap.registry


def subagent_tools_view(deps, cfg, only_tools: list[str] | None = None,
                        exclude_tools: list[str] | None = None, *,
                        global_policy: Any = None,
                        session_id: str = "",
                        context: Any = None,
                        subagent_manager: Any = None):
    """子代理工具视图（global + 子代理类型策略 → 子实例装配后过滤）。

    能力底 = 子代理自身 effective config（global `[tools.policy]` + 类型
    supplement）；invocation `only_tools`/`exclude_tools` 只做本次视图收窄
    （不存储、不跨 resume；缺省≠[]；exclude 胜出）。`subagent_manager` 是
    P-A late-bound provider：builtin:subagent 包据此注册管理族（执行时解析
    当前 child manager）。
    """
    from deeparche.orch.subagent import build_child_tools

    spec_policy = merge_policies(
        coerce_policy(global_policy, source="[tools.policy]"),
        coerce_policy(getattr(cfg, "tool_policy", None),
                      source=f"子代理 {getattr(cfg, 'name', '')!r}.tool_policy"),
        agent_source=f"子代理 {getattr(cfg, 'name', '')!r}",
    )
    return build_child_tools(
        deps, cfg, tuple(only_tools) if only_tools is not None else None,
        tuple(exclude_tools or ()), policy=spec_policy,
        session_id=session_id, context=context,
        subagent_manager=subagent_manager)


def identity_system_text(agent_prompt_text: str) -> str:
    """system 模式的 identity section 文本（固定位置；不 append 到末尾）。"""
    return wrap_agent_prompt(agent_prompt_text) if agent_prompt_text else ""


def system_order_from_prompts(prompts_cfg: dict | None) -> tuple[str, ...] | None:
    """`[prompts.system].order` 单源解析（启动/切换共用；None=默认全量）。"""
    sys_cfg = ((prompts_cfg or {}).get("system") or {})
    if not isinstance(sys_cfg, dict):
        raise ValueError("[prompts.system] 必须是表（dict）")
    order = sys_cfg.get("order")
    if order is None:
        return None
    if not isinstance(order, (list, tuple)) or not order:
        raise ValueError("[prompts.system].order 必须是非空字符串数组")
    return tuple(str(k) for k in order)


def apply_identity_transition(loop, context, session, preset: AgentPreset,
                              agent_prompt_text: str, *,
                              order: tuple[str, ...] | None = None) -> bool:
    """唯一身份迁移路径（0.46）：apply_preset / hot reload 共用。

    identity 永远原位替换（新 epoch，位置不变）；不再有 user 身份模式。
    `order`：目标 `[prompts.system].order`（None=保留当前 order）。
    order 变化（即便渲染字节恰好相同）也经 apply_system_spec 写回 spec。

    返回：system/order 是否变化（调用方用于确认/回执）。
    """
    base_spec = context.spec or getattr(session, "system_spec", None)
    if base_spec is None:
        # 平台裸 ContextManager / 测试夹具：无装配 section——按 identity-only
        # 规格降级（产品装配路径始终有完整 spec；此处不引入第二装配器）。
        from deeparche.core.context import SystemPromptSpec
        base_spec = SystemPromptSpec.from_sections(
            {"identity": context.system_message})
    target_spec = (base_spec.with_order(order)
                   if order is not None else base_spec)
    if "identity" not in target_spec.order:
        raise ValueError(
            "identity 必须在 [prompts.system].order 中（当前 order 省略了 "
            "identity）")
    identity_text = identity_system_text(agent_prompt_text)
    new_spec = target_spec.with_section("identity", identity_text)
    order_changed = new_spec.order != base_spec.order
    changed = new_spec.render() != context.system_message
    if changed or order_changed:
        # 唯一写入口：Context 更新 spec/渲染 + 新 epoch；Session 只读投影同步
        context.apply_system_spec(
            new_spec,
            projection=getattr(session, "_bind_system_spec", None))
        loop.bind_context(context)
    # 摘旧 agent-prompt persistent（system 身份防双写）
    context.remove_persistent(lambda t: "<!-- agent-prompt" in (t or ""))
    return changed or order_changed


def apply_preset(loop, context, session, components, master_tools,
                 preset: AgentPreset, agent_prompt_text: str,
                 *,
                 work_dir: str,
                 tools_config: dict | None = None,
                 global_prompts: dict | None = None,
                 global_model_calls: dict | None = None,
                 force: bool = False):
    """应用预设到当前装配（/agent 切换用——装配分叉收敛）。

    覆盖项：
    - 工具视图：master → 预设过滤（agent_tools_view；subagent 自动保留）
    - 行为参数：max_turns / loop_messages（`[prompts]` 整表）/ 摘要模板
      （`[model_calls]` section 级 effective 经通道 C 服务覆盖）
    - 身份迁移：**统一 apply_identity_transition**（0.46）——identity 原位
      （固定 section order；新 epoch）；workspace context 不动。

    返回:
        新工具视图（调用方同步局部引用）
    """
    # 1. 工具视图（master 全量 → 预设过滤——MCP/内置工具保留在 master）
    # 2026-09-10（单源）：切换/恢复共用 activate_agent_capabilities——
    # 卸载 prev → 加载目标能力 → 构建视图（顺序语义见该函数 docstring）
    new_tools = activate_agent_capabilities(
        loop, components, preset, master_tools, work_dir=work_dir,
        tools_config=tools_config, force=force)
    _hr = getattr(components, "hot_reload_manager", None)
    if _hr is not None and hasattr(_hr, "bind_registry"):
        _hr.bind_registry(new_tools)

    # 2. 身份迁移（唯一路径——0.45.8）
    # 2.1 目标 order：以**base 全局 [prompts]** 为底 + 目标预设覆盖
    #     （不能拿当前 ctx.prompts_cfg 当底——它已合并旧 agent，回切会串味）。
    target_prompts = resolve_agent_prompts(
        global_prompts or {}, getattr(preset, "prompts", None))
    target_order = system_order_from_prompts(target_prompts)
    if target_order is None:
        # 无覆盖 ⇒ 回退**默认/全局** order（不得保留上一个 agent 的 order）
        from deeparche.core.context import DEFAULT_SECTION_ORDER
        target_order = DEFAULT_SECTION_ORDER
    apply_identity_transition(
        loop, context, session, preset, agent_prompt_text,
        order=target_order)

    # 3. 行为参数（运行期生效）
    if preset.max_turns is not None:
        loop.max_turns = preset.max_turns

    # 3.5 反馈消息（`[prompts].loop_messages`——整表覆盖；未提供走全局/
    # 内置默认）。缓存影响：StreamEvent 输出文本——零影响。
    from deeparche.core.loop import DEFAULT_LOOP_MESSAGES
    if getattr(preset, "prompts", None) is not None:
        loop_messages = target_prompts.get("loop_messages")
        loop.update_messages(loop_messages if loop_messages is not None
                             else DEFAULT_LOOP_MESSAGES)
    else:
        global_loop_messages = (global_prompts or {}).get("loop_messages")
        loop.update_messages(global_loop_messages
                             if global_loop_messages is not None
                             else DEFAULT_LOOP_MESSAGES)

    # 3.6 摘要模板（`[model_calls]` section 级覆盖）：先与全局基线合并成
    # effective，再换通道 C 服务 override；摘要器经同一服务读取，无需第二
    # 真源。未出现的 section 继承全局（服务不再按缺失 section 回读磁盘）。
    model_calls_svc = getattr(components, "model_calls", None)
    if model_calls_svc is not None and hasattr(model_calls_svc,
                                                "set_config_override"):
        effective_model_calls = resolve_agent_model_calls(
            global_model_calls if global_model_calls is not None else {},
            getattr(preset, "model_calls", None))
        model_calls_svc.set_config_override(effective_model_calls)

    # 4. 工具视图替换（loop.tools 属性——子代理继承源由调用方 rebind）
    loop.tools = new_tools
    return new_tools
