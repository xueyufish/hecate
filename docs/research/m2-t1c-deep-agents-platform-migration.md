# M2-T1c · 平台自主执行入口迁移至 Deep Agents — 实施记录

平台迁移主体已合入主线（#442），联合迁移回归修复已合入（#443）。已有：确定性端到端覆盖（平台身份锚定、绑定冻结、治理网关、重建实例读取原 Run）；Offload 读取为可信 sidecar 绑定；Worker 领取 QUEUED 入口任务按运行记录对账（有终态镜像/无记录待对账，均零重执行）；持久事件绝对游标与截断 gap 报告。本轮新增：**交互入口的平台契约接管链**——审批暂停以 PENDING 权威绑定 + contract_ref/wait_token 泊车（失败关闭）；入口审批门把 durable-wait 回调转成网关 pending 判定（run 暂停、零派发）；平台判定消费等待后，Worker 按冻结交互绑定重建同一持久装配接管恢复原 Run：approve 恰好派发一次、reject 零派发、事件按绝对游标可续读；恢复装配按冻结事实镜像（含 offload sink 显式开关）；同用户交错场景扩展取消隔离与按 Run 的事件身份隔离。生产交互入口（PostgreSQL 连接下的真实 Chat 调用）、真实外部通道矩阵和授权后真实 S3/MinIO 读取保留生产验收。durable 装配能把通道回调报告的无同步应答转换为平台审批等待。Chat 现有 JSON 和 SSE 停止响应携带等待类别和关联标识。验收用例验证活租约、未消费等待、同进程 Worker 重建，以及从原 Run 授权读取 Offload。本轮第八轮：入口任务运行中失去所有者后按幸存 SDK 检查点续办原 Run（复用现行派发租约和严格代际校验。SDK 检查点缺失时进入待对账），确定性注入用例验证零重复派发与客户端游标续读；C20 验收改用派发器实际注册的读取工具并补恢复轮撤权分支（实时 scope 解析拒绝读取、受控失败收敛待对账、内容不达模型）。验收口径（用户 2026-12-16 拍板）：C09 以同进程确定性覆盖为准（独立子进程故障注入留生产验收）；C05 以 controller 链子任务回归为基础证据（harness 链端到端随 xproc 入口角色基建补齐）；C18 以 MCP/A2A 协议回归为准，迁移门开启的 MCP/A2A/IM 专项用例和外部通道验证保留为后续工作。C20 已验证恢复轮的受管压缩计量，真实长对话效果随 M2-T1e 验证。

## 一、实际迁移的入口及调用链

服务端迁移开关（`resolve_harness_enabled`，`src/hecate/core/composition/harness.py`）：全局设置 `DEEPAGENTS_HARNESS_ENABLED`（默认 false）+ `deepagents_harness_enabled` 特性标志（`status=active`、`enabled`、可选 `tenant_allowlist`），复用聊天引擎路径的灰度语义。客户端无法通过任务输入指定 Harness。

### 持久任务派发（核心）

`src/hecate/execution/task_dispatcher.py`：

- 派发分支 `controller_loop` → `_select_harness_dispatch()` → 命中走 `_execute_harness()`，否则原样走 `_execute_controller()`（对照与回退入口）。
- Run 绑定分支：`_run_harness_binding(latest)` 命中的 Run 直接续办（`resume_interrupted=True`），不进入控制器决策链续办门、不再造新 attempt。
- `_execute_harness` 复用控制器路径的全部平台装配（冻结版本、`load_agent_tools`、技能目录冻结、委派工具、守卫 bundle、切片预算 `DurableSliceLedger`、字段来源 `ControllerFieldProvenanceGuard`、REST 写账户 `RestWriteExecutor`、受管 Port），再经 `assemble_platform_harness` 组装持久 Deep Agents 栈：
  - `DurableGovernedActionGateway` 子类 `PlatformHarnessActionGateway`（`harness_migration.py`）：治理、采用、账本、审批语义全部继承 T1b；扩展两点——(1) 已结算的平台等待信封（`input_required` 契约、版本化 timer 声明、子任务验收回执）在账本落账**之后**转为 harness 暂停，暂停载荷携带原动作稳定身份；(2) `_wait_payload` 附带提交动作的 tool/arguments，供平台审批绑定铸造。
  - `assemble_deepagents_config`（`durable_mode=True` + `SqlHarnessCheckpointStore` + `SqlHarnessRunRecordStore` + 当前派发租约）。
