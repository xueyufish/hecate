# M2-T1d · 受管 Runner 接入 Deep Agents 迁移记录

## 对话化环境

- Python 3.12，使用仓库锁定的 Deep Agents SDK 与 LangGraph 版本；真实 SDK 与真实 Runner 执行链在同一个 pytest 进程内驱动，脚本化 loopback HTTP 模型端点（`_ScriptedModelServer`）按轮次返回结构化 `tool_calls` 与最终文本。
- 新增 Deep Agents 用例经过 Runner 的业务派发出口（`ExecutionEngine._dispatch_tool`），由进程内 `_BusinessApi` 记录调用次数。SC01–SC06 在独立 Runner 进程中使用 HTTP 业务服务，覆盖既有执行路径。
- 持久化使用隔离 SQLite 文件数据库；真实 PostgreSQL、S3/MinIO 与私有化模型端点的验证保留为生产验收门禁（见文末）。

## Runner 装配方式

- `packages/hecate-runner/src/hecate_runner/deepagents.py` 是每个 Run 的适配器装配点：受管模型回调、授权工具桥、执行限制、压缩配置、检查点存储、受控动作网关、派发租约与 Offload 存储全部来自可信 Runner Profile、签名制品和持久任务记录。
- 装配只依赖共享工作区包（`hecate-deepagents`、`hecate-runtime`、`hecate-durable`、`hecate-governance`）与 Runner 自身模块；`hecate` 平台应用包对 Runner 不可见，独立安装 CI 门禁继续以 `find_spec("hecate") is None` 断言。
- Harness 选择由可信 Profile 控制（`runner.json` 的 `harness: "deepagents"`，要求 `controller_loop: true`）：普通执行请求不得自行选择 Harness 或覆盖安全配置；固定流程（`_run_fixed_plan`）与既有 Controller 路径保持独立可用。

## 依赖边界与独立安装

- `hecate-runner` 的 `pyproject.toml` 声明 `hecate-deepagents` 工作区来源，`uv.lock` 仅增加该依赖边（无无关升级）。
- `tests/scenarios/tools/runner_harness.py` 的 wheel 构建清单扩展为五个工作区包（runtime、governance、durable、deepagents、runner），清洁 venv 从仓库外以 `python -I` 验证 `hecate_deepagents` 与 `deepagents` 可导入、平台 `hecate` 不可导入（SC01、CI 离线门禁）。

## Profile 配置及历史配置兼容

- 新增可选 `deepagents` 配置块（system prompt、模型调用上限、递归上限、超时、thread files、压缩、Offload 阈值与目录），由 `load_deepagents_config` 校验；缺省值与适配器默认一致。
- 固定流程和 Controller 沿用原执行定义摘要。Deep Agents 使用独立的执行定义，旧任务在切换入口后会进入待对账。Run 级 `HarnessBinding` 包含执行定义摘要，覆盖制品、模型端点和工具参数 Schema，并冻结 SDK/adapter 版本、工具集、执行限制和压缩配置。

## 签名制品及版本兼容

- 每个深代理 Run 的绑定摘要记录在 `SqlHarnessRunRecordStore`（幂等键 + 工作区租户范围）。恢复时重算绑定并比对：一致按原线程续办；漂移以 `harness_binding_conflict` 类别收敛到 `reconciliation_required`，明确阻断并提供诊断，绝不静默换装。
- 既有签名制品验证、信任策略和撤销复检不变：模型调用与工具派发前的信任复验沿用 Runner 现有信任链；撤销阻断新增模型请求与受保护动作。

## 持久化 Run 与推理线程绑定

- 推理线程引用为 `runner-deepagents:{issuer_domain}:{run_id}`：同 Run 恢复（崩溃、唤醒续办）以 `resume=True` 从检查点链续开原线程，初始消息与历史工具结果不重放。
- Runner 在进入推理时按当前 Run 读取已有修订，跳过检查点链中已有标记的修订，并为同批各条修订写入自己的消息 ID。测试覆盖同一次恢复读取多条修订，以及后继 Run 收到自己的补件。

