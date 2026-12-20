# M2-T2 · Durable Execution 实施及联合验收记录

## 状态与集成边界

本分支先以已合入 #445 的 `4b214c17f31f1d0bc3f9ce561aeeae753d4d3d65` 为独立准备基线。T1f 第一阶段经独立复评批准，并由 #446 squash 合入 `origin/main`；该分支以合入提交 `cdf1c677bd23cb60506add241dd202214aa1fa24` 重新 rebase，接管 Dispatcher、Controller/Harness 入口和共享模型配置边界。本轮直接执行正式生产接线后的自动化验收；真实业务、生产模型、外部端侧设备及历史运营处置仍按下方各自条件验证。

## 执行链路

- Chat 的 Agent 配置工具统一经 `EntryExecutionService.execute()`，按已记录的会话绑定和 Harness 门选择既有 Controller 或 Deep Agents。新工具会话不再走 Chat API 自有工具循环。普通无平台工具的模型直连保持 OpenAI 兼容。
- REST Task 和定时触发通过 `EntryExecutionService.submit_task()` 委派给同一个 `TaskControlService.submit()`；没有再次注册 Task/Run 或递归调用入口。
- `POST /api/tasks/events` 复用该服务，事件源、源内事件标识、认证主体和工作区共同确定幂等身份。相同事件签名的重投递返回原 Task/Run，冲突请求拒绝。普通提交不能占用保留的 `event:` 身份。
- 历史 direct 会话保留服务端归属及原 ActionClaim，无法证明所有历史调用完整性时持续处于 `needs_review`，禁止新的执行。客户端省略历史或提供部分乃至已确认的单次收据均不能解除该状态。旧独立循环移至测试对照模块，已有 engine/harness 绑定和正常新会话继续沿用。
- 调度经 `execution/scheduling/` 运行，固定处理函数和 Agent cron fire 都使用持久化入口，独立 fire 使用其计划标识及实际触发时间确定幂等身份。不开启持久后台的 cron Agent 执行明确失败。无 fire 标识的历史直接调用保持旧入口兼容。

## Dispatcher 职责提取

| 模块 | 生产职责 |
| --- | --- |
| `dispatch_lifecycle.py` | 新尝试、原决策链/固定过程恢复、终态和引擎会话识别、结果与事件投影、交互 Harness 原 Run 接管及对账 |
| `dispatch_waits.py` | 补件、定时、Agent Child、审批、Attended Edge Wait 的泊车及已经完成的子任务唤醒 |
| `dispatch_orchestration.py` | 主派发路由、固定过程、业务步骤和 Child Run 编排、回调、预算切片及共享自主执行入口 |

三个模块由正常生产 `PlatformTaskDispatcher` 绑定和调用，保留原方法签名、异常类型身份、Worker/TaskControlService 兼容入口；移除旧类中的重复实现以及验收 fixture 的运行时方法替换。原 Run 恢复及 entry-owned 任务的持久状态仲裁归 lifecycle，主派发顺序及固定流程/父子编排归 orchestration，等待及回流归 waits。Dispatcher 负责 Worker 适配、执行上下文、授权与共享组装。T1f 的自主执行函数 `_select_harness_dispatch`、`_execute_harness`、旧 `_execute_controller` 及其字段来源、纠正、权限和补件辅助逻辑保留在原类中，避免拆断已接受决策、同 Run 检查点和执行预算边界。当前三个生产模块和原类以 typed owner 组合，并经直接 Worker 接线验收。

## 等待与 attended edge

沿用现有 durable state 的 `WAITING_INPUT` 与 `PROVIDE_INPUT`、wait token、expected revision、租约和 `expected_wait` CAS 方案。新契约的 kind 为 `attended_edge_wait`，由可信版本化 Handler 的 `FixedProcessContext.await_attended_edge()` 声明。请求的 Task/Run、Step、request ID、授权回应者、预期 JSON Schema、绝对截止时间随 wait contract 持久化，结果回流使用独立的版本化 payload，提供结果引用、内联内容及 canonical digest。原 Run 下恢复时重新校验原契约和持久结果，未验证的结果不能视为成功。

`POST /api/tasks/{task_id}/attended-edge-result` 在任务可见性之后执行 EDITOR 权限门，由认证主体填写 issuer。同时验证原请求绑定、主体、结果引用和内容完整性，消费仍走原 wait token/revision CAS。普通 provide_input 不能冒充回流；其他租户、错误主体、旧 token、错误修订、内容损坏以及已消费请求不得重唤醒。一条命令的原 receipt 可重复读。超期使用现有 InputWaitExpirer 的同柄 CAS 收敛，失败和取消保留真实结果。