- Agent Child Run（`agent_child.py` 委派）与 Workflow 自主步骤（`workflow_child.py`）继续写入 `controller_loop` 语义标记，经同一选择逻辑进入 harness 路径；父/子授权交集与切片预算在 `_execute_harness` 内同等生效。

### 交互式入口

`src/hecate/execution/entry_service.py` + `harness_entry.py`：

- `EntryExecutionService.execute()` 在「工具驱动 + chat 模式 + 迁移开关命中」时委托 `HarnessEntryEngine`，其余（无工具透传、已退役特性拒绝、开关未命中）保持 `ControllerEntryEngine`。
- `HarnessEntryEngine` 保持入口契约：非流式响应 dict（content/model/finish_reason）、流式 `message`/`values` 分片、会话状态恢复与持久化、session 日志回执（复用 `ControllerEntryEngine` 的会话持久化实现）、`_engine_events` 信封映射、声明产物（`declared_artifacts`）。工具调用经共享 `ToolCallExecutor`（入口的 access policy、审批回调、工具规则、middleware、事件存储），治理边界是入口装配而非 harness。
- Chat、MCP、IM、A2A、Schedule 的 Agent 执行器全部经 `EntryExecutionService`，同步获得该路径；Chat 迁移门可选择共享入口。Chat 保存首次实际选中的 direct、engine 或 harness 路径，已有会话继续使用记录的路径。当前生产交互执行仍依赖进程内后端，Builtin 提供可注入的迁移门。

## 二、平台 Run 与 Harness Thread 的绑定方式

- 首次派发在首个可能副作用前调用 `persist_harness_binding`（`harness_migration.py`）：`RunModel.execution_snapshot["harness_binding"]` 冻结 `HarnessBinding`（harness 类型、SDK/adapter 版本、agent 版本、checkpoint 格式、模型、system prompt、limits、授权工具名、compaction、checkpoint/gateway/offload 存在性）。运行记录表（`HarnessRunRecordRow`）同时持久化 idempotency key ↔ backend run id（即 Thread）↔ 租户 ↔ config digest ↔ binding digest。
- `TaskRunRegistry.validate_run_execution` 将 `harness_binding` 列入快照等值检查的 bookkeeping 豁免（同 `definition_digest`），绑定自身的漂移校验在派发侧执行。
- 每次续办按冻结事实重组配置：与冻结绑定逐字段比对，任何漂移 → `reconciliation_required`（`harness_binding_drift`），禁止静默升级；后端侧 config digest 不一致同样是 version conflict。
- 续办幂等键：`harness:{workspace}:{task}:{platform_run_id}`（`harness_idempotency_key`）。同一键重提交由后端持久记录仲裁：paused → `claim_resume_sync`（租约认领 + 更新代际接管）→ 检查点续跑；漂移内容 → version conflict。
- Offload sink 由 `MINIO_URL` 等设置确定性推导（`build_platform_offload_sink`），绑定记录其存在性，避免升级或降级任一方向的静默变化。

## 三、新旧任务兼容与迁移配置

| 场景 | 行为 |
| --- | --- |
| 开关开启 + 新任务 | 新自主执行走 harness |
| 已冻结 harness 绑定的 Run | 无论开关状态，按原绑定续办（在途 Run 不换执行机制） |
| 已有已接受决策链的任务 | 保持原控制器链（`task_has_committed_decisions`），不中途换 Harness |
| 声明 `controller.continuation` / `no_progress` | 保持原控制器链（这两项尚无 harness 对应语义，见「明确未迁移项」） |
| 历史未绑定 Run | 保持控制器链（无绑定即控制器，绑定写入失败同样收敛回控制器） |
| 无 lease | 不进入 harness（持久装配要求派发租约） |
| 开关关闭 | 全部走控制器（既有回归全部保持） |

保留的旧控制器消费方：`_execute_controller` 全部对照路径、`EntryExecutionService` 的无工具透传、门未命中租户、以及 `execution/builtin.py` 未传入迁移门时的默认路径。

## 四、等待、补件、审批、计时器与子任务恢复