## 本地与受管唤醒差异

- 本地自主唤醒（server wake）按既有契约保留原 Run 关联；受管唤醒经 `apply_wake` 默认创建后继 Run。
- 后继 Run 开启全新推理线程，同时其网关以 `adopt_original_run` 认领原 Run 的未决动作：按持久引用（工具 + 参数摘要）匹配、全量校验（任务归属、租户、原执行 id、当前租约）后以原稳定身份派发（`SqlAdoptedActionLedgerHook`），账本对同一逻辑动作只保留一个身份。

## 动作账本与后继 Run 接管

- 同轮工具提案先整批提交（`SqlAcceptedDecisionStore`，决策行带 `surface="deepagents"`）再允许第一个外部副作用；派发走 `AcceptedActionStep` + 带租约的动作账本钩子（resolve → claim → 业务派发 → 回执）。
- 同轮的重复工具调用具有独立动作身份。当前批次匹配依赖内容和批内序次，跨轮相同内容与重放的区分、再生成调用的引用映射仍待修复和验证。
- 审批前零派发：审批等待在决策提交后暂停（`HarnessPauseRequested`），等待记录携带已提交动作的真实参数，唤醒授予一次性派发；审批判定经持久审批账本记录并按原执行 id 消费。

## 离线安装和私有化部署操作

- 评审时在 Windows 用独立的 `UV_CACHE_DIR` 预热，随后用新的 `UV_PROJECT_ENVIRONMENT` 执行 `uv sync --locked --package hecate-runner --no-dev --no-editable --offline`。在仓库外实测可运行 `hecate-runner --help`，可导入 `hecate_deepagents` 与 `deepagents`，且环境无平台 `hecate` 包。操作系统级断网验证由 Linux CI 执行。
- Runner 进程从仓库目录外启动（SC01/SC02）；`hecate-runner-release install/list/pack` 的制品部署流程未变更。

## 模型 Endpoint 和数据驻留验证

- 主推理与上下文压缩全部经同一受管模型回调：信任复验 → 预算预留 → 端点调用（完整结构化事件，含 `finish_reason` 与 usage）→ 实际或估算结算；中断请求结算 UNKNOWN 并保留对账，预算耗尽阻断新增请求。
- 凭据仅经环境变量解析（`model_auth_env`），不进入持久任务输入、LangGraph 检查点、证据日志、Offload 内容或回传事件；大结果 Offload 写入 Runner 本地数据边界内的受控目录，引用带摘要与来源标记。
- 私有化模型 Endpoint 的真实可达性、多轮工具往返与数据驻留留待授权环境验证（生产门禁）。

## 故障注入实验及实际结果