该协议无需新增数据库列或迁移，已有 wait 记录依旧按原 kind 读取。当前通用协议仅支持平台固定处理函数，受管客户端及真实跨环境交接留给 M4。结果引用为回流者的持久化引用，当前完整性验证针对提供的内联内容，不宣称已访问外部结果系统。

Handler 上下文接线以及精确 deadline 泊车由生产 orchestration/waits 模块执行。原六项显式生产验收迁入默认收集的 `test_attended_edge_wait.py`，覆盖原 Run、授权、过期、并发、失败、取消及重复回流。

## 固定过程和 Child Run

固定过程沿用 VersionedHandlerRegistry、HandlerBinding、resolve_pinned_binding、FixedProcessContext 和受控 Action Ledger。真实 Dispatcher 在 v1 已泊车审批的情况下发布 v2，使用原 Run 恢复 v1；相同审批 command 重放返回原回执，下游计数及 Ledger 均为一次，新提交可使用 v2。缺失或不一致的 pin 继续沿用原拒绝语义。Child 编排继续使用现有父子身份、权限交集、预算预留/消费/释放、提交租约围栏及 verified callback；生产编排统一使用新职责模块；与 Harness 自主执行共同保留原父子关联和受控动作账本。

## 调度迁移

原 `ops/scheduling/` 模块保留兼容导入指向相同模块对象，避免两套 scheduler owner 和 executor registry。APScheduler 的历史 `hecate.ops.scheduling.manager:_cron_job` 与新 `hecate.execution.scheduling.manager:_cron_job` 解析至同一可调用函数。旧 `python -m hecate.ops.scheduling.upgrade --mapping FILE` CLI 转发给新实现。原 owner、触发账本、并发配额、历史回填和 graph-era retirement 逻辑迁移至 execution domain。Agent cron fire 和固定步骤使用相同触发幂等身份，跨重启重复 fire 保留原 Task/Run，不同 fire 单独入队。

## 并行准备阶段的验收与验证（历史记录）

以下为 T1f 合入前的原始证据与当时尚未完成的条件；最终生产接线结果见文末。

| 编号 | 并行阶段证据/状态 |
| --- | --- |
| D01 | 新职责模块已准备，生产 Dispatcher 替换待 T1f 合入 |
| D02–D04 | 原调用入口保留；提取的固定处理函数恢复/终态接线与既有 PG 租约、Worker、尝试测试已通过，联合接线待完成 |
| D05–D07 | 原补件、审批、Timer Wait 回归覆盖；新 waits 模块原有逻辑接管待完成 |
| D08–D09 | `test_attended_edge_wait.py` 独立测试装配验证原 Run、权限、过期、并发、失败、取消及重复回流；`acceptance_attended_edge_production.py` 直接验证正式入口，目前尚不能泊车，生产接线待完成 |
| D10–D12 | `test_fixed_process_version_recovery.py` 独立模块实测和既有 PG 固定流程矩阵通过 |
| D13–D15 | 既有 Agent Child PG 矩阵通过，新的 orchestration 生产接线和联合回归待完成 |
| D16–D18 | 调度迁移、旧 APScheduler 引用、独立火次、重复火次、PG 所有权及配额证据 |
| D19–D21 | Chat API 独立循环移除、REST 委派及 SSE 路径回归；P2-02 两引擎模型参数及 usage 生产验收待最终接线 |
| D22 | P1-03 已登记历史 direct 会话无可信完整调用清单时持续阻断执行，未知写入零重派发；可恢复历史的可信完整资料及处置仍待运营验收 |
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

旧 direct ActionClaimModel 的 invocation key 已包含工作区、主体指纹、会话及调用事实的散列，但没有可反查的会话字段及原始工具调用上下文。平台不能仅凭客户端提供的旧回合或单次已确认收据确认该会话没有其他未决动作。新复评确认客户端省略历史后可绕过原检查。已按下述 P1-03 修订在共享入口以持久会话归属阻断此类执行。
宽范围回归 `test tests/test_execution/ tests/test_api/ -k "child or chat or entry or schedule or wait" --basetemp <short-external-temp> -q -rs` 最终在允许本机 TCP 测试的环境执行（`C:\Users\pc\AppData\Local\Temp\m2b-wide-d6e1ca`），548 passed、28 skipped、2821 deselected、0 failed，耗时约九分钟。跳过项为未设置 PG URL 的 Agent Child、审批决定、Builtin continuation、入口 e2e、workflow child adapter，以及需专用已迁移 Slack 观察数据库的用例。上述任务书指定的 PG 四文件已在单独配置 PG 的矩阵执行，37 passed、0 skipped。首次 sandboxed 矩阵在 real TCP 测试附近未完成，最终完整复跑为准。

