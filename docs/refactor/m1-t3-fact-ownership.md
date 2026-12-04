# M1-T3 / B · 事实归属与事务边界

本表记录各业务事实的业务键、唯一约束、权威写入入口、提交边界、读模型与恢复方式，供 M2-T2 的事实归属收敛和 C 包的删表清理直接复用。核对基线为收敛后的当前代码；「退役模型的处置」一节记录各业务入口迁出退役图表的方式与 C 包删表清单。

## 事实归属表

| 事实 | 业务键 / 唯一约束 | 权威写入入口 | 提交边界 | 读模型 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| 提交与执行身份（平台 Task / Run） | `tasks.id`、`runs.id`（提交时铸出的 UUID）；`run` 挂 `task_id + attempt_no` 唯一递增 | `TaskControlService.submit()` → Durable `submit_task`（幂等键）→ `ensure_submission_registration()`（`execution/task_registration.py`） | Durable 提交在前；平台 Task/Run 登记在其后的独立平台事务（`ensure_submission_registration` 内 `db.commit()`）；交互入口经 `EntryExecutionService` 的独立 registry session | `TaskRunRegistry`（API/SSE、任务详情、投影） | Durable 已提交、登记中断时，幂等键重放或 worker `reconcile()` 按 Durable 输入补建同一 `task_ref / run_ref` 与 workspace 归属（`test_committed_submission_recovers_missing_platform_records`）；同键不同请求摘要 → `SubmissionConflictError`（`test_submit_conflicting_replay_rejected`） |
| Durable 任务状态与治理事件 | Durable `task_ref`（issuer + id）；投影 `event_id` 全局唯一，run 流位置唯一 | Durable store 事务内 `apply_task_state` / `submit_task`（`event_run_ref` 携带 run 终态事件）；`PlatformOutboxProjector` 写入来自本地 Durable outbox 的事件 | 事实与事件同事务落在 Durable；投影是事后的独立平台事务 | `platform_events`（API/SSE 分页游标）+ run 投影列 | outbox 重投按 `event_id` 去重、按 run 重排流位置（`test_governance_events_project_once_with_resequencing`、`test_relay_outage_then_recovery_projects_everything`）。使用内存替身时，dispatcher 的终态分支补写投影 |
| 运行流与托管主机事件 | 同表按 `event_id` 去重，并为所属 run 分配流位置 | dispatcher 的流式执行分支写入运行流事件；`ManagedProjectionService.project_batch()` 投影已接受交付的来源事件 | dispatcher 在执行会话写入，托管事件在平台接收事务写入 | 与 outbox 投影共享 `platform_events` | 托管主机按原事件 ID 重投，平台校验来源交付与已有事件；运行流与托管来源的事件各自沿其来源恢复 |
| Run 终态读模型 | `runs.id` | `PlatformTaskDispatcher._finish()` 在终态时直写投影（即时可见）；`PlatformOutboxProjector` 在 `run_terminal` 重放时收敛写——仅当已存投影与计算结果不一致时落库，正常路径为只读校验 | dispatcher 在 Durable 提交后更新平台行；projector 在独立平台会话内与 `run_terminal` 投影一起提交 | Run 查询与交付验收视图 | Durable 提交后 dispatcher 中断时由 outbox 恢复收敛（`test_relay_replay_converges_interrupted_terminal_projection`）；已收敛的重放不再产生第二次写入（`test_relay_replay_skips_converged_terminal_projection`） |
| 审批决策 | 操作 ID（`operation_id`）绑定全部请求字段；一次性 wait token | `ApprovalDecisionService`：持久决策与后续恢复分离；恢复命令带原操作 ID 续办 | 决策写入与任务命令各自落库；决策先持久，恢复失败可重放（`test_operation_replay_returns_facts_and_conflicts_on_change`） | 审批 API 只读视图 + 任务事件 | 决策已持久、恢复中断 → named recovery 续办（`test_crash_before_resume_is_healed_by_named_recovery`）；并发相反决策单一权威胜出；token 复用拒绝 |
| 租户配额及预留 | 配额定义按 `(resource_type, scope, scope_id, window_type)` 匹配，用量按 `(quota_id, period_start)` 查询且该索引非唯一。`quota_reservations.invocation_key` 对未释放且未结算行有部分唯一索引 | `QuotaService` 处理配额定义和用量；`QuotaBudgetLedger` 在配额范围锁内执行预留与结算（`ops/budget_reservations.py`） | 预留和结算独立于任务执行；配额范围锁串行化同范围的预留更改 | 配额 API 和账本查询 | 重复结算幂等、退款恢复余量；未知用量保留预留直到对账 |
| 子运行预算切片 | 子任务 Durable `task_ref`；同一切片按 `invocation_id` 记录预留和结算 | `DurableSliceLedger` 在子任务状态中登记切片消耗，父任务回调通过配额账本结算预留 | 子任务更新由任务租约及状态修订号约束，父任务结算有独立提交边界 | 子任务预算摘要与父任务用量 | 重新派发从子任务已有切片账本续算，回调重投沿用原预留 |
| 动作账本回执 | 动作 ID + fence token（fenced 写入） | 执行侧动作 hook 在 Durable 事务内记录结果回执；恢复只认真实回执 | 回执与任务事实同事务；未知结果保持 `pending_reconciliation` | 动作对账 API（`pending_reconciliation` 列表） | 回执丢失 → 可见待对账状态，重复恢复不再次派发；带真实回执的恢复直接采用已确认结果 |
| Skill 版本快照与包体 | `skill_versions(skill_id, version)` 唯一；`content_hash` 校验快照字段 | `SkillVersionService.commit()`；在 `skill-packages` 中以 `<workspace UUID>/<object path>` 定位包体，绑定写入对象键和包体 SHA-256 | 版本行与业务写入同事务；调用方先行写入包体，`bind_package()` 仅更新三列均为空且归属匹配的版本行 | 版本 API（快照/详情）；`resolve_package()` 下载并验证摘要 | 下载前检查版本与对象 workspace；对象缺失或摘要不匹配时分别拒绝（`SkillPackageUnavailableError` / `SkillPackageDigestError`）；回滚继承目标绑定 |