| 场景 | 证据 |
| --- | --- |
| 自主选择与真实 SDK | `test_deepagents_harness.py::test_deepagents_selects_tools_from_model_answer_and_finishes`：模型结构化选择驱动业务派发；反向断言 `AgentController` 从未构造 |
| 同轮多动作身份独立 | `test_deepagents_multi_tool_calls_have_distinct_identities`：相同与不同参数的两种情况均验证独立动作身份，业务出口各收到一次调用 |
| 跨轮同参动作与连续后继 | `test_deepagents_cross_turn_same_args_dispatch_each_once` 验证独立轮次各派发一次，`test_deepagents_consecutive_successors_recover_each_runs_actions` 在进程内重装验证两个连续后继 Run 各自接管并结算原动作 |
| 审批挂起零派发、唤醒一次派发 | `test_deepagents_approval_parks_with_zero_effect_and_wake_dispatches_once`：批准前业务实收 0 次；唤醒后恰好 1 次，线程按原检查点续办 |
| 后继 Run 接管原动作 | `test_deepagents_successor_run_adopts_original_action`：新 Run 链接下原执行 id 结算 `succeeded`，业务仅一次派发 |
| 绑定漂移阻断 | `test_deepagents_binding_drift_blocks_resume`：篡改绑定摘要后恢复收敛 `reconciliation_required`，类别 `harness_binding_conflict`，零业务派发 |
| 预算治理 | `test_deepagents_budget_gate_blocks_model_request`：预算耗尽时模型请求为 0、业务派发为 0、预留未消费 |
| 取消传播 | `test_deepagents_user_cancel_stops_reasoning_and_dispatch`：推理中取消收敛 `cancelled`，业务派发停在已发生的第一次；适配器错误门对 `CancelRequestedError` 放行（共享修复），RunHandle 由取消观察者驱动 |
| 后继 Run 接管后可提交新动作 | `test_deepagents_successor_completes_new_actions_after_adoption`：接管完成后同一线程的新提案以自身持久身份提交并派发 |
| 输入补件按序一次 | `test_deepagents_supplements_delivered_in_order_once_across_restarts` 验证原线程按序收到两条修订，后继线程收到自己的修订，推理期间新到且未投递的修订在终态前写入持久事件 |
| 输入请求暂停与续办 | 网关对 `input_required` 结果在决策提交后暂停；唤醒已消费的同动作回放不再暂停（补件按序测试覆盖完整链路） |
| 派发租约续租 | `test_deepagents_lease_renewal_keeps_long_runs_alive`：0.5 秒短 TTL 下多轮运行靠模型调用/派发/证据边界的续租完成 |
| 失租旧进程终止 | `test_deepagents_lost_lease_stops_the_superseded_worker`：租约被接管后旧进程在下一个围栏边界被拒，保留 `fencing token stale` 对账诊断，零新增派发 |
| 签名制品身份绑定 | `test_deepagents_artifact_identity_rules`：`agent-deep-agents/1` 制品只服务 Deep Agents 绑定，controller 制品拒绝 Deep Agents 绑定，异版本直接拒绝 |
| Offload 读取接口的进程内验证 | `test_deepagents_offload_reference_lifecycle`在进程内重装引擎后直接调用读取接口，校验数据域与摘要。外部数据域、失物和坏摘要均被拒绝，外置失败时业务动作仍恰好一次 |
| Offload 恢复推理 | `test_deepagents_offload_read_via_reasoning_tool` 保留原 Run 关联并重装引擎。授权读取只将带来源和非可信标记的摘要校验预览送入模型，业务写入一次 |
| 真实子进程审批恢复 | `test_sc07_deepagents_restart.py` 在独立 Runner 硬杀重启后以实际签发的审批续办，业务端恰好收到一次写入，HTTP 读取返回最终答复 |
| 决策检查点缺口与业务回执丢失 | SC07 保留已提交的决策并将测试数据库中的检查点退回模型提案写入前，重启后进入待对账且零派发。业务端写入后断开 HTTP 连接时，Runner 进入待对账，硬杀重启后业务端实收仍为一次 |
| 受管连续后继与故障恢复 | SC08 通过平台 HTTP 和独立安装的 Runner 验证连续两次关联确认先于执行。两个原动作各结算一次。第二次唤醒前硬杀并重启 Runner，丢失命令和终态证据回执后原任务仍成功，平台对重发的同批证据返回全量重复确认 |
| 受管运行中补件 | SC08 在最后一次模型请求未结束时通过平台提交补件。现有平台契约明确拒绝运行中的受管即时补件，拒绝命令回执保存在原任务，模型未收到内容。等待态续办与检查点去重由补件用例验证 |
| 交付验收失败终态一致 | `test_deepagents_acceptance_failure_has_a_consistent_result`：结果与持久 journal 同为 `failed` |

## 未验证项目及影响