新增独立用例合并复跑 `test tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_unified_entry_execution.py tests/test_execution/test_scheduling_migration.py tests/test_execution/test_fixed_process_version_recovery.py tests/test_channel/test_task_control_api.py::test_event_entry_deduplicates_and_rejects_conflicting_or_spoofed_identity tests/test_services/test_scheduling/test_executors.py::test_agent_cron_trigger_deduplicates_across_restarts -q -rs`，13 passed。
最终兼容微调后，`test tests/test_execution/test_entry_routing.py tests/test_execution/test_attended_edge_wait.py tests/test_channel/test_task_control_api.py tests/test_services/test_scheduling/test_executors.py -q -rs` 51 passed；最后一次代码全检查 Ruff lint/format、mypy 0 错误。
## 独立复评问题修订及复验

### 身份与历史收据

Agent/Channel 入口的服务端已解析 Agent 是唯一身份来源，URL 对应的 Agent 不再被请求体的 `agent_id` 覆盖。共享入口的模型 Persona、SkillLoader、工具装配、治理主体和工作区使用同一已解析身份。Raw Chat 的 body Agent ID 先进行当前工作区成员授权和同工作区活跃 Agent 查验，系统范围的特权按既有认证上下文处理；Raw Chat 自身仍保留请求指定 model 和客户端工具调用协议，body Agent 仅提供已验证的技能上下文，不因此启用其平台执行工具。非系统、无工作区成员角色和跨租户对象均拒绝。

`legacy_chat_recovery.py` 可按收到的旧回合查验所有声明的调用，包括自报已完成的 tool role。参数必须是严格 JSON 对象；拒绝畸形参数、重复键、非有限数字、缺失或重复调用 ID、孤立 tool role、与接受回合不匹配及重复的工具结果。每个调用按原逻辑 ID（含回合计数和前序消息摘要）及兼容旧 ID 查询权威 receipt，已确认内容必须与收到的 tool 消息完全一致。该方法保留为只读历史核对能力。单次收据的核对不足以证明会话完整性，后续修订已经从执行准入中移除此调用。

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

以上既有修订保留并行阶段定位，仍未修改实际 Dispatcher 实现或 A 的 Harness/Controller 代码。

## 新一轮独立复评修订

### P1-03 旧 direct 会话完整性

历史 ActionClaim 的 key 单向散列且旧 Chat API 缺乏可枚举的服务端完整调用清单。即使收到的每条旧调用均有真实完成收据，也无法证明不存在省略的未知副作用。使用现有服务器记录的 `SessionModel.metadata_.chat_execution_path=direct` 作为可信旧会话事实，在 `EntryExecutionService` 实际运行模型之前进入历史完整性检查。首次拒绝时锁定当前会话的数据库行，验证工作区和 Agent 归属，使用既有独立 registry session factory 提交 `chat_legacy_history=needs_review` 后拒绝执行。原 direct 标记、其他元数据及历史 ActionClaim 不变。后续入口按同一持久事实拒绝，不以客户端 transcript、替换收据或切换 rollout 为准；原路由兼容记录也不得清除 review 标记。无权归属的会话不写标记。没有平台工具时同一旧 direct 会话仍被拒绝，防止通过撤下工具配置绕过检查。新 session ID 和未处置的正常 engine/harness 会话保持原入口行为。

已经登记的 direct 会话保持停止直至能从授权运营资料建立可信的完整调用依据。现有受信存储无法支持逐会话枚举旧 claim，未注册 Session 行及未记录 path 的历史匿名或客户端自管 ID 也无法与实际新会话可靠区分。此次保留旧 claim 和已知历史归属。D22 的历史省略重复派发反例已修复，生产历史归因、可信完整历史建立和授权处置仍是后续验收条件。

### P1-02、P2-02 正式接线验收准备

- `test_attended_edge_wait.py` 将已有场景提取为同一组可重用断言。准备套件继续装配已提取方法；显式执行 `test tests/test_execution/acceptance_attended_edge_production.py -q -rs` 则使用正常 Worker 与真实 Dispatcher，不替换生产方法，覆盖泊车、原 Run 重启恢复、过期、并发回流、失败、取消及 HTTP 权限。当前分支显式实测 6 failed，全部在初始泊车断言失败，错误为 `fixed process host does not support attended edge waits`。准备套件实测 6 passed。待 T1f 合入后的正式生产接线必须使这 6 个真实入口用例全部转绿，并把生产入口作为常规验收。
- 显式执行 `test tests/test_channel/acceptance_chat_model_contract.py -q -rs`，实际两种引擎各自的同步及 SSE 请求走真实 Chat API、共享 Entry 和 RuntimePort，模型返回可核实的 7/4/11 token usage，且每次请求两个模型回合、一次工具调用。期望每轮统一传递 `temperature=0.31`、`max_tokens=123`、服务端 provider 配置的 `timeout=13`、`num_retries=2`；请求体中伪造的 timeout/retry 不影响 provider。同步响应聚合为 14/8/22，SSE 请求使用 `stream_options.include_usage` 时在结束前收到同一累计 usage。第五例使用真实本地 SQL DurableStore 运行 Deep Agents，并检查持久 Run binding 的白名单 `model_options`。已逐例实际运行，4 个预览组合均缺失四个模型参数（同步 usage 全零，SSE 无 usage）；持久例实际产生 Harness binding，但缺少冻结的 model_options。这些是 P2-02 的当前未通过证据。最终接线仍须验证接管同一 Run 时原冻结参数保持，以及预算估算与实际 provider usage 的关联。

