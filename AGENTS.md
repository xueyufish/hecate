# AGENTS.md — Hecate

Hecate 是以 MCP 为先的企业级多租户智能体平台，支持多种模型、云端 SaaS 和自托管部署。项目使用 Python 3.12+、FastAPI 和 SQLAlchemy 2.0 异步接口。

## 开发环境与验证

用 uv 管理各 worktree 的 `.venv`。首次配置 direnv 后运行 `direnv allow`，进入仓库时 [`.envrc`](.envrc) 会自动同步并激活环境。手动配置和 hooks 迁移见[工作流指南](docs/how-to/openspec-workflow.md)。

```bash
# PowerShell、Git Bash 和 POSIX shell 均可用
uv run --no-project --python 3.12 scripts/dev.py sync
python scripts/dev.py hooks install
python scripts/dev.py doctor

# 推送前运行共享检查和受影响的测试
python scripts/dev.py check all
python scripts/dev.py test tests/test_runtime/test_pregel.py -q

# 激活 .venv 后启动基础设施、迁移数据库并运行应用
docker compose -f docker/docker-compose.yml up -d
alembic upgrade head
uvicorn hecate.main:app --reload
```

- 将示例测试路径替换为本次改动影响的目录或文件。必需检查须全部通过，完整测试和平台矩阵由 CI 运行。
- 开发时可用 `pytest --testmon` 跟踪受影响的测试，首次运行会执行完整套件。
- 先调查失败原因，再判断是否为既有问题。记录实际验证结果、跳过的检查和待完成的 CI。
- 测试约定见 [`tests/AGENTS.md`](tests/AGENTS.md)。

## 架构

Hecate 是模块化单体。`src/hecate/` 下的领域包括 `runtime/`、`tools/`、`enterprise/`、`channel/`、`studio/` 和 `ops/`。`execution/` 提供控制平面边界，`contracts/` 定义语言无关的模式。`core/` 负责基础设施和组合根，`models/` 定义数据契约。

- uv 工作区包位于 `packages/`。Pregel 内核在 [`packages/hecate-runtime`](packages/hecate-runtime/AGENTS.md)，`src/hecate/runtime/` 是兼容转发层。
- 引擎边界见 [`RuntimePort`](packages/hecate-runtime/src/hecate_runtime/ports.py)。运行时包的 AGENTS.md 规定自包含约束和扩展点。
- 参阅[设计与 ADR 索引](docs/design/README.md)和[常见陷阱](docs/gotchas.md)。

## Git 与交付

- 每个目标使用独立 worktree 和 PR。用 `./scripts/opsx-flow.sh start <name>` 创建 worktree，或用 `git worktree add -b <branch> <path> main`。分支前缀用 `feat/`、`fix/`、`docs/` 或 `chore/`。
- 写入前运行 `git rev-parse --abbrev-ref HEAD`。**禁止直接编辑、提交、amend 或推送 `main`，禁止在其上执行 `git reset --hard`。** 误改时用 `git stash push -u` 保存改动，切到新主题分支后执行 `git stash pop`。
- **提交与推送授权。** 默认允许智能体自动提交本任务的改动，普通推送本任务的主题分支到 `origin`，并创建或更新目标为 `main` 的 PR，无需逐次确认。用户要求暂停或逐次确认时，遵从用户指示。
- 强制推送（含 `--force-with-lease`）须事先取得用户明确授权。禁止推送到受保护分支。PR 由用户合入。
- 推送前先完成必要的 `git rebase origin/main` 和验证。由实现者之外的评审者批准待推送的具体 Git 树，在评审记录中注明 `git rev-parse 'HEAD^{tree}'` 的结果。
- 推送前核对任务、仓库、分支和获批的树。树发生变化时重新验证并提交评审。若推送流程可能绕过核对发布改写后的树，停止并报告阻塞原因。
- 保留所有 Git hooks，禁止用 `--no-verify` 绕过检查。pre-commit 检查 Ruff lint 和格式，commit-msg 用 Commitizen 验证提交消息，pre-push 按需 rebase 到 `origin/main` 后运行共享类型检查。
- 按逻辑拆分提交，使用 Conventional Commits 格式 `<type>(<scope>): <subject>`。类型限 `feat`、`fix`、`docs`、`refactor`、`test`、`chore`、`perf`、`build`、`ci`。主题用祈使句，最多 72 个字符，末尾无句号。关闭 issue 或 PR 时加 `Refs:` 或 `Closes:` 尾注。
- 禁止创建合并提交。禁止提交 PDF 或大型二进制文件。PR 默认用 Rebase and merge，也可用 Squash and merge。合入队列通过 `merge_group` 对照最新的 `main` 验证。

## 开发流程与 OpenSpec

- 默认直接修改代码、现有 spec 或文档。先调查不确定之处，自主处理常规实现问题，向用户确认尚未解决的关键需求、兼容性或安全决策。
- 仅在用户手动调用 OpenSpec 斜杠命令、指定相应 skill 或明确要求执行对应 CLI 命令时，按所选操作和 schema 执行。
- `propose` 只生成规划材料，`apply` 实现并验证已有任务，`sync` 更新主规范，`archive` 检查完成情况并同步差异后归档，`explore` 只读探索，除非用户另行要求记录规划。
- 只执行用户指定的操作序列及其必要子步骤。**`/opsx-apply` 由主智能体直接实施，禁止委派。**
- 归档时核对材料、任务和规范，单独报告待完成的 CI、评审和合入。定位或目录内容变化时检查 [`positioning.md`](docs/design/positioning.md)。复查并精简过时或已由工具覆盖的规则。
- 归档本身不授权推送、合入、发布或删除 worktree。详见[工作流指南](docs/how-to/openspec-workflow.md)。

## 编码与文档

- Python、TypeScript 等代码产物统一使用英文。模块、公开类和公开方法须有英文 docstring。只为不易理解的逻辑写行内注释，说明原因。
- 只使用已声明的依赖。新增 Python 包时在 `pyproject.toml` 的相应可选依赖组中声明。禁止使用 `as any`、`@ts-ignore` 或等效的类型抑制。
- 新的运行时 ABC 或 Protocol 须有第二个实现或具名消费者，并在 PR 或用户要求的 `runtime-pluggability` 提案中注明。
- 功能编号用 `X.Y.Z`，扩展时加字母后缀，禁止重新编号。
- `openspec/changes/` 下的变更材料默认用中文，保留英文业务术语、标识符、路径、环境变量和技术名称。
- `README.md` 和 `docs/**` 中禁止用具体数字或日期作描述性标记，例外见[写作指南](docs/design/writing-style.md)。

### 命名

| 类别 | 约定 |
|---|---|
| SQLAlchemy 模型 | `XxxModel` |
| Pydantic 模式 | `XxxCreateSchema`、`XxxUpdateSchema`、`XxxReadSchema` |
| 运行时与领域间的边界端口 | `XxxPort` |
| 运行时内部扩展点 | 普通名词加 `abc.ABC`，避免 `Port`、`Base`、`ABC`、`Abstract`、`I` 等名称标记 |
| 测试替身 | `StubXxx` |
| 默认实现 | `HecateXxxAdapter`，生产环境的 `RuntimePort` 由 `_ProductionRuntimePort` 实现 |
| 供应商实现 | `<Vendor>XxxAdapter` |