- 决策集合与检查点无法匹配时保留待对账状态。模型消息 ID 参与最新决策的恢复校验，历史决策沿用工具调用 ID 校验。
- 受管运行中即时补件依赖后续平台契约支持。SC08 验证了当前契约下的持久拒绝。Offload 推理读取的撤权、失物及坏摘要由直接授权入口用例覆盖。
- 真实 PostgreSQL（`HECATE_STEP6_POSTGRES_URL`、`HECATE_REVIEW_POSTGRES_URL`、`DURABLE_TEST_POSTGRES_URL` 均未配置）：SQL 检查点/运行记录/账本在 SQLite 上验证，PostgreSQL 方言迁移与并发保留待验；复现步骤为配置测试库后运行 `packages/hecate-runner/tests/` 与 `packages/hecate-durable/tests/`。
- 隔离 PostgreSQL/S3/MinIO 故障注入、真实私有模型端点、数据驻留与操作系统级断网：保留为生产验收门禁。
- 端云联合验证（T1c + T1d 基线联调）：按任务书第九章在包含双方变更的基线上执行。

## 对 T1e、T1f 的后续依赖

- T1e 的五维对照评测可直接以 `harness: "deepagents"` 的 Runner Profile 运行真实业务任务。
- T1f 退役自研控制器时，Runner 侧的 `harness` 选择已是独立开关；Controller 路径与 Deep Agents 路径并存，未提前删除任何控制器代码。

## 联合缺陷修复与回归验证（P1-1 / P1-2 / P2-1）

### 缺陷根因与修复

- **P1-1 · Runner 任务级执行限制映射与累计守恒**（`packages/hecate-runner/src/hecate_runner/deepagents.py`、`packages/hecate-runner/src/hecate_runner/engine.py`）：
  - 原 `assemble_adapter()` 仅读取 Profile 级 `DeepAgentsHostConfig`，忽略了任务输入中的 `controller.max_turns` 与 `controller.deadline`，且每次重入都会重建 `_RunModelRecorder`，导致过期 Deadline 放行、超额模型调用以及恢复/后继 Run 重置计数。
  - 修复后：新增 `resolve_task_limits()`，将 `controller.max_turns` 与 Profile 上限取最小值（保持 Profile 限制天花板），将 `controller.deadline` 解析为绝对 UTC 时刻并原样冻结进运行绑定（`model_config["controller_deadline"]` 与 `input_refs`），避免恢复时产生绑定漂移；启动前、模型调用前、工具策略前及并发 Deadline 观察者均强制拦截超时并输出 `controller_deadline` 分类；模型调用前将任务级累计调用数持久化至 `task_state.extra["harness_model_calls"]`（受派发租约围栏保护），防止审批等待、补件、重启或后继 Run 重置上限。
  - 针对 Deep Agents 尚未实现的 `controller.no_progress` 与 `controller.continuation`，在 `harness == "deepagents"` 的准入校验（`validate_run_input`）与执行入口（`_run_deepagents`）均采取显式失败拒绝，同时完整保留 `harness == "controller"` 路径的既有行为。
- **P1-2 · Runner 恢复 Harness 指令组合与边界**（`packages/hecate-runner/src/hecate_runner/deepagents.py`、`packages/hecate-runner/src/hecate_runner/engine.py`）：
  - 原 `assemble_adapter()` 与 `run_messages()` 忽略了任务声明的 `harness.sections` 与 `output_schema`。
  - 修复后：新增 `compose_runner_harness()`，复用 `HarnessDeclaration`、`HarnessSection` 与 `HarnessSpec.compose_messages()`，保持 Profile 可信 `system_prompt` 优先于声明的 `persona` / `instructions` / `skills` / `memory` / `output_schema`，普通任务输入严格停留在 `user` 角色；将组合后的 `system_prompt` 及 `harness_version`/`harness_digest` 纳入持久配置绑定与恢复校验，重启恢复时仅从检查点续跑而不遗漏或重复注入声明内容。