上述两个 `acceptance_*.py` 文件为正式接管后的显式验收入口，采用专门文件名。使用 `pytest --collect-only -q tests/test_channel tests/test_execution -k 'test_shared_tool_chat_model_options_and_usage or test_attended_edge_production_dispatch'` 实测未收集这两个显式入口（1583 deselected）。它们应在接管后通过并纳入默认测试。目前仍遵循 A 持有 Dispatcher、Controller/Harness 文件及字段来源保护文件的边界。D19–D21、D23–D25 与实际生产接线、联合验收及路线图更新待 T1f 合入。

### P1-03 复验证据

SQLite HTTP 回归使用旧 direct 测试对照调用链、真实 GovernedToolRegistry 和 SQL ActionClaim，受控 `write_file` 下游实际执行一次后丢失响应，权威 claim 留在未完成状态。覆盖首请求已有待确认消息后省略、首请求即省略、首请求为 SSE 时省略和仅有真实已确认收据的历史。非流式拒绝为 HTTP 409 `needs_review`，SSE 发出同类错误及 `[DONE]`。新的请求数据库 session 与重建的 worker 本地 event/checkpoint store 均读取同一持久 `needs_review`。重试前后 claim 的 ID、invocation key、completed 及 result 一致，下游执行总数始终为一次，拒绝阶段模型调用数为零。工具撤下后请求伪造 metadata 也不能解除。共享 MCP-style Entry 和新工作区/Agent 错配负例拒绝历史执行，其中不匹配主体不写 marker。正常新 ID 的工具会话仍完成一次调用。

PostgreSQL 16 实测 `test_entry_contract_pg_e2e.py` 新增一项并发回归。两个 HTTP 请求使用同一个历史 UUID 的不同字符串大小写，绕开同进程内按字符串分配的会话锁，产生独立的请求事务；一个携带未知历史的请求返回 409，另一个首次省略历史的 SSE 请求返回 `needs_review`。从全新数据库连接读取同一会话的 review 标记、原 direct 归属及无关 metadata，并校验跨连接的原 action claim 未改动。整个受控历史写入场景的真实下游计数为一次，两个后续入口模型调用为零。

| 实际执行命令（本 worktree Python 调用 `scripts/dev.py`） | 结果 |
| --- | --- |
| `test tests/test_channel/test_chat_engine_g3_entry.py tests/test_execution/test_entry_routing.py tests/test_execution/test_unified_entry_execution.py tests/test_execution/test_entry_service.py tests/test_execution/test_harness_entry_migration.py tests/test_channel/test_loop_stop_semantics.py tests/test_execution/test_attended_edge_wait.py -q -rs` | 116 passed，0 failed，0 skipped |
| `test tests/test_api/test_chat_session_state_wiring.py tests/test_api/test_chat_regression.py tests/test_api/test_chat_path_a_guardrail.py tests/test_api/test_chat_event_store_wiring.py tests/test_channels/test_channel_entry_points.py tests/test_a2a/test_server/test_executor_entry.py tests/test_mcp/test_agent_chat_entry_parity.py tests/test_services/test_mcp_server.py tests/test_execution/test_entry_contract_closure.py tests/test_execution/test_entry_registration_durability.py tests/test_execution/test_entry_review_regressions.py tests/test_layering_entry_imports.py tests/test_layering_domain.py -q -rs` | 140 passed，0 failed，3 skipped（两项 PostgreSQL MCP 用例见下行单独复跑，系统不允许创建 symlink 一项） |
| 隔离 PostgreSQL 16 实例设置 `HECATE_STEP6_POSTGRES_URL` 后 `test tests/test_execution/test_entry_contract_pg_e2e.py -q -rs` | 8 passed，0 failed，0 skipped |
| 同一隔离实例 `test tests/test_mcp/test_agent_chat_entry_parity.py -k protocol_denial -q -rs` | 2 passed，0 failed，0 skipped（4 deselected） |
| `check all` | Ruff lint/format 及 mypy 891 个源文件无错误 |