- **输入等待**：工具返回 `{"status": "input_required", "contract": …}` 信封 → 网关在账本落账后暂停（载荷含 tool/execution_id/arguments_digest/contract）→ `HarnessRunController` 映射为 `TaskWaitingSignalError` → 既有 `_park` 持久 WAITING_INPUT。等待期间零推理、Worker 释放。
- **补件**经 `provide_input` 唤醒和持久化修订。恢复读取已结算和待决动作，已结算回执可以重放。后端按修订投递到同一线程，由检查点和投递日志记录进度。补件历史无法读取时停止并进入待对账。
- **审批**：网关策略回调复用 `ToolAccessPolicy` 规则引擎（DENY/ASK 规则与危险模式层；未命中规则放行，业务派发仍经 Port 治理面）。ASK 动作 → 决策批次提交 + `record_wait` + 暂停（审批前零派发）→ 既有 `_park_approval` 铸造平台审批绑定。授权唤醒恢复时 `_bridge_harness_approval` 将平台判定写入持久审批账本（`harness:{run}:{execution_id}` 键），网关按 T1b 语义条件消费（一次派发）；拒绝则零派发。等待契约按原动作身份锚定。
- **计时器等待**仅在任务显式启用、次数未耗尽且只读动作已结算时接受版本化 `timer_wait_required` 信封。`_park_timer` 与 `TimerWaitWaker` 根据原回执校验截止时间并唤醒原 Run。
- **子任务等待**：委派工具提交子任务并返回验收回执 → 暂停 → `AgentChildWaitSignalError` → 既有 `_park_agent_child`/`AgentChildRunReconciler` 不变。
- **取消**：任务取消/父任务终止经由既有 `_requested_cancel`；harness 轮询间检查并以 `request_cancel` 协作取消，终态 CANCELLED。
- 已确认等待（`_input_wait_acknowledgements`）抑制重放重复停靠：续办重放已结算信封渲染为普通工具结果，不重复泊车。
- **字段来源守卫**：T1c/T1e 联合缺陷修复为受保护的 Deep Agents 决策冻结独立的决策顺序、来源配置、已释放来源回执和已投递补件修订，沿用共享执行器的已接受动作身份。来源证据要求先有账本回执和首个治理投影，再从同线程检查点校验回执内容；补件校验原等待命令及修订内容。冲突、防重与不可验证的事实保持原 fail-closed 语义。
- **C09 恢复稳定性**：Worker 租约 token 查询和故障注入中的租约、检查点探查移出事件循环。SQLite 支持独立只读会话，写入事务继续校验活租约。故障注入仍分别覆盖幸存检查点和缺失检查点。

## 五、动作幂等与未知结果

全部继承 T1b 机制：副作用前持久 `harness_pending_actions` 引用；同一逻辑动作跨进程/后继 Run 复用原稳定 execution id（`adopt_original_run` 采用路径）；已成功动作复用回执（当前策略复验后只读返回），未知结果保持 `pending_reconciliation` 且阻断后续动作；决策提交失败 fail closed。已知结果分类映射：governed stop → `awaiting_reconciliation`（不自动切回控制器重跑），其余失败为显式 failed。

## 六、测试环境与执行结果

全部为确定性验证（脚本化受管模型替身 + 真实 Deep Agents SDK + 真实派发链；SQLite 共享文件模拟双引擎）。新增测试：

- `tests/test_execution/test_harness_platform_migration.py`（6 项）：开关命中经真实 Deep Agents 后端完成且 `AgentController` 构造即失败（反向断言）、绑定先于副作用冻结、模型选参动作一次派发、输入等待零推理泊车 → 唤醒按序补件 → 原线程作答（无重提、无重复执行）、开关翻转不换绑定、绑定漂移 → 对账（模型零调用）、开关关闭/不合格声明保持控制器链。
- `tests/test_execution/test_harness_entry_migration.py`（4 项）：工具会话进入 Deep Agents（反向断言）、流式分片与 values 终态、无工具透传保持控制器、开关关闭保持控制器。

另有 `tests/test_execution/test_harness_acceptance_matrix.py`覆盖运行中租约接管、冻结 Deadline、计时器准入与唤醒、审批两分支、补件历史不可读时停止、REST 端云交接、入口对账、事件续读、同用户交错隔离，以及本轮新增的平台接管链：

