# M2-T2 · Durable Execution 并行实施记录

## 状态与集成边界

本分支以已合入 #445 的 `origin/main`（`4b214c17f31f1d0bc3f9ce561aeeae753d4d3d65`）为基线，开发范围为 T2 的独立并行准备及可先行完成的生产入口。T1f 第一阶段负责自主执行策略，并拥有 `task_dispatcher.py` 的限定修改权。T2 在 T1f 合入后才接管 Dispatcher。因此下述提取模块已单独实现并用真实 Worker、持久化存储的测试接线复核，生产 Dispatcher 仍是基线中的实现。本记录不改变路线图整体验收状态。

## 执行链路

- Chat 的 Agent 配置工具统一经 `EntryExecutionService.execute()`，按已记录的会话绑定和 Harness 门选择既有 Controller 或 Deep Agents。新工具会话不再走 Chat API 自有工具循环。普通无平台工具的模型直连保持 OpenAI 兼容。
- REST Task 和定时触发通过 `EntryExecutionService.submit_task()` 委派给同一个 `TaskControlService.submit()`；没有再次注册 Task/Run 或递归调用入口。
- `POST /api/tasks/events` 复用该服务，事件源、源内事件标识、认证主体和工作区共同确定幂等身份。相同事件签名的重投递返回原 Task/Run，冲突请求拒绝。普通提交不能占用保留的 `event:` 身份。
- 历史 direct 会话保持归属标记，未完成工具回合只从原逻辑调用身份及旧版调用身份查询已确认结果。缺失、未知或不完整旧回合进入 needs_review，不执行新动作。确认结果由共享 Controller 继续处理；旧独立循环移至测试对照模块，不在生产 Chat 调用路径。已有 engine/harness 绑定继续沿用。
- 调度经 `execution/scheduling/` 运行，固定处理函数和 Agent cron fire 都使用持久化入口，独立 fire 使用其计划标识及实际触发时间确定幂等身份。不开启持久后台的 cron Agent 执行明确失败。无 fire 标识的历史直接调用保持旧入口兼容。

## Dispatcher 职责提取

| 模块 | 已准备操作 |
| --- | --- |
| `dispatch_lifecycle.py` | 新尝试、原决策链/固定过程恢复、终态和引擎会话识别、结果与事件投影、Harness 入口对账 |
| `dispatch_waits.py` | 补件、定时、Agent Child、审批的泊车及已经完成的子任务唤醒 |
| `dispatch_orchestration.py` | 固定过程、业务步骤和 Child Run 编排、回调、预算切片及现有自主执行入口 |

三个模块以现有 typed Dispatcher owner 及上下文为参数，保留方法签名和已验证的调用契约。抽取阶段依赖基线 Dispatcher 的私有辅助函数和现存等待异常类型，避免和 T1f 并行修改共享定义。T1f 合入后应从最新 Dispatcher 重查每个提取方法、接入新模块、搬移真正共享的辅助函数、删除对应旧实现及多余兼容代码，随后执行全量联合回归。现有 `PlatformTaskDispatcher(store, session_factory=None, task_authorization_policy=None)` 调用入口与 Worker 契约不变。

## 等待与 attended edge

沿用现有 durable state 的 `WAITING_INPUT` 与 `PROVIDE_INPUT`、wait token、expected revision、租约和 `expected_wait` CAS 方案。新契约的 kind 为 `attended_edge_wait`，由可信版本化 Handler 的 `FixedProcessContext.await_attended_edge()` 声明。请求的 Task/Run、Step、request ID、授权回应者、预期 JSON Schema、绝对截止时间随 wait contract 持久化，结果回流使用独立的版本化 payload，提供结果引用、内联内容及 canonical digest。原 Run 下恢复时重新校验原契约和持久结果，未验证的结果不能视为成功。

`POST /api/tasks/{task_id}/attended-edge-result` 在任务可见性之后执行 EDITOR 权限门，由认证主体填写 issuer。同时验证原请求绑定、主体、结果引用和内容完整性，消费仍走原 wait token/revision CAS。普通 provide_input 不能冒充回流；其他租户、错误主体、旧 token、错误修订、内容损坏以及已消费请求不得重唤醒。一条命令的原 receipt 可重复读。超期使用现有 InputWaitExpirer 的同柄 CAS 收敛，失败和取消保留真实结果。