上述结果为工程测试和受控服务双重验证。显式正式验收入口的预期失败单独列于 P1-02/P2-02，未计入通过测试，也未据此关闭 G3。真实生产历史任务、下游服务与模型调用费用仍未验收。

### 独立事务持久化复评补充

进一步复评在真实 MCP protocol 上发现，原共享入口将 review 标记 flush 到请求 session 后抛出终止信号；MCP 捕获错误并关闭请求 session、IM adapter 异常退出时都可能回滚该写入。已登记的 direct 路径仍阻断重派发，但 review 状态不能供其他 worker 持久读取。

本次修复在可信请求 session 识别 legacy 路径或 review 状态后，通过既有 `registry_session_factory` 独立读取、加锁、复核当前行的工作区及 Agent 归属并提交标记。marker 事务在 `needs_review` 终止信号抛出和 Task/Run 注册新写入之前完成，后续沿原终态事件与投影路径记录失败。拒绝过程不会提交 caller 的其他数据。显式未配置独立 factory 的兼容/内存执行继续沿用 caller 事务和 direct 保守检查；无法写入 review marker 的真实数据库异常停止执行。正常新 session 和已迁移的路径无需为 review 打开 registry 事务，原有 correlation fail-open 行为保留。

新增真实 MCP protocol 回归，在已持久化 direct 会话的首次 MCP 拒绝及首次 IM 实际 adapter 拒绝之后，使用新的数据库 reader session 查到已提交的 review marker 与保留的原元数据；再次通过 MCP 重试无模型或工具调用。新增 PostgreSQL 反例在 caller transaction 已 flush 其他 Agent 行之后执行 review 拒绝，独立 marker 和 `needs_review` 终态投影仍提交，caller rollback 后那个 Agent 行不可见。另有 registry 故障反例证明新 session 保持 fail-open correlation，旧 direct 则停止且零模型、零工具执行。

| 实测命令 | 结果 |
| --- | --- |
| `test tests/test_execution/test_entry_routing.py tests/test_channel/test_chat_engine_g3_entry.py tests/test_execution/test_entry_service.py tests/test_execution/test_entry_registration_durability.py tests/test_mcp/test_agent_chat_entry_parity.py -q -rs` | 69 passed，0 failed，2 skipped（MCP PostgreSQL 专用负例） |
| `test tests/test_execution/test_entry_contract_pg_e2e.py tests/test_mcp/test_agent_chat_entry_parity.py -q -rs`（隔离 PostgreSQL 16） | 17 passed，0 failed，0 skipped |
| `check all` | Ruff、format、mypy 检查均通过 |


## T1f 合入后的最终接线

### P1-02 · 正式 Dispatcher

原六项 attended edge 生产验收均改为标准 pytest 收集的正常派发入口，真实 Worker 及固定处理函数在独立 SQLite durable store 上执行。包含待授权回应者、错误身份与回流摘要、令牌并发 CAS、期限、取消、失败及重启后的原 Run 回复。取消、审批、定时及 Child Run 的既有事实边界仍由原 ledger、wait contract、revision 和租约围栏核验。固定流程版本恢复不再以测试 fixture 替换方法。独立复评另发现正在运行的 Handler 已收到 CANCEL、随后请求 attended edge 时，以及绝对期限在首次泊车前已过时，旧路径将结构化 stop 当作 Worker 重试错误。现在固定流程仅对取消与 attended edge 期限这两个明确 stop 收敛终态，先保留既有未知动作账本的核验，再按同一 Run 提交取消/失败，实际取消命令在持久状态转换中消费为 APPLIED。原两个独立反例及新增生产用例验证原 Run 投影、无错误重试、无等待记录、零写入；其他治理终止仍沿原路径。

### P2-02 · 模型参数、预算和实际 Usage

Agent 和通用 Chat OpenAI 兼容请求共同接受 `temperature`、`max_tokens` 和可选 `stream_options.include_usage`。Chat 使用已解析 model 的服务端 provider 配置读取 `timeout`、`num_retries`，仅四个受信模型选项经同一 RuntimePort 配置进入 Controller / Deep Agents 模型调用。客户端请求体中伪造的 timeout/retry 不改变服务端设置；预算按真实模型输入和 `max_tokens` 使用既有模型预算门禁。七项正常收集的 HTTP 验收实际启用现有预算门及 1000 token 的内存账本，默认 4096 token 预留会超限而拒绝，测试真实请求模型参数为 123，供应商两轮各返回 7/4/11 token，累计返回 14/8/22，预算扣减恰为 22。SSE 仅在 opt-in 时发送最终 choices 为空的 usage 汇总，随后发送 `[DONE]`；默认 SSE 不增加 usage 汇总。同步 Schema 修复轮仍独立只修最终文本，并累计该轮真实 usage。