- 入口任务注册写入 QUEUED 后，Worker 认领时可镜像既有终态。若进程在持久运行记录建立前退出，Worker 将任务置为待对账。两条路径均验证模型零调用。
- 后端恢复保留持久事件的绝对游标，新增事件从原边界继续编号。真实 SDK 的重建后端用例验证了事件尾截断后仍能从持久游标读到新事件。旧代际租约的尾写入被拒（`StaleFenceError`），新代际可写。
- `read_events` 可从同工作区的持久记录分页读取保留窗口，并用 gap 事件报告被截断的历史范围。未知运行返回 `OUTCOME_UNKNOWN`。
- `test_entry_platform_wake_takes_over_paused_run` 注入可泊车的交互审批回调，随后用同一进程中新建的 Worker 处理平台判定并恢复原 Run。批准后原动作派发一次，拒绝和恢复前撤权均零新增派发。批准分支验证新后端能从暂停时的绝对游标读取恢复后产生的事件。
- 接管用例使用平台 guardrail 装配的默认审批回调，从共享执行入口进入真实 SDK。入口持有活租约时拒绝另一所有者，未消费的审批等待不可认领。同进程重建 Worker 验证审批后续办；C09 用例在同一事件循环中暂停入口并释放租约，通过 Worker 重建验证原 Run 续办和检查点缺失后的待对账。
- C20 平台读取链（`test_dispatch_entry_offload_read_recovers_by_original_run`）：派发入口启用 `offload_read`，大结果在首次派发经治理 sink 外置；审批停靠后的恢复轮通过派发器注册的读取工具按原 Run 授权读回。恢复用例核对分段读取、撤权拒读、受管压缩调用和任务结果中的合计用量。
- C13 同用户交错：任务 A 停审批窗口内任务 B 完整生命周期，按任务键控脚本恰好消耗各自轮次，Run 动作与结果互不串扰；第三个泊车任务取消后已结算任务的 Run 事件身份与结果不变（取消与事件隔离）。

以下为本轮（第六次评审返工后）三组验证结果（Windows，Git Bash + `bash scripts/dev.sh test … -q`）：

1. 适配器与持久化基础回归：`182 passed`。
2. 执行入口及平台控制回归：`tests/test_execution` 全目录 + chat/task/scheduling/MCP/A2A 定点 `1523 passed, 72 skipped`（跳过项为 PostgreSQL 门控与宿主 symlink 能力限制）。
3. 模型治理、分层及业务场景回归：`116 passed`。
4. `bash scripts/dev.sh check all`（Ruff + mypy 877 文件）`Success`；`git diff --check` 干净。

## 七、仍待真实环境验证（生产验收清单）

- PostgreSQL 审批、租约、并发与恢复（`HECATE_STEP6_POSTGRES_URL` / `DURABLE_TEST_POSTGRES_URL` 隔离实例）：T1b 记录的真实库门禁继续适用于 harness 路径。
- PostgreSQL 父子任务矩阵（`tests/test_execution/test_agent_child_postgres_matrix.py` 依赖真实库，本轮未运行）。
- 真实受管模型工具往返（`M2-T1e` 对照评测范围）。C17 的确定性自动化走真实 REST 路由和 Deep Agents SDK，等待、补件、一次写入与收件箱都绑定原 Run。
- 独立进程的 Worker 退出接管：接管语义（创建 fence + 租约代际）已由同进程双 worker 用例覆盖，跨进程故障注入建议在 CI/生产环境按 C09 演练。
- 交互持久装配通过了注入持久边界的共享入口测试。绑定先于工具调用、批准一次派发、拒绝零派发、队列归属对账、租约代际围栏和后端重建后的分页读取均有确定性覆盖。已验证 Worker 实例重建后的平台判定、原 Run 续办和事件读取。仍需在迁移开启的生产通道接上审批泊车，验证实际进程退出后的接管和客户端按原 Run 重连续读。真实 PostgreSQL 连接下的交互入口调用保留生产验收。
- Offload 写入在服务端保存可信引用，授权读取限于原工作区、Task 和 Run。内存存储测试已验证分段读回、其他 Run 拒绝和撤权后的拒绝；双进程实验覆盖压缩 → Offload → 退出 → 恢复 → 授权读取链。迁移任务的派发入口按 `offload_read` 声明启用受管读取工具；交互入口任务无版本配置声明、其恢复装配按冻结绑定镜像 sink 开关。S3/MinIO 集成属于生产待验。
- 冻结声明映射到 `CompactionOptions`。确定性受管模型已验证恢复和压缩用量记账。真实长对话效果随 M2-T1e 验证。