该协议无需新增数据库列或迁移，已有 wait 记录依旧按原 kind 读取。当前通用协议仅支持平台固定处理函数，受管客户端及真实跨环境交接留给 M4。结果引用为回流者的持久化引用，当前完整性验证针对提供的内联内容，不宣称已访问外部结果系统。

注意：Handler 上下文接线以及精确 deadline 泊车在新 orchestration/waits 模块中，当前通过测试装配验证，须等 T1f 合入后接管生产 Dispatcher。

## 固定过程和 Child Run

固定过程沿用 VersionedHandlerRegistry、HandlerBinding、resolve_pinned_binding、FixedProcessContext 和受控 Action Ledger。独立提取测试在 v1 已泊车审批的情况下发布 v2，使用原 Run 恢复 v1；相同审批 command 重放返回原回执，下游计数及 Ledger 均为一次，新提交可使用 v2。缺失或不一致的 pin 继续沿用原拒绝语义。Child 编排继续使用现有父子身份、权限交集、预算预留/消费/释放、提交租约围栏及 verified callback；实际生产编排的行为目前仍由基线 Dispatcher 执行。

## 调度迁移

原 `ops/scheduling/` 模块保留兼容导入指向相同模块对象，避免两套 scheduler owner 和 executor registry。APScheduler 的历史 `hecate.ops.scheduling.manager:_cron_job` 与新 `hecate.execution.scheduling.manager:_cron_job` 解析至同一可调用函数。旧 `python -m hecate.ops.scheduling.upgrade --mapping FILE` CLI 转发给新实现。原 owner、触发账本、并发配额、历史回填和 graph-era retirement 逻辑迁移至 execution domain。Agent cron fire 和固定步骤使用相同触发幂等身份，跨重启重复 fire 保留原 Task/Run，不同 fire 单独入队。

## 验收与验证结果

| 编号 | 并行阶段证据/状态 |
| --- | --- |
| D01 | 新职责模块已准备，生产 Dispatcher 替换待 T1f 合入 |
| D02–D04 | 原调用入口保留；提取的固定处理函数恢复/终态接线与既有 PG 租约、Worker、尝试测试已通过，联合接线待完成 |
| D05–D07 | 原补件、审批、Timer Wait 回归覆盖；新 waits 模块原有逻辑接管待完成 |
| D08–D09 | `test_attended_edge_wait.py` 独立测试装配验证原 Run、权限、过期、并发、失败、取消及重复回流；生产接线待完成 |
| D10–D12 | `test_fixed_process_version_recovery.py` 独立模块实测和既有 PG 固定流程矩阵通过 |
| D13–D15 | 既有 Agent Child PG 矩阵通过，新的 orchestration 生产接线和联合回归待完成 |
| D16–D18 | 调度迁移、旧 APScheduler 引用、独立火次、重复火次、PG 所有权及配额证据 |
| D19–D22 | Chat API 独立循环移除，REST 委派、SSE、历史 direct 兼容路径回归 |
| D23 | 已完成分入口和部分行为验证；相同业务样本跨六入口的完整对照待联合验证 |
| D24 | 等待 T1f 合入并接管 Dispatcher 后联合复跑 |
| D25 | Chat 生产工具循环已收口至共享入口，G3 的完整跨入口验收待 D23/D24 |
| D26 | M1 可用确定性样本组复跑；真实业务样本的授权、模型、数据及外部环境仍待生产验证 |

实际测试使用 worktree 中的 `.venv/Scripts/python.exe`，由仓库锁定依赖及 postgres profile 装配。PostgreSQL 集成测试连接一次性本机实例（合成测试账户和隔离数据库），其余用例使用仓库测试替身或 SQLite。没有真实业务服务、真实模型授权样本或生产环境验证。

独立模块测试在测试装配中临时绑定到现有 Dispatcher，不能代替 T1f 合入后的生产切换验收。实际生产路径的现有 PG 矩阵通过，尚未包含这次提取模块的真实生产接管。路线图由最终集成方在实测后同步修改。
## 实测命令与计数（并行阶段）

以下以同一 worktree 的 Python 调用 `scripts/dev.py`。命令组有重叠，计数不能直接相加。

