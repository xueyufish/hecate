# M1-T3 / B · 事实归属与事务边界

本表记录各业务事实的业务键、唯一约束、权威写入入口、提交边界、读模型与恢复方式，供 M2-T2 的事实归属收敛和 C 包的删表清理直接复用。核对基线为收敛后的当前代码；「保留的只读语义」一节列出退役模型上仍可达的读路径及其存在理由。

## 事实归属表

| 事实 | 业务键 / 唯一约束 | 权威写入入口 | 提交边界 | 读模型 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| 提交与执行身份（平台 Task / Run） | `tasks.id`、`runs.id`（提交时铸出的 UUID）；`run` 挂 `task_id + attempt` 唯一递增 | `TaskControlService.submit()` → Durable `submit_task`（幂等键）→ `ensure_submission_registration()`（`execution/task_registration.py`） | Durable 提交在前；平台 Task/Run 登记在其后的独立平台事务（`ensure_submission_registration` 内 `db.commit()`）；交互入口经 `EntryExecutionService` 的独立 registry session | `TaskRunRegistry`（API/SSE、任务详情、投影） | Durable 已提交、登记中断时，幂等键重放或 worker `reconcile()` 按 Durable 输入补建同一 `task_ref / run_ref` 与 workspace 归属（`test_committed_submission_recovers_missing_platform_records`）；同键不同请求摘要 → `SubmissionConflictError`（`test_submit_conflicting_replay_rejected`） |
| Durable 任务状态与治理事件 | Durable `task_ref`（issuer + id）；事件 `event_id` 全局唯一 | Durable store 事务内 `apply_task_state` / `submit_task`（`event_run_ref` 携带 run 终态事件）；`PlatformOutboxProjector` 是 `platform_events` 的唯一生产写入方 | 事实与事件同事务落在 Durable；投影是事后的独立平台事务 | `platform_events`（API/SSE 分页游标）+ run 投影列 | outbox 重投按 `event_id` 去重、按 run 重排流位置；投影成功但游标确认中断时重投幂等（`test_governance_events_project_once_with_resequencing`、`test_relay_outage_then_recovery_projects_everything`）。内存测试替身（无 `.engine` 的 store）由 dispatcher 直写投影以维持读模型契约等价，生产路径（SQL Durable store）不经过该分支 |
| 审批决策 | 操作 ID（`operation_id`）绑定全部请求字段；一次性 wait token | `ApprovalDecisionService`：持久决策与后续恢复分离；恢复命令带原操作 ID 续办 | 决策写入与任务命令各自落库；决策先持久，恢复失败可重放（`test_operation_replay_returns_facts_and_conflicts_on_change`） | 审批 API 只读视图 + 任务事件 | 决策已持久、恢复中断 → named recovery 续办（`test_crash_before_resume_is_healed_by_named_recovery`）；并发相反决策单一权威胜出；token 复用拒绝 |
| 租户配额与运行预算 | 配额按 `(workspace, period, kind)`；预算按 `(task, kind)`；预留按幂等键 | `QuotaService` / `BudgetService` / 预留账本（`ops/budget_reservations.py`）；同一金额重复预留幂等 | 预留-结算独立于任务执行事务；`gate` 存储故障时 fail-closed | 配额/预算 API + 任务详情 | 重复结算幂等、退款恢复余量（`test_duplicate_settle_idempotent`、`test_settle_refunds_unused_reservation`）；未知用量 hold 阻断 release |
| 动作账本回执 | 动作 ID + fence token（fenced 写入） | 执行侧动作 hook 在 Durable 事务内记录结果回执；恢复只认真实回执 | 回执与任务事实同事务；未知结果保持 `pending_reconciliation` | 动作对账 API（`pending_reconciliation` 列表） | 回执丢失 → 可见待对账状态，重复恢复不再次派发；带真实回执的恢复直接采用已确认结果 |
| Skill 版本快照与包体 | `skill_versions(skill_id, version)` 唯一；`content_hash` 校验快照字段 | `SkillVersionService.commit()`；包体引用（逻辑存储名 + 对象键 + 包体 SHA-256）经 `bind_package()` / `commit(package=...)` 一次性绑定，绑定后不可变 | 版本行与业务写入同事务；包体对象由调用方先行写入受控对象存储 | 版本 API（快照/详情）；`resolve_package()` 下载并验证摘要 | 跨租户、对象缺失、摘要不符分别拒绝（`SkillPackageUnavailableError` / `SkillPackageDigestError`）；回滚版本继承目标绑定引用 |

## 保留的只读语义（退役模型上的可达消费方）

退役图模型（`models/workflow.py`）与旧演进表（`models/evolution.py` 剩余部分）已无生产写入方；以下读路径服务审计、拒绝与冻结定义解析语义，是这些表在 C 包删表前的最后消费方：

| 入口 | 读取 | 理由 |
| --- | --- | --- |
| `studio/agents/versioning.py` `_build_pinned_refs` | 提交图-era agent 版本时钉住 workflow 版本 | 冻结绑定必须保持可解析，退役拒绝在解析之后发生（`test_workflow_agent_version_refuses_retired_graph_mode`） |
| `core/composition/agent_execution_port.py` `_validate_version_resources` | 校验冻结 workflow 定义的版本归属 | 拒绝前先验证冻结定义可解析；错误语义与拒绝语义分离 |
| `ops/evaluation/engine.py`（workflow 评测路径与 `_resolve_latest_workflow_version`） | workspace 准入 + 历史行 `current_version` | 旧图评测请求先完成租户/锚点校验，再给出稳定 `graph_workflow_retired` 拒绝；run 行携带历史版本号供审计 |
| `ops/api/evaluation_tasks.py`（ad-hoc 评测任务创建） | 解析 workflow 行确定目标 workspace | 可达入口的租户 scoping；执行期统一拒绝 |
| `ops/scheduling/service.py` `_assert_binding_alive` | 校验显式 workflow 绑定为存活行 | 历史调度的绑定审计语义；退役标记走 `ops/scheduling/retirement.py` |
| `tools/skill_registry/registry.py` `_resolve_workflow` | 解析存量 skill 行的 workflow 引用（名称/模式元数据） | 存量引用的兼容读取 |

本包移除的图写入与读取：`studio/api/agents.py` 的导入导出 graph 分支（两处均因引用不存在的 `description` 字段而早已崩溃，属死代码而非兼容契约）、`enterprise/api/model_providers.py` 删除守卫的 graph DSL 扫描（退役 workflow 行不再执行模型，不再作为阻塞引用上报）。`models/evolution.py` 剩余四表（learning inputs / runs / candidates / golden subsets）在 `src/` 无任何消费方；`models/prompt_optimization.py`、`models/dataset_synthesis_job.py`、`models/fine_tuning_job.py` 亦无 `src/` 消费方（M1-T1 已删服务与 API），仅供 alembic 历史链与测试元数据注册引用 —— 均可交 C 包一次性清理。

`models/inference_endpoint.py` 与 `models/intent_package.py`、`models/conversation_cluster.py` 为保留模型：推理管理路由仍挂载（`hecate_llm` 推理管理器直用该模型），评测的 Intent 证据读取（6.23）仍发布版本可解析，Ops Center 聚类匹配/管理代码及其测试仍引用聚类表。这些表不属于删表清单；若后续要退役，需先解决上述公开契约的兼容决策。