- **P2-1 · Runner 取消传播与测试稳定性**（`packages/hecate-runner/src/hecate_runner/engine.py`、`packages/hecate-deepagents/src/hecate_deepagents/adapter.py`、`packages/hecate-runner/tests/test_deepagents_harness.py`）：
  - 原取消观察者以固定轮询唤醒，且测试在未确认第二轮模型请求进入服务器前即解除门控，同时 `DeepAgentsAdapter._execute` 未在 `_drive` 之前捕获 `asyncio.CancelledError`。
  - 修复后：`RunState.cancel_event` 在 `request_cancel()` 时即时唤醒取消观察者；`DeepAgentsAdapter._execute` 捕获 `asyncio.CancelledError` 并统一收口为 `CANCELLED`；测试通过 `second_turn_entered` 事件确定性等待模型调用进入在途窗口后再发起取消，并校验终态、持久任务状态、Harness 运行记录与取消命令回执一致，移除 `xfail` 标记并通过连续重复执行验证。
- **复评补充修复 · 写入途中中断对账与审批重启租约竞态**（`packages/hecate-runner/src/hecate_runner/engine.py`、`packages/hecate-runner/tests/test_deepagents_harness.py`）：
  - **在途外部写入中断对账**：`_run_deepagents` 现对所有非暂停终态统一核查当前 Run 及接管原 Run 的动作账本（`_has_unsettled_dispatched_actions`）；一旦存在已声明但结果未知或待对账的外部动作，即使由 Deadline 到期或用户取消触发中断，也统一收敛到 `reconciliation_required`（`needs_reconciliation=True`）并保留原动作身份与对账证据，避免任务终态与动作账本不一致。
  - **审批等待重启租约竞态与并发接管资格校验**：`_persist_wait` 在对外发布 `waiting_approval`/`waiting_input` 状态前立即释放派发租约，消除停靠与释放之间的硬杀窗口；`_run_deepagents` 先经 `_acquire_dispatch_lease` 获取有效派发租约，并在获租后重新读取权威 Task 状态、Run 关联与持久任务输入进行完整资格校验：未消费的 `WAITING_APPROVAL`/`WAITING_INPUT` 等待保持原状态及原令牌不变，已被后继 Run 取代的旧 Worker 安全退出且不干扰后继 Run，已被竞争 Worker 收敛至终态的任务同步将待处理取消命令收敛为 `APPLIED`/`REJECTED`，竞争租约超时不覆盖其他 Worker 状态且保留安全重试恢复能力；取消意图经 `request_cancel` 持久化并在获租后通过 `pending_cancel_commands` 消费，已过期 Deadline 在获租后直接持久化 `FAILED` 终态与运行记录。

### 回归验证与生产验收待办

- 新增回归测试（`packages/hecate-runner/tests/test_deepagents_harness.py`）：覆盖过期 Deadline 零调用阻断与持久失败终态、`controller.max_turns` 与 Profile 上限裁切、审批唤醒/重启/后继 Run 累计限制与原始 Deadline 保持、`controller.no_progress`/`continuation` 显式拒绝、`harness.sections` 优先级与重启无重复注入、确定性取消稳定性、写入途中 Deadline/取消收敛 `reconciliation_required`、审批停靠释放租约与遗留旧租约过期后自动接管、等待旧租约期间取消及重启零业务写入、租约等待超时保护与安全恢复、并发 Worker 保留原审批等待令牌、旧 Worker 被后继 Run 取代安全退出，以及竞争 Worker 先完成任务时待处理取消命令收敛 `REJECTED`。
- 验证结果：Runner/DeepAgents/Durable 检查点套件、SC07 与 SC08 真实子进程场景及共享检查（Ruff lint/format + mypy）全部通过。
- 仍待真实环境验收：真实 PostgreSQL 持久化与并发门禁、私有化模型端点多轮工具往返、真实 S3/MinIO Offload 与操作系统级断网环境验证。
