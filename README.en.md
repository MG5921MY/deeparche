# DeepArche

English | [简体中文](README.md)

*English translation of the canonical Chinese [README.md](README.md).*

An educational AI Agent Harness — a **two-layer platform/product architecture** that reduces the essential responsibilities of an Agent to three primitives: **Context, Tools, Loop**, built on a minimal but complete core.

```text
Harness = Context Manager + Tool Registry + Agent Loop
Agent   = Harness + LLM
```

> **0.x developer preview**: during development, APIs, configuration, and event formats are not guaranteed to be compatible across versions.
> Official public repository: https://github.com/MG5921MY/deeparche
> License: Apache-2.0 (see `LICENSE` at the repository root)

## Versions and Releases

This repository is the official public repository for DeepArche; code, documentation, and release records are authoritative here.
Versions are represented by Git tags / GitHub Releases; this document does not pin the current version number.
PyPI release status is governed by the [PyPI project page](https://pypi.org/project/deeparche/); the installed version is determined by that page and Git tags.

## Installation

Install with pip without pinning a version (installs the latest published release):

```bash
# Product package (product facade / official CLI; pulls in the matching foundation)
pip install deeparche

# Foundation only (zero-convention harness: core / llm / orch / builtin)
pip install deeparche-platform
```

- `deeparche`: the product package (`product/*` + the official CLI / product facade); installing it brings in the matching `deeparche-platform` foundation.
- `deeparche-platform`: the zero-convention foundation (`core` / `llm` / `orch` / `builtin`) for custom harnesses, embedding, and teaching; it does not include the product layer.
- The commands intentionally omit version pins so the README does not need updating on every release; see the PyPI project page and Git tags for released versions.

## Preview

![DeepArche CLI startup preview](docs/public/assets/cli-startup.png)

## What DeepArche Is Not

- Not a competing general-purpose Agent framework (no platform competition in the LangChain / PydanticAI direction).
- Not an Agent marketplace or Agent hosting platform.
- Not a Graph / Workflow architecture; flow strategies belong to the outer orchestration of the Loop.
- Not a vector database kernel; code indexing and retrieval belong to Tools.
- Not a full WebUI product; the official presentation surface is currently the CLI, and historical presentation-layer implementations have been archived and are not shipped in release packages.

## Design Philosophy

> To know the world, give methods; to change the world, leave room.

Knowing the world provides methods to understand the environment, explore problems, and solve them.

Changing the world preserves room for autonomous exploration, chosen paths, and possibilities.

DeepArche does not aim to build an Agent whose every behavior is prescribed; it aims to build a Harness that provides the necessary capabilities, defines clear boundaries, and preserves autonomy for the Agent.

## Platform / Product Architecture

```text
Platform (zero conventions — generic Agent building blocks)
  core      Kernel: context / tools / loop / permissions / compaction / sandbox / background
    → llm   Protocols: OpenAI Compatible / OpenAI Responses / Claude adapters
    → orch  Generic orchestration: assembly / sessions / turns / recovery / subagents / event log / projection
    + builtin Generic tools: file / shell / persistent process / code map / fetch / MCP / Skills

Product (conventions — the first harness)
  product   Product orchestration (config / assembly / agents / approval / snapshots & rollback)
            → api Service contract → cli presentation / tools tool wiring / channels channel contract
```

Dependencies are unidirectional:

```text
core → llm → orch / builtin → product
```

- The **platform** reads no user directories, discovers no configuration, and carries no product conventions; all paths and policies are passed explicitly by the caller.
- The **product** injects conventions (two-level configuration, AGENTS, memory, permissions, snapshots and rollback) and is the platform's first consumer.
- The dependency direction is mechanically checked by static guards; the platform layer must never depend on the product layer.

## Capabilities

- **Three-protocol LLM support**: OpenAI Compatible / OpenAI Responses / Claude, streaming and non-streaming, with custom provider request headers.
- **Unified tool contract**: `name + description + schema + fn`; built-in file, shell, persistent process, code map, and fetch tools, plus support for MCP, Skills, and custom tools.
- **Single event timeline**: context is projected only by replaying events; presentation layers consume it read-only and never form a second content source.
- **Cache-friendly context**: the system session is assembled once, tool surface and request projection are separated, and prefix stability is preserved as much as possible.
- **Approval and security**: approval port, permission rule closure, sandbox, audit; fail-closed when approval is missing.
- **Sessions and recovery**: session persistence, recovery, checkpoints, and per-turn rollback.
- **Read-only session view**: `HarnessService.session.read(SessionRef)` returns
  `SessionReadHandle` (`read_only`) — in the same process, an open runtime reuses the observer
  attachment (`live=True`); otherwise it is durable across processes (`live=False`, a read-only
  WAL view of committed data that constructs no runtime/tools/lease and writes nothing);
  runtime-only reads return `read_only_live_unavailable`, and mutations uniformly return
  `read_only`; subagent parent/child reads are read-only by id and do not affect the writer/lease.
  For the capability matrix, cross-process limitations, and examples, see
  `code/deeparche/CONTRACT.md` and `code/deeparche/README.md`.
- **Read-only tool state access**: `HarnessService.state.list/read/watch(SessionReadHandle |
  SessionRef)` provides read-only access to tool-persisted session `.state/` (`StateRecord` /
  `StateNamespacePage` / `StateWatch`) — `list`/`watch` return metadata only, while `read` returns
  the full data; there is no write/delete, no writing to the EventLog or model context, and no
  automatic push to a UI. `watch` is provided by a process-wide shared `StateWatchHub`: one polling
  thread per process (not one per subscription), where the subscription key is the session
  `.state/` directory (`work_dir` is not the key); multiple services in the same process share it,
  multiple processes on the same `work_dir` each have their own Hub, and changes are observed only
  through the filesystem; each subscription has an independent baseline; default
  `poll_interval_s=0.5`, limits `max_subscriptions=8192` / `max_sessions=1024`;
  `[state_watch]` reads only the user-level `~/.deeparche/deeparche.toml` (a local-level section
  with the same name has no effect). `read` returns the latest value rather than a revision
  snapshot; watch coalesces intermediate writes, with no replay/cursor; `next()` blocks
  synchronously, and the single Hub thread scans sessions serially on each tick.
  The live handle's list/read/watch reuse observer/attachment/generation checks
  (closed/forged/stale fail-visible); watch is bound to the handle/ref lifecycle, and
  handle close, generation change, or session deletion/move causes a visible failure for that
  subscription and stops it (no automatic rebind; sibling subscriptions continue). SSE/multi-tab/async
  adaptation is the responsibility of the WebUI; upstream provides no channel protocol. Distinct
  from `session.state` (session runtime state / index projection).
- **Presentation and channel boundaries**: the API owns business semantics; Channels are responsible only for discovery and startup; Display is responsible for the concrete UI / transport.
- **Product facade**: the CLI and the `Agent` facade reuse the same assembly chain and turn orchestration.

For the complete capability list, module tree, and commands / tools / configuration entry points, see
**[docs/feature_tree.html](docs/feature_tree.html)** (Chinese). This file is generated by
[`code/deeparche/scripts/gen_feature_tree.py`](code/deeparche/scripts/gen_feature_tree.py); do not edit it by hand —
the generated file is authoritative.

Original long-form theory (Chinese): [Markdown](docs/理论起点/md/Agent%20框架的极简理论.md) / [self-contained HTML](docs/理论起点/html/Agent%20框架的极简理论.html).

## Quick Start from Source in 3 Minutes

```powershell
# Clone the public repository, or use the current checkout:
uv sync

# Configuration: generate deeparche.toml + permissions.toml in the effective config layer
uv run python -m deeparche.product.cli.main config init

# Set provider environment variables (examples: DEEPSEEK_API_KEY / MIMO_API_KEY)
# Full configuration reference: code/deeparche/examples/config/deeparche.example.toml

# Launch the interactive CLI
uv run python -m deeparche.product.cli.main

# Or run a single task
uv run python -m deeparche.product.cli.main --task "Analyze the current directory structure"
```

```python
# Embed in 5 lines (Agent facade — isomorphic to the CLI)
from deeparche import Agent

with Agent() as agent:
    print(agent.run("Analyze the current directory structure"))
```

> PyPI release status is governed by the [PyPI project page](https://pypi.org/project/deeparche/); you can also run from source. Package-level installation notes are in [`code/deeparche/README.md`](code/deeparche/README.md).

> **Release channels**: versions are represented by Git tags / GitHub Releases and PyPI; the PyPI project page is authoritative.
> See [`RELEASE_POLICY.md`](RELEASE_POLICY.md) for details.

## Documentation

| Document | Contents |
|---|---|
| [`docs/feature_tree.html`](docs/feature_tree.html) | **Complete capability list (generated; do not edit)**: layer dependencies, module tree, commands / tools / parameters / config keys / public API entry points |
| [`docs/public/README.md`](docs/public/README.md) | Public documentation index |
| [`docs/public/architecture.md`](docs/public/architecture.md) | Layer responsibilities, dependency direction, EventLog / Context / Tool / Loop, CLI / API / Channel / Display boundaries |
| [`docs/public/theory.md`](docs/public/theory.md) | Harness theory, context projection, tool-call state machine, turn transactions, approval, protocol adaptation, test tiers |
| [`docs/public/constraints.md`](docs/public/constraints.md) | Provider / cache / modality / request-body constraints (with observation dates and change notes) |
| [`docs/public/tradeoffs.md`](docs/public/tradeoffs.md) | Key design tradeoffs and costs |
| [`code/deeparche/ARCHITECTURE.md`](code/deeparche/ARCHITECTURE.md) | Architecture and feature implementation tree (machine-generated area + hand-written notes) |
| [`code/deeparche/CONTRACT.md`](code/deeparche/CONTRACT.md) | Public contract list (stable / experimental / internal) |
| [`docs/协议规范/README.md`](docs/协议规范/README.md) | Protocol specification and empirical reading index (to avoid misreading) |
| [`code/deeparche/examples/`](code/deeparche/examples/) | Single examples root: config examples and platform / product development examples |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Environment, tests (`--public`), code style, and commit conventions |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting channels, supported versions, and release security boundaries |
| [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) | Community code of conduct and enforcement |
| [`ACKNOWLEDGEMENTS.md`](ACKNOWLEDGEMENTS.md) | Design references and acknowledgements, protocol / platform references, and third-party dependency boundaries |
| [`docs/理论起点/`](docs/理论起点/) | Original long-form theory (Markdown / self-contained HTML) |

Note: linked documents under `docs/` are currently available in Chinese only.

## Community and Contributing

- Contributing process, environment, and tests: [CONTRIBUTING.md](CONTRIBUTING.md)
- Vulnerability reporting: [SECURITY.md](SECURITY.md) (do not disclose in public issues)
- Community code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- Design references and acknowledgements: [ACKNOWLEDGEMENTS.md](ACKNOWLEDGEMENTS.md)

## Verification

```powershell
# Full regression (test suites + check scripts; non-zero exit code on any failure)
uv run python code/deeparche/scripts/run_all_tests.py --concurrency 6
```

Test tiers, release guards, and the current baseline are governed by the runner report and `code/deeparche/README.md`.

## Development Status and License

- **Status**: 0.x developer preview; the development period follows a "zero compatibility" policy — old paths are removed directly, with no dual implementations maintained.
- **License**: Apache License 2.0, see [`LICENSE`](LICENSE).
- **Releases**: versions are represented by Git tags / GitHub Releases and PyPI; the PyPI project page is authoritative. See [`RELEASE_POLICY.md`](RELEASE_POLICY.md) for details.