## 八、明确未迁移项与后续依赖

- `controller.continuation`（验收失败后的有界续跑）与 `no_progress` 检测：无 harness 对应语义，声明任务保持控制器链。T1e 对照评测后决定是否在 harness 侧补齐。
- 字段来源防护在 harness 路径经 Port 治理面生效（`with_field_guard`）。联合缺陷修复补齐字段来源守卫的原契约停靠、原 Run 补件与拒绝终态映射，见第四节与 T1e 实施记录。
- harness 路径的补件消费以投递日志为准。声明字段来源守卫的决策额外冻结已投递修订和来源回执的可信绑定；控制器链继续使用原有消费簿记。撤权体系扩展属 M2-T4。
- `AgentController` 退役属 M2-T1f，`task_dispatcher.py` 拆分与聊天工具循环清理属 M2-T2。受管 Runner（M2-T1d）已通过独立的 `compose_runner_harness`、`assemble_adapter` 和受信 Profile 接入共享适配器、Durable 与治理接口，详见 [Runner 迁移实施记录](m2-t1d-deep-agents-runner-migration.md)。`assemble_platform_harness`、`HarnessRunController` 和 `resolve_harness_enabled` 服务于应用平台宿主。
- `builtin.py` 的 `harness_gate` 保留可选注入点，当前生产执行迁移由平台派发入口、交互入口及 Runner 自身的受信 Profile 装配承担。

## 九、联合缺陷修复与回归验证（P1-3）

### 缺陷根因与修复

- **P1-3 · 平台交互入口持久化降级阻断**（`src/hecate/execution/harness_entry.py`、`src/hecate/execution/entry_service.py`、`src/hecate/core/composition/harness.py`）：
  - 原 `_resolve_durable_boundary()` 在捕获异常时返回 `None`，且 `EntryExecutionService._correlate()` 失败打开后未传出有效 `platform_task_id`/`platform_run_id`，导致生产配置 `HECATE_DURABLE_BACKEND=postgres` 下若持久存储不可达或关联失败，工具驱动交互入口可能静默降级至非持久化进程内后端，绕过 Accepted Decision、Action Ledger、审批和检查点治理。
  - 修复后：`HarnessEntryEngine._is_durable_required()` 显式判定持久化治理需求（非 `stub` 后端配置、显式注入持久存储、`require_durable=True` 或当前绑定为 `postgres` 套件）。要求持久化治理时，存储解析失败（`durable_governance_unavailable`）、Task/Run/租户关联缺失（`durable_run_binding_missing`，附带关联失败原因）、派发租约获取失败（`durable_lease_unavailable`）或装配/绑定写入失败（`durable_assembly_failed`，并屏蔽取消释放已获租约）均直接抛出可诊断的 `ExecutionStoppedError`，确保零模型调用、零业务写入；同时保留 `stub` 模式的开发测试与非持久预览路径。
  - 若同一 Run 在无冻结 `harness_binding` 的情况下已存在已提交决策（`task_has_committed_decisions`），直接以 `execution_mechanism_switch_blocked` 阻断，禁止对已产生副作用的 Run 自动切换执行机制并重跑。

### 回归验证与生产验收待办

- 新增故障注入回归用例（`tests/test_execution/test_harness_entry_migration.py`）：覆盖持久存储不可达、Run 关联缺失、租约获取失败、绑定写入失败（含租约释放）、正常持久装配成功以及已提交决策 Run 禁止切换执行机制。
- 验证结果：平台执行与聊天回归套件全量通过，共享检查（Ruff lint/format + mypy）零错误。
- 仍待真实环境验收：真实 PostgreSQL 连接下的生产交互 Chat 入口调用、真实外部通道（MCP/A2A/IM）矩阵、独立进程 Worker 故障切换及真实 S3/MinIO Offload 读写。