Controller Entry 的模型配置进入已接受决策的 frozen model snapshot，流式 port tee 汇总每轮真实 provider usage。新交互持久 Harness Run 冻结 `harness_binding.model_options`（包括明确无可选参数的空对象）。原已持久绑定如果没有该字段，按旧默认模型配置恢复，不得在同一 Run 中加入新配置。申请同一 Run 的新配置漂移，在绑定核验及模型调用之前拒绝。Worker 接管使用原冻结参数，复用 T1f 的 fenced `DurableHarnessMetrics` 和模型调用准入，在原 Task 上累计实际已报告 token；历史没有已计量事实时不能反推之前的 usage。审批接管矩阵的旧字段及冻结新字段组合覆盖批准、拒绝、撤权及等待持久化失败；成功组审批前两轮实际累计 22 tokens，接管原 Run 后三轮累计 33 tokens、三次调用、业务写入一次；同 Run 漂移负例不新增模型调用、持久 revision 或动作。

### D23 联合验收发现的 Agent Child Harness 缺陷

实际跨入口样本发现 Harness 网关曾查找不存在的 `agent_child_acceptance` 字段，而生产工具返回 `status=agent_child_accepted`、`call` 的标准信封。网关改用现有 `agent_child_acceptance()` 解析器，将真实委派工具的 `call_id` 与本动作的实际 execution ID 一致性作为泊车条件；已确认回流不会重新泊车。Harness 的等待信号补齐原平台 Run ID，以满足既有 `verify_child_call` 审核回流的身份条件。正确、错工具、错动作 ID、旧错误信封和已确认动作的定向用例均实际执行，Child Run 的原授权、预算、幂等和回流门禁继续生效。另在同业务未知回执联合验收发现，交互 Harness 原本将后端结构化 governed_stop 当作普通 RuntimeError 并把 Task 置为 failed。现通过共用的失败映射将结构化 stop_category=governed_stop 收敛为对账，API 使用既有 typed stop，持久 Task 与原 Run 投影同步，入口所有者丢失时 Worker 从 durable backend run record 镜像同一事实。同步成功的持久 Task 也保留 backend 实际 usage。交互 stop 仍使用原 `hecate.entry.terminal/0` 的 `state=failed`、`stop_category=harness_governed_stop`，同步与流式均以原 Run 投影的 reconciliation_required 表达需对账的持久事实。复评补充确保原 Run 的对账投影在 Registry 行锁内读取并判定，已建立的成功、失败、取消或对账投影对晚到 owner 的 stop 保持吸收，拒绝再次追加 terminal envelope。三项预置不同终态的反例均验证投影与原持久事件不变。

### D23 · 相同业务样本的六入口联合工程验收

同一个受控库存报告写入请求，经真实 Chat 同步、Chat SSE、REST Task、Schedule、Event 与 Child Run 六条正常生产入口执行，统一提供 `{"answer":"report saved"}`。测试使用真实 `write_file` 的工具注册、受控治理、实际调用账本和 Task/Run 持久化，替换确定性模型 provider 和外部写入方法以记录真实调用边界。每条路径均为同一业务参数、真实下游写入一次、Action Ledger 成功且 Task/Run 与工作区绑定；REST、Event 和 Schedule 相同身份重投返回同一 Task/Run。Child Run 真正派发到授权目标，父任务等待直到受信子任务结果、一次验证回流修订唤醒，原 Run 恢复得到相同交付，并核对原 initiator 和授权范围。SQLite 及隔离 PostgreSQL 两组均实际六项成功交付全通过。另将同一个受控写入的真实下游响应丢失注入非流 Chat、Chat SSE 和 REST Task：三入口均发生一次不可确认写入，Actual Action Ledger 保留待对账事实，任务进入 RECONCILIATION_REQUIRED，重建的 Worker 禁止重新派发且原 Task/Run 关联可查。Chat 非流使用既有 409 结构化错误，SSE 输出对应错误和 [DONE]，Run 投影明确 reconciliation_required。REST 同业务成功路径验证实际收件箱投影，受控动作事件与其 Task/Run/Action Ledger 一一相关。六项成功和三项未知对账合计九项，SQLite 与隔离 PostgreSQL 均通过。其他失败、取消和等待恢复行为由本节列出的定向生产回归覆盖，生产业务提供者仍需独立验证。

### 最终验收矩阵