| 检查 | 实测结果 |
| --- | --- |
| `check all` | Ruff lint、format 和 mypy 全通过 |
| `test tests/test_execution/test_fixed_process.py tests/test_execution/test_versioned_handlers.py tests/test_execution/test_controller_continuation_dispatch.py tests/test_execution/test_controller_loop_dispatch.py tests/test_channel/test_chat_engine_g3_entry.py tests/test_channel/test_task_control_api.py tests/test_services/test_scheduling/ -q -rs` | 181 passed |
| `test tests/test_execution/test_harness_platform_migration.py tests/test_execution/test_harness_entry_migration.py tests/test_execution/test_harness_acceptance_matrix.py tests/test_layering_domain.py tests/test_layering_entry_imports.py -q -rs` | 78 passed |
| 配置隔离 PG 的 `HECATE_STEP6_POSTGRES_URL` 后，`test tests/scenarios/test_fixed_process_pg.py tests/scenarios/test_schedule_ownership_pg.py tests/test_execution/test_agent_child_postgres_matrix.py tests/test_execution/test_entry_contract_pg_e2e.py -q -rs` | 37 passed，0 skipped |
| `test tests/test_execution/test_attended_edge_wait.py -q -rs` | 5 passed |
| `test tests/test_execution/test_fixed_process_version_recovery.py -q -rs` | 1 passed |
| `test tests/test_execution/test_unified_entry_execution.py tests/test_execution/test_attended_edge_wait.py -q -rs` | 当时版本 5 passed，后增补 edge 负例已单独复跑 |
| `test tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_scheduling_migration.py tests/test_channel/test_task_control_api.py::test_event_entry_deduplicates_and_rejects_conflicting_or_spoofed_identity tests/test_services/test_scheduling/test_executors.py::test_agent_cron_trigger_deduplicates_across_restarts -q -rs` | 调度及事件新增用例 4 passed，初次 edge fixture 修正后已单独全绿 |
| `test tests/test_channel/test_chat_engine_g3_entry.py -q -rs` | 最终新增历史兼容用例后 19 passed |
| `test tests/scenarios/test_m1t5a_zero_plaintext_persistence.py tests/scenarios/test_m1t5a_source_scopes_lifecycle.py tests/scenarios/test_m1t5b_end_cloud_handoff.py tests/scenarios/test_m1t5b_cross_person_skill_reuse.py tests/scenarios/test_m1t5b_cost_and_evidence_provenance.py tests/scenarios/test_m1t5b_adversarial_pairs_report.py tests/scenarios/test_autonomous_baseline_report.py --basetemp <short-external-temp> -q -rs` | 134 passed |

M1 首次使用 Sandbox 默认过长 Windows 临时路径时，部分长文件名创建失败。缩短为仓库内路径又触发已有模型实验的外部报告目录规则。最终改用 `C:\Users\pc\AppData\Local\Temp\m2b-f5c2a4` 作为短外部临时目录复跑整组，全部通过。未调整测试规则或生产路径。


### G3 最终接线的模型参数兼容缺口

历史 Chat direct 循环直接将请求的 `temperature`、`max_tokens` 以及模型供应商配置的 `timeout`、`num_retries` 传给 LLMService；旧 Controller Entry 与 Deep Agents Entry 均只传递 model 标识等现有字段，未在同一入口契约中完整冻结并传递这组可选参数，关闭 direct 循环后首次进入共享 Controller 的请求也会受到此限制。普通无平台工具的 LLM 直连仍传递这些字段。本轮没有跨 T1f 所有权修改 controller_entry.py、harness_entry.py 或 Harness 绑定。最终集成须增加受信的模型选项参数从 EntryExecutionService 进入运行时模型调用配置及预算估算，再将适用配置绑定到持久化 Harness Run，确保恢复使用原配置，验证两种后端在门开启、关闭、流式与非流式请求下的行为一致。相应接口测试应扩展 `tests/test_channel/test_chat_engine_g3_entry.py` 和 `tests/test_execution/test_harness_entry_migration.py`。此缺口保留于 D19/D25 与 G3 最终关闭条件。
此外，旧 direct 非流式响应读取 provider 的实际 `LLMResponse.usage`，当前 Controller Entry 的结果对象使用空 usage，兼容响应仍有 OpenAI usage 字段但会按当前已有行为填零。最终接线须验证两种共享后端的已计量 token 到响应 usage 的投影，尤其是新切换的旧 direct 客户端。
### P1 · 旧 direct 历史的完整事实边界