## 退役模型的处置（返工后无剩余消费方）

返工（M1-T3 / B review P1）已把全部业务入口迁出退役图表；`src/` 下不再有任何对 `workflows` / `workflow_versions` / `workflow_runs` / `fine_tuning_jobs` 的读写。各入口的退出方式与承接契约：

| 入口 | 原读取 | 退出后的契约 |
| --- | --- | --- |
| `studio/agents/versioning.py` `_build_pinned_refs` | 提交时钉住 workflow 版本 | 绑定以审计引用记录（`version: null`），不再解析图行；退役前提交的版本沿用其已存的钉扎值，解析只读存储的 manifest |
| `core/composition/agent_execution_port.py` `_validate_version_resources` | 校验冻结 workflow 定义的版本归属 | 移除 workflow 校验分支；workflow-mode 定义一律走稳定 `graph_workflow_retired` 拒绝（`test_workflow_mode_definition_refuses_without_graph_rows`） |
| `ops/evaluation/engine.py` | workflow 行 workspace 准入 + `current_version` | 锚点准入改用评测数据集的 workspace；`workflow_version` 仅保留调用方显式钉扎值；逐项拒绝携带稳定 reason（`test_queued_run_fails_closed_with_stable_reason_without_graph_rows`） |
| `ops/api/evaluation_tasks.py`（ad-hoc 触发端点） | 解析 workflow 行确定目标 workspace | 端点整体退役：恒定 410 + `graph_workflow_retired` 信封，不解析资源、不建行、不交接（openspec `workflow-evaluation` 已同步） |
| `ops/scheduling/service.py` | 校验显式 workflow 绑定为存活行 | 新建 workflow 绑定直接以稳定 reason 拒绝；存量行（迁移后带 handler 钉扎的与已退役标记的）不经图检查，由行内 `execution_config` 语义治理 |
| `tools/skill_registry/registry.py` | 解析 workflow 引用元数据 | workflow 引用的解析与调用均以稳定 reason 拒绝（410），无图访问 |
| `ops/backup/restore.py` `TENANT_SCOPED_TABLES` | 工作区恢复复制/替换删除 `workflows`、`fine_tuning_jobs` 行 | 两表退出备份恢复面：旧归档中的对应分段被跳过（数据保留在归档内），替换恢复不再删除目标工作区的这两类行 |

本包此前已移除 `studio/api/agents.py` 导入导出的图表访问，以及 `enterprise/api/model_providers.py` 删除守卫的 graph DSL 扫描。`workflow_versions.workflow_id` 和 `workflow_runs.workflow_id` 均引用 `workflows.id`，三表同批删除即可。

| 候选表 | 剩余依赖与处置 |
| --- | --- |
| `workflows`、`workflow_versions`、`workflow_runs` | 全部入口已迁出，`src/` 无读写，交 C 删除（含 ORM 文件 `models/workflow.py`） |
| `evolution_learning_inputs`、`skill_candidates`、`evolution_runs`、`evolution_golden_subsets` | 未找到生产查询。前两张表的 `run_id` 引用 `evolution_runs.id`，交 C 同批处理 |
| `prompt_optimization_candidates`、`prompt_optimization_runs` | 未找到生产查询。候选的 `run_id` 引用运行表，交 C 同批处理 |
| `dataset_synthesis_jobs` | M1-T1 服务和 API 已移除，未找到生产查询，交 C |
| `fine_tuning_jobs` | 业务 API 已移除，备份恢复消费已退出，`src/` 无剩余依赖，交 C |

`models/inference_endpoint.py` 与 `models/intent_package.py`、`models/conversation_cluster.py` 为保留模型：推理管理路由仍挂载（`hecate_llm` 推理管理器直用该模型），评测的 Intent 证据读取（6.23）仍发布版本可解析，Ops Center 聚类匹配/管理代码及其测试仍引用聚类表。这些表不属于删表清单；若后续要退役，需先解决上述公开契约的兼容决策。