| 编号 | 本轮工程证据与结论 |
| --- | --- |
| D01 | 实际 Dispatcher 组合三个模块，兼容方法和异常身份，删除测试替换及重复生产实现 |
| D02–D04 | 原 Worker/TaskControlService、运行尝试及租约 PG 回归通过；同 Run 审批及接管冻结配置/历史链通过 |
| D05–D07 | 持久补件、一次审批、定时及中断恢复定向与联合回归通过 |
| D08–D09 | 正式八项 attended edge 自动收集通过（含 Handler 运行中取消及首次泊车前已过期两项独立复评反例），授权、竞争回流与重复/失败/取消证据 |
| D10–D12 | 实际固定过程独立运行与 v1 原绑定恢复；同审批重复消费、受控动作账本及写入一次 |
| D13–D15 | Agent Child PG 矩阵、授权交集、预算及持久回流验证 |
| D16–D18 | 调度 owner、独立触发身份、旧 APScheduler 兼容、真实历史 fire、并发及额度 PG 验证 |
| D19–D21 | 共用 Entry/TaskControl，七项模型选项/Usage、原 G3、REST 和 SSE 回归通过 |
| D22 | 已知 direct 会话持久 needs_review 与未知旧写入零重派发继续通过；真实历史完整资料及运营处置仍待完成 |
| D23 | 同一业务样本，SQLite/隔离 PostgreSQL 各九项（六入口成功、三入口未知回执）；下游写入、事件与账本、原 Run、重投、对账和交付一致 |
| D24 | T1f 平台无进展、交付纠正、旧决策链、字段来源及 T1e 报告/安全/交接/计量回归通过；Runner 离线 wheel X01/X02 亦通过；Runner X03 和 F24 生产验证仍待完成 |
| D25 | 生产 Chat 工具调用经共享入口，D23 六入口、D24 T1f 联合验证、原 direct 安全回归及 P2-02 全通过，G3 工程验收关闭 |
| D26 | M1 可用确定性用例组 134 passed；真实授权业务、模型和外部环境仍待生产复跑 |

### 本轮实际验证

以下命令以本 worktree 的锁定 `.venv/Scripts/python.exe` 调用 `scripts/dev.py`，并使用互不重叠的短路径临时目录；各组存在重叠，计数不累计。

| 测试范围 | 实测通过 |
| --- | --- |
| `test tests/test_channel/test_chat_model_contract.py tests/test_channel/test_chat_engine_g3_entry.py tests/test_channel/test_loop_stop_semantics.py tests/test_execution/test_harness_entry_migration.py tests/test_core/test_model_budget.py tests/test_core/test_runtime_port_cost.py tests/test_execution/test_entry_service.py tests/test_execution/test_entry_routing.py tests/test_execution/test_entry_contract_closure.py tests/test_execution/test_entry_registration_durability.py tests/test_execution/test_entry_review_regressions.py tests/test_api/test_chat_session_state_wiring.py tests/test_api/test_chat_regression.py tests/test_api/test_chat_path_a_guardrail.py tests/test_api/test_chat_event_store_wiring.py -q -rs` | 168 passed |
| `test tests/test_execution/test_fixed_process.py tests/test_execution/test_versioned_handlers.py tests/test_execution/test_fixed_process_version_recovery.py tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_scheduling_migration.py tests/test_execution/test_unified_entry_execution.py tests/test_channel/test_task_control_api.py tests/test_services/test_scheduling/ tests/test_api/test_schedule_access_boundary.py tests/test_api/test_schedule_api.py tests/test_layering_domain.py tests/test_layering_entry_imports.py -q -rs` | 211 passed |
| `test tests/test_execution/test_controller_continuation_dispatch.py tests/test_execution/test_controller_loop_dispatch.py tests/test_execution/test_harness_platform_migration.py tests/test_execution/test_harness_acceptance_matrix.py tests/test_execution/test_field_provenance.py tests/scenarios/test_m2t1e_harness_security.py tests/scenarios/test_m2t1e_harness_report.py tests/scenarios/test_m2t1e_harness_handoff.py tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_accounting.py -q -rs` | 323 passed |
| `test tests/test_execution/test_harness_platform_migration.py -k harness_child_wait -q -rs` | 5 passed |
| `test tests/test_execution/test_unified_entry_cross_surface.py -q -rs`（SQLite；隔离 PostgreSQL 16 各自运行） | SQLite 9 passed，PostgreSQL 9 passed |
| 设置 `UV_OFFLINE=1` 后，`test tests/scenarios/test_m2t1e_harness_runner.py -k 'runner_migrated_strategy_records or runner_unsupported_compatibility_cases' -q -rs` | 4 passed，11 deselected |
| 终态对账及用量补充回归：`test tests/test_channel/test_chat_model_contract.py tests/test_execution/test_harness_acceptance_matrix.py tests/test_execution/test_entry_service.py tests/test_execution/test_entry_events.py -k 'shared_tool_chat_model_options_and_usage or queued_entry_claim or entry_platform_wake or correlation or terminal' -q -rs` | 26 passed，44 deselected |
| `test tests/test_execution/ tests/test_api/ -k "child or chat or entry or schedule or wait" -q -rs` | 580 passed，30 skipped，2848 deselected，0 failed |
| 独立复评后的最终定向：`test tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_fixed_process.py tests/test_execution/test_fixed_process_version_recovery.py tests/test_execution/test_entry_contract_closure.py tests/test_execution/test_unified_entry_cross_surface.py -q -rs` | 45 passed（包含两项取消/首次泊车过期和两项结构化终态信封） |
| 锁定对账投影补充：`test tests/test_execution/test_entry_contract_closure.py tests/test_execution/test_entry_registration_durability.py tests/test_execution/test_harness_acceptance_matrix.py tests/test_execution/test_unified_entry_cross_surface.py -k 'terminal or reconciliation or governed_stop or queued_entry_claim or same_report or entry_platform_wake' -q -rs` | 29 passed，38 deselected |
| `check all` | Ruff lint / format（1605 个文件），mypy（897 个源文件）零错误 |
| 本地隔离 PostgreSQL 16，`test tests/scenarios/test_fixed_process_pg.py tests/scenarios/test_schedule_ownership_pg.py tests/test_execution/test_agent_child_postgres_matrix.py tests/test_execution/test_entry_contract_pg_e2e.py -q -rs` | 39 passed，零跳过 |
| `test tests/scenarios/test_m1t5a_zero_plaintext_persistence.py tests/scenarios/test_m1t5a_source_scopes_lifecycle.py tests/scenarios/test_m1t5b_end_cloud_handoff.py tests/scenarios/test_m1t5b_cross_person_skill_reuse.py tests/scenarios/test_m1t5b_cost_and_evidence_provenance.py tests/scenarios/test_m1t5b_adversarial_pairs_report.py tests/scenarios/test_autonomous_baseline_report.py -q -rs` | 134 passed |