旧 direct ActionClaimModel 的 invocation key 已包含工作区、主体指纹、会话及调用事实的散列，但没有可反查的会话字段及原始工具调用上下文。当前历史恢复仅在客户端提供旧回合时按原调用身份读取已确认收据，遇到显式 pending、缺失收据或损坏历史已实测 fail closed；客户端完全省略旧回合时，平台不能仅凭 direct 标记确认该会话没有未决动作。最终接线必须为旧 direct 会话核验可信的完整调用历史，或在完整性无法验证时阻断进一步受控动作，并测试缺失历史情况下的未知外部写入零重复。此项为 D22/G3/最终发布阻塞，当前不宣称旧 direct 生产会话完整迁移验收通过。
宽范围回归 `test tests/test_execution/ tests/test_api/ -k "child or chat or entry or schedule or wait" --basetemp <short-external-temp> -q -rs` 最终在允许本机 TCP 测试的环境执行（`C:\Users\pc\AppData\Local\Temp\m2b-wide-d6e1ca`），548 passed、28 skipped、2821 deselected、0 failed，耗时约九分钟。跳过项为未设置 PG URL 的 Agent Child、审批决定、Builtin continuation、入口 e2e、workflow child adapter，以及需专用已迁移 Slack 观察数据库的用例。上述任务书指定的 PG 四文件已在单独配置 PG 的矩阵执行，37 passed、0 skipped。首次 sandboxed 矩阵在 real TCP 测试附近未完成，最终完整复跑为准。

新增独立用例合并复跑 `test tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_unified_entry_execution.py tests/test_execution/test_scheduling_migration.py tests/test_execution/test_fixed_process_version_recovery.py tests/test_channel/test_task_control_api.py::test_event_entry_deduplicates_and_rejects_conflicting_or_spoofed_identity tests/test_services/test_scheduling/test_executors.py::test_agent_cron_trigger_deduplicates_across_restarts -q -rs`，13 passed。
最终兼容微调后，`test tests/test_execution/test_entry_routing.py tests/test_execution/test_attended_edge_wait.py tests/test_channel/test_task_control_api.py tests/test_services/test_scheduling/test_executors.py -q -rs` 51 passed；最后一次代码全检查 Ruff lint/format、mypy 0 错误。
## 独立复评问题修订及复验

### 身份与历史收据

Agent/Channel 入口的服务端已解析 Agent 是唯一身份来源，URL 对应的 Agent 不再被请求体的 `agent_id` 覆盖。共享入口的模型 Persona、SkillLoader、工具装配、治理主体和工作区使用同一已解析身份。Raw Chat 的 body Agent ID 先进行当前工作区成员授权和同工作区活跃 Agent 查验，系统范围的特权按既有认证上下文处理；Raw Chat 自身仍保留请求指定 model 和客户端工具调用协议，body Agent 仅提供已验证的技能上下文，不因此启用其平台执行工具。非系统、无工作区成员角色和跨租户对象均拒绝。

`legacy_chat_recovery.py` 按收到的完整旧回合查验所有声明的调用，包括自报已完成的 tool role。参数必须是严格 JSON 对象；拒绝畸形参数、重复键、非有限数字、缺失或重复调用 ID、孤立 tool role、与接受回合不匹配及重复的工具结果。每个调用按原逻辑 ID（含回合计数和前序消息摘要）及兼容旧 ID 查询权威 receipt，已确认内容必须与收到的 tool 消息完全一致；不一致、未确认、未知或授权绑定冲突进入 needs_review，不向模型投递伪造结果或派发新动作。Agent 平台工具后续被移除时，已有 direct 会话仍经此次历史核验。此前记录的「客户端完全省略旧调用历史、无法枚举其未决 claim」P1 仍待最终联调处理；新 Controller 过程中产生的调用与旧 direct 账本的迁移标记归属也须在可信历史完成后统一收口。

### Agent cron 准入、旧计划处置及恢复

采用实际注册的 AgentExecutor 的准入方法。新建、更新、显式恢复、调度所有者恢复既有 job 和实际 fire 前，核验计划自身工作区、同租户活跃 Agent、唯一 builtin/in_process 默认 deployment、deployment 自身工作区、活跃的对应版本和执行 principal，以及 postgres durable backend。缺少条件的新计划可以保存管理信息，但立即处于 ERROR/disabled，不注册执行 job；已有 active 计划在 owner reconcile 时同样持久转换为 ERROR/disabled，并撤销旧 job。写入保留字段 `execution_config.durable_dispatch_blocked`，包括具体 reason 和原 next-run cursor。保留原 schedule ID、已持久化触发结果及历史记录，清空 active next_run_at 以避免重复尝试。该标记属于服务器写入事实，外部配置不能伪造。实际运行时的再次准入用于覆盖 owner reconcile 和 callback 之间的条件变化。

恢复方式为先创建或修复对应 Agent 的受信 deployment、版本、principal，并配置 postgres durable backend，然后使用既有 schedule resume 操作重新核验和清除 blocked marker，恢复 enabled/ACTIVE 并计算下一计划触发时间。原 trigger/Task/Run 历史保留，已提交的旧火次仍由 durable trigger identity 去重。历史组织级行若不足以证明工作区归属则停留在可处置 ERROR，需要经可信维护确认并补齐所属 workspace；不猜测归属或将火次回落为直接执行。普通 stub profile 不能提供本任务要求的跨重启保证，所以 Agent cron 明确处于可恢复的 blocked 状态。

已具备准入前置条件的旧计划无需重建。本轮独立测试使用真实 APScheduler 注册旧 `hecate.ops.scheduling.manager:_cron_job` 字符串引用，owner reconcile 保留同一个 job ID、原 func reference 和原 next-run cursor；真实 APScheduler fire 经 listener、Manager、AgentExecutor 与 TaskControlService 入队持久 Task，保留既有成功历史行。同一火次重放没有第二个历史执行记录或第二次 Task 提交。测试隔离真实 durable store，Worker 的模型执行在该用例中按正常持久入队职责留给独立 Worker。

### HTTP 权限负例

Event 和 attended-edge HTTP 请求明确拒绝未定义字段，不能通过 body 的 user_id/subject 自行声明身份。实测无工作区、无角色、VIEWER、系统范围和跨租户访问均拒绝。错误认证回应者的已记录回流命令为 REJECTED，wait revision 和单次令牌保持原值；绑定回应者随后可完成相同等待。Event 跨租户目标不可见，伪造主体拒绝，测试中未创建额外 Task。

### 实测复验

- `test tests/test_execution/test_unified_entry_execution.py tests/test_channel/test_chat_engine_g3_entry.py tests/test_api/test_chat_regression.py tests/test_api/test_channel_publishing.py -q -rs`：60 passed。
- `test tests/test_execution/test_scheduling_migration.py tests/test_execution/test_attended_edge_wait.py tests/test_api/test_schedule_access_boundary.py -q -rs`：68 passed。
- `test tests/test_execution/test_scheduling_migration.py -q -rs`：包含真实旧 job fire 用例的版本 5 passed。
- `test tests/test_services/test_scheduling/ tests/test_api/test_schedule_api.py tests/test_api/test_schedule_access_boundary.py tests/test_execution/test_scheduling_migration.py tests/test_execution/test_attended_edge_wait.py tests/test_channel/test_task_control_api.py tests/test_execution/test_unified_entry_execution.py tests/test_channel/test_chat_engine_g3_entry.py tests/test_api/test_chat_regression.py tests/test_api/test_channel_publishing.py tests/test_execution/test_fixed_process.py tests/test_execution/test_fixed_process_version_recovery.py tests/test_layering_domain.py tests/test_layering_entry_imports.py -q -rs`：241 passed。
- 最后兼容调整后 `test tests/test_execution/test_scheduling_migration.py tests/test_services/test_scheduling/test_executors.py -q -rs`：27 passed；`test tests/test_channel/test_chat_engine_g3_entry.py tests/test_execution/test_unified_entry_execution.py -q -rs`：40 passed。
- 临时 PostgreSQL 实例上 `test tests/scenarios/test_fixed_process_pg.py tests/scenarios/test_schedule_ownership_pg.py -q -rs`：15 passed、零跳过。

以上修订保留并行阶段定位，仍未修改实际 Dispatcher 实现或 A 的 Harness/Controller 代码。模型参数、usage、完全省略的历史 direct transcript、D23/D24/D25 联合验收及真实生产场景验证仍需在 T1f 合入后处理。