指定矩阵均零失败。宽范围矩阵第一次与 D23 未完成 fixture 并行执行，出现该 fixture 的三项失败，其他 572 项通过。修订 D23 后完整复跑为 580 passed/30 skipped，零失败；新增的 unknown/持久 usage 补充回归使用后续定向 26 项及最终 D23 SQLite/PG 各九项独立验收。宽范围的跳过项来自未配置 PG URL 的子任务、入口等专用矩阵及 Slack 观察专用数据库，任务书指定的真实 PG 四文件已另行执行零跳过。其余指定测试组零跳过；警告为第三方或现存 API 废弃提示及已有 collection 警告。生产边界使用隔离 PostgreSQL、SQLite 及受控业务服务，模型和受控下游调用使用确定性替身，不宣称实际生产费用、真实模型五维、F24 真正绑定生产环境或 Runner X03 已验收。AgentController 正式退役仍需全部 M2-T1 退役前置条件满足；当前保留旧 Controller 链和服务端迁移门，已登记的 direct 历史不得自动重派发。

## PR CI 补充修订

[#447](https://github.com/xueyufish/hecate/pull/447) 首轮 CI 全量平台测试记录 7 failed、8557 passed、138 skipped、1 xfailed。复验发现以下缺口，并在原 T2 分支修复：

- 已授权 Chat 的同步和 SSE 调用均明确传递服务端解析的工作区。原 Controller 路径遗漏此上下文字段，导致 S01 与 S11 的真实工具调用缺少工作区归属。两种响应形状的 G3 兼容回归新增下游工作区断言。
- 教程用例的模拟模型改为生产共享入口实际消费的结构化 `chat_stream` 及 provider tool delta 形状，保留工具公布、真实 HTTP 响应、单次工具派发和模型收到工具结果的断言。S02 更新为共享 Controller 的精确策略拒绝回执，仍要求下游调用为零。
- Delivery 恢复用例在启动真实 Outbox Relay 前，等待 Dispatcher 首次投影写入确实触发模拟失败；持久终态已提交但异步投影尚未尝试的竞争窗口不再误判。保留原 Run 恢复投影及交付收据一致性断言。

本地实际复验：场景、两种 Chat 引擎及 D23 相关测试 49 passed；教程与 Delivery 两个完整文件普通执行及 CI 同形状 xdist 执行分别 40 passed；其余 Chat API、入口契约和接线回归 85 passed。原始失败的七个测试节点在 xdist 及独立评审中均为 7 passed。共享 Ruff、format 和 mypy 检查全部通过。完整 CI 结果以修订提交对应的 GitHub Actions 为准。
