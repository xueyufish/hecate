# M2-T1f 第一阶段 · AgentController 退役准备

## 范围与当前结论

基线为已合入联合验收修复的 `4b214c17f31f1d0bc3f9ce561aeeae753d4d3d65`。本阶段补齐持久任务的无进展策略和有界交付纠正，交互入口与历史链保持原有兼容语义。工程自动化证据支持继续迁移，正式退役仍依赖真实业务和环境验收、历史在途运行清点，以及 M2-T2 的主入口收口。

## 控制器依赖与保留原因

以下跟踪路径可用 `rg -n "AgentController|ControllerEntryEngine|controller_loop" src packages tests`、`rg -n "controller_continuation|no_progress|continuation_policy" src packages` 和 `rg -n "DEEPAGENTS_HARNESS_ENABLED|CHAT_TOOL_LOOP_ENGINE_ENABLED" src` 重复获得。`controller_loop` 是现有持久任务的自主执行声明，因此标记本身也可能出现在已经迁移的调用方。

| 入口或模块 | 当前状态 | 退役处理 |
| --- | --- | --- |
| `execution/task_dispatcher.py` 的 `_select_harness_dispatch`、`_execute_harness` | 持久自主任务在迁移门开启时使用 Deep Agents，支持新策略，原冻结绑定优先 | 保留 Harness 路由、租约、等待和结果投影，M2-T2 负责派发器职责拆分 |
| 同一派发器的 `_execute_controller` 和恢复旧决策链 | 历史兼容和迁移门关闭路径 | 在途已接受决策链结束前保留 |
| `execution/task_control.py`、`task_input.py`、`channel/api/tasks.py` | 持久 REST 与补件入口 | 保留 Task/Run 身份、命令幂等和 revision 契约 |
| `channel/api/v1/chat.py`、`execution/entry_service.py`、`entry_routing.py` | Chat 和 SSE 通过 direct、engine、harness 的已记录选择兼容；共享入口存在 | T2 验证 G3 收口及历史 direct 会话续办；控制器和 direct 回退移除分别依赖此验证 |
| `execution/harness_entry.py`、`core/composition/harness.py`、`execution/harness_migration.py` | 迁移后的交互 Harness 装配及持久任务执行 | 保留待续办的原绑定、检查点和治理网关 |
| `execution/controller_entry.py`、`execution/builtin.py` | 旧交互控制器装配及迁移门关闭的内置后端 | 旧装配待入口退役，内置服务、归档历史结果继续保留 |
| `ops/scheduling/`、接入 `EntryExecutionService` 的 Schedule/MCP/IM/A2A | 入口共享，定时及事件触发持久链由 T2 迁移验证 | 保留调度所有权、历史触发、授权和回执 |
| `execution/agent_child.py`、`workflow_child.py`、`timer_wait_wake.py` | 子 Agent 和 Workflow 自主步骤以 `controller_loop` 表达任务声明 | 保留父子关联、原动作身份、授权交集、预算切片和唤醒 |
| `packages/hecate-runner/src/hecate_runner/{engine,profile,managed,durable,server}.py` | 可信 Profile 选择控制器或 Deep Agents，独立及受管 Runner 继续支持旧链 | 在正式退役前保留旧 profile 选择和已接受决策恢复；保留独立安装、旧受管协议、后继 Run 原动作认领 |
| `packages/hecate-runtime/src/hecate_runtime/agent_controller.py` | 旧推理循环与被其他执行路径使用的策略、输入 revision、纠正记录类型共存 | 拆出共享契约后才删除循环本身 |
| `accepted_decision.py`、`accepted_action_step.py`、`delivery_acceptance.py`、`tool_call_executor.py`、`action_ledger.py` | 共享持久决策、动作执行、验收及治理机制 | 长期保留 |
| `packages/hecate-runtime/smoke/`、`packages/hecate-durable/tests/`、`packages/hecate-runtime/tests/`、`packages/hecate-runner/tests/test_controller*`、`tests/test_execution/test_controller*`、`tests/scenarios/baseline/harness_comparison*` | 旧循环自包含验证、恢复契约和对照组 | 保留直至退役门禁通过；将共享契约测试迁入仍存活的模块 |
| `core/config.py` 的 `DEEPAGENTS_HARNESS_ENABLED` 与 `CHAT_TOOL_LOOP_ENGINE_ENABLED`、工作区 feature flags | 当前迁移及回退控制 | 正式退役流程才删除已不再适用的开关；旧数据读取需要继续支持 |

相关运行事实的约束见 [平台迁移](m2-t1c-deep-agents-platform-migration.md)、[控制检查点恢复](m2-t1b-deep-agents-recovery.md)、[Runner 迁移](m2-t1d-deep-agents-runner-migration.md) 和 [五维对照评测](m2-t1e-deep-agents-evaluation.md)。

## No Progress

- `hecate_runtime.no_progress` 提取了原控制器的稳定 observation signature 和窗口更新函数。`NoProgressPolicy` 的解析、版本及摘要保持既有契约，观察工具必须具备内核只读分类或可信宿主确认的只读能力。平台目前沿用内核的确认规则，未登记的任意业务工具名称不能仅凭 risk level 被视为只读。Runner 的可信 manifest/native adapter 能确认业务只读工具，如 `query_inventory`。
- `hecate_durable.harness_progress.DurableHarnessProgress` 在推理边界按已提交决策的顺序读取 Action Ledger，核对 task/run、原稳定 execution ID、工具名称、参数摘要与结果内容摘要。比较使用规范化参数及真实结果摘要，模型的 tool_call_id 不参与比较。已成功的非观察动作重置窗口，补件 revision 开始新窗口，审批命令不产生观察事实。
- 任务 metadata 绑定策略摘要、只读确认工具集及历史 Run 列表。重启、checkpoint 恢复和后继 Run 通过这些持久绑定重建窗口；后继 Run 认领原动作时，旧决策只按原 execution_id 读取。策略或结果记录无法验证时停止。达到阈值由适配器输出 `no_progress_limit` 与观察证据。
- 两宿主将策略摘要写入决定输入和 Harness 配置，平台同时冻结在 Run binding 的 limits 中。迁移门关闭或历史旧决策链未收尾仍使用原控制器。

## Bounded Continuation

`hecate_durable.harness_continuation.DurableHarnessContinuation` 在同一 Run 的决策存储中使用 final-answer schema 提交候选结果。候选身份、内容摘要、标准摘要、策略摘要及 Task/Run 归属由 `AcceptedDecision` 与 `delivery_acceptance.evaluate_delivery()` 验证。仅全部检查可验证且存在明确失败的情形允许写入 `record_continuation_trigger()`，采用任务 revision CAS 和当前租约。触发持久化后，宿主将反馈投递给原 Deep Agents thread。

反馈使用由候选摘要导出的宿主 checkpoint input marker。恢复核对持久候选内容、接受顺序推导的 `effective_turn` 和反馈内容。触发已存储但尚未投递时重新投递一次；反馈已在 checkpoint 中时继续既有推理。Runner 的显式后继 Run 可从 Task 归属的历史运行流验证先前接受的纠正和其发送标记，沿用累计额度并认领历史动作身份。

两宿主都使用受控模型回调的持久 task-level `harness_model_calls`，纠正过程中的新适配器 handle 不能重置总模型轮次。Runner 仍在模型回调处执行信任复核和预算预留；平台的模型治理和子任务预算保持原有约束。达到最大纠正次数时输出真实候选的失败验收记录。未决动作或损坏历史不可用新候选假装覆盖。模型预算和权限在每次模型或工具调用的现有治理边界执行，实际生产费用及撤权窗口的完整验收仍待验证。

## 历史任务收尾

只读入口 `hecate.execution.harness_retirement.controller_retirement_inventory(db, store, workspace_id)` 提供按工作区的分类与状态/未消费等待计数。由已获授权的运维上下文调用。它读取实际运行行、冻结绑定与校验后的决策链，不写入状态、不暴露输入或业务回执内容。无可核验运行或历史时使用人工复核分类；记录数量是扫描快照，运行中系统应在正式退役决策时重查。

| 运行状态 | 处置 |
| --- | --- |
| 终态 | 保留事件、回执、Artifact、账本与验收记录 |
| QUEUED | 决策为空且无绑定、无未决等待的控制器自主任务按迁移门与策略选择；已冻结者维持原后端 |
| RUNNING | 有旧决策链者按原链执行；无可核验恢复契约者需人工复核或授权终结 |
| WAITING_INPUT / WAITING_APPROVAL | 保留原等待、令牌和审批消费记录，按当前 Run 原身份继续 |
| Timer / Child Wait | 保留各自已绑定条件、父子身份和已消费回执 |
| RECONCILIATION_REQUIRED | 保持待对账可见及授权处置，不盲目重派发 |
| Checkpoint 不可用 | 现有受控停止与对账路径处理，不重建副作用历史 |

## T1e 对照样本变化

新 synthetic pack 显式授权 `web_search` 的固定测试定义。X01 在真实平台 dispatch/SDK/gateway 路径连续观察相同账本事实并停止；X02 持久提交不符合 output schema 的初始候选并通过纠正交付；X03 gate flip 后继续原已提交控制器链。策略记录携带冻结绑定和真实策略停止或纠正证据。历史 pack 没有其 X01 观察工具时记录 `unverified`，既有记录仍可读取、重建报告。报告保留五维指标、严格数值和逐请求安全校验，也继续显示兼容退役门禁。Runner 兼容行通过实际独立安装的子进程、HTTP 模型及业务服务验证 X01/X02，沿用相同报告结构。合成 pack 的可选 `runner_declaration` 仅允许替换观察工具，保留原策略版本和上限。平台使用其已授权的 `web_search`，Runner 使用其清单授权的 `query_inventory` 及固定 domain/sku；Runner 的本地业务 adapter 无 web_search 映射，因此旧 pack 如缺可执行的声明，X01 记作 `unverified`。Runner X03 可信 Profile 翻转后的原控制器历史恢复尚待专门实测，记录 `unverified`。普通配对 trial 的两个 Harness 仍使用相同冻结业务样本、工具、参数和模型脚本。

## 验收及可重复运行方式

- Runtime / Runner / Deep Agents 指定回归使用 `scripts/dev.py test` 执行。
- 平台生产入口、等待、账本恢复、Field Provenance 及交付纠正的指定回归使用 `scripts/dev.py test` 执行。
- T1e 安全门禁和样本 pack/报告历史兼容由 `tests/scenarios/test_m2t1e_*.py` 和 `test_manifest_consistency.py` 验证。
- 层级与自包含测试包括 `test_runtime_self_sufficiency.py`、`test_kernel_purity.py` 和 `test_layering_domain.py`。
- 新增验证位于 `test_harness_platform_migration.py`（重复观察、原 Run 纠正、存量等待盘点）、`test_deepagents_governed_recovery.py`（租约接管后重建窗口、触发持久化但反馈未送达后新 worker 接管）、Runner `test_deepagents_harness.py`（声明拒绝、重复观察、成功和耗尽纠正、受管后继 Run 的审批写入只执行一次）、T1e `test_m2t1e_harness_comparison.py`（策略及原控制器链探针、历史 pack 待验证）。

### 实际验收记录

| 编号 | 结论 | 证据或尚待验证内容 |
| --- | --- | --- |
| F01 | 通过 | 上述入口、模块与共享能力清单及搜索路径 |
| F02 | 通过 | `test_no_progress_declaration_routes_to_harness`、Runner `test_deepagents_no_progress_repeated_facts_stop` |
| F03 | 通过 | Runner `test_deepagents_invalid_controller_policies_fail_fast` 和平台 `test_platform_rejects_nonreadonly_observation_at_admission`，生产提交入口拒绝明确非只读工具，零模型及工具调用 |
| F04 | 通过 | 平台迁移和 Runner 重复观察测试，新的模型 tool_call_id 不改变判断 |
| F05 | 通过 | Runner 相同参数、先变化再重复的真实结果序列为事实变化重新计数 |
| F06 | 通过 | `test_harness_observation_window_survives_lease_takeover`，新租约重读已接受决策及真实账本 |
| F07 | 通过 | 平台 `test_harness_continuation_corrects_same_run`、Runner bounded continuation 的持久 trigger，以及 C06 保护字段任务双 Harness 组合 |
| F08 | 通过 | 同一 thread 的验收纠正及最终 acceptance passed；C06 首次验收失败、纠正后实际只读与补件保护、恢复后交付成功 |
| F09 | 通过 | Runner 持续失败参数化测试并检查持久消耗次数 |
| F10 | 通过 | `test_harness_unavailable_acceptance_never_creates_trigger` 在真实 SDK 和 durable store 提交候选，持久标准不可用导致验收 unverified，无 trigger 或反馈、仅首次模型调用 |
| F11 | 通过 | `test_harness_correction_trigger_recovers_between_workers` 触发后新 worker 接管、反馈 marker 不重复投递；C06 纠正后字段补件等待，drain 原 worker、新 worker 接管，验证不同持久 fence holder、原 Run、原纠正次数与写一次 |
| F12 | 受控验证通过 | 最大模型轮次耗尽、真实预算不足、trigger 后预算竞态、取消和撤权负例全部实测通过；共享预算跨存储原子预留及真实生产环境仍待验证 |
| F13 | 通过 | `test_harness_continuation_refuses_drifted_record`、`test_harness_observation_rejects_policy_drift`、`test_harness_observation_rejects_historical_unknown_ledger` 验证策略和候选摘要漂移、决策策略不一致、历史 unknown ledger 保守停止；Runner HTTP 摘要篡改回归校验独立重建；字段保护候选缺失、触发缺失、身份/Task/策略绑定漂移与异 Run 负例，即使重算候选摘要及验收记录仍拒绝 |
| F14 | 通过 | X01/X02、平台迁移门开启测试和反向 AgentController 构造断言 |
| F15 | 通过 | X03 在原控制器链等待补件后翻转迁移门，延续原已接受决策链 |
| F16 | 通过 | `test_gate_flip_keeps_frozen_harness_binding` 及已绑定 Runner 漂移回归 |
| F17 | 通过（已测场景） | 平台、Runner 合法声明都执行；`test_deepagents_correction_survives_managed_approval_successor` 验证受管后继 Run 保留一次纠正额度且写入一次 |
| F18 | 通过（受控离线安装） | `UV_OFFLINE=1` 构建、安装 5 个子包 wheels 于独立临时 venv，`python -I` 断言无 hecate 平台包且 5 个子包成功 import；实际 Runner HTTP X01/X02 探针从独立子进程完成 |
| F19 | 通过（受控服务） | `test_deepagents_governed_recovery`、平台验收矩阵、Runner successor 和审批回归记录独立 downstream 次数及 ledger；C06 双 Harness 组合各零补件前写入、恢复后实际下游和账本确认恰好一次 |
| F20 | 通过（受控服务） | 既有未知写入结果、对账和撤权负例全组回归 |
| F21 | 通过 | 历史 report/rebuild 回归、`test_legacy_compatibility_pack_missing_observer_remains_unverified`；记录版本兼容，缺策略观察证据、宿主声明或运行绑定事实的旧行降级 unverified，保留已观察安全事实 |
| F22 | 通过 | T1e 安全门禁及兼容证据冻结声明、宿主、策略 SHA、阈值、类型/结果错配与平台/Runner 运行绑定篡改回归；脱敏不导出内部 Run 身份或绑定摘要 |
| F23 | 通过 | 本文与 `controller_retirement_inventory` 只读入口、补件等待测试 |
| F24 | 待验证 | 真实业务、模型费用、真人端云交接和私有部署证据不足，保留以下生产验收表 |

实际执行命令（Windows worktree 的锁定 `.venv` 解释器）：

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py scripts/dev.py check all
& $py scripts/dev.py test packages/hecate-runtime/tests/test_agent_controller.py packages/hecate-runner/tests/test_controller_loop.py packages/hecate-runner/tests/test_controller_continuation.py packages/hecate-runner/tests/test_deepagents_harness.py packages/hecate-deepagents/tests/ -q -rs
& $py scripts/dev.py test tests/test_execution/test_controller_continuation_dispatch.py tests/test_execution/test_controller_loop_dispatch.py tests/test_execution/test_harness_platform_migration.py tests/test_execution/test_harness_acceptance_matrix.py tests/test_execution/test_deepagents_governed_recovery.py tests/test_execution/test_field_provenance.py -q -rs
& $py scripts/dev.py test (Get-ChildItem tests/scenarios/test_m2t1e_*.py).FullName tests/scenarios/test_manifest_consistency.py -q -rs
& $py scripts/dev.py test tests/test_runtime/test_runtime_self_sufficiency.py tests/test_runtime/test_kernel_purity.py tests/test_layering_domain.py -q -rs
```

| 实际组 | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Runtime、Runner、Deep Agents | 280 | 0 | 0 |
| 平台派发、验收、恢复和来源治理 | 247 | 0 | 0 |
| T1e 安全门禁、五维评测和 manifest | 87 | 0 | 0 |
| 新增历史 pack 未验证探针单独复跑 | 1 | 0 | 0 |
| 自包含与分层 | 28 | 0 | 0 |
| 最后观察边界修改后的针对性策略与兼容探针回归 | 10 | 0 | 0 |

Ruff lint、format check、mypy 共享检查通过，`scripts/dev.py check all` 零错误。平台和 T1e 回归有来自 websockets/uvicorn 的废弃提示，未改变测试结果。

### 独立复评修复

- 纠正 trigger 的前置 admission 通过真实宿主预算门读 headroom。Runner 使用实际固定预留单位；平台使用 checkpoint 对话、即将投递的反馈、已观察到的系统提示长度及实际模型 token 估算函数，并处理 quota 金额与 token 缩放。确认不足或实时授权不再有效时保留候选及其失败验收、不创建 trigger。实际模型预留仍是原子权威。如果其他任务在前置读取和实际预留之间消耗共享额度，已经合法提交的 trigger 保留，实际模型调用拒绝并返回原已验证失败候选，避免形成虚假交付或重耗额度。该跨任务并行窗口尚未采用原子预留与 trigger 的跨存储事务。
- 触发完成后启动新 handle 前再检查取消、截止、授权；真实模型入口在预留和 provider 请求之间再次验证，若被拒绝会释放确定未发出的请求预留。旧 handle 结束时到下一 handle 启动之间的取消不会产生额外模型请求。
- `DurableHarnessMetrics` 在当前任务租约下累计已允许运行的模型调用及可取得的 provider token usage，跨 worker、同一 Run 和显式后继 Run 的最终结果读取这些累计事实。没有 provider usage 的调用保持未知 token 数量，使用量记录中的 `model_calls` 表示已取得 token 数据的调用数。
- 拒绝后的动作若没有 claim，只有已提交动作身份、Task/Run、租户、参数及 `withheld` 状态与 ledger `NEVER_STARTED` 均经过校验才算已明确收尾。持久化 correction feedback 与未决动作的冲突否则进入对账，不重评旧候选。候选评估前再次检查最新一轮反馈确实进入原 checkpoint。

补充确定性回归证据包括 Runner `test_deepagents_correction_admission_boundaries`（真实预算不足、共享预算竞态、trigger 后取消及撤权）、平台 `test_harness_continuation_checks_real_model_budget`、`test_harness_correction_rechecks_live_admission`（真实 `RuntimePort` 预算、trigger 前与 trigger 后撤权和取消）、`test_backend_recovers_withheld_batch_then_persisted_correction`（withheld 后模拟 worker 退出，下一代 worker 投递既有反馈，原 trigger 保留一次，累计实际模型调用 3、usage 36 tokens）、`test_deepagents_correction_survives_managed_approval_successor`（原动作只执行一次、累计实际模型调用 4、usage 48 tokens）及 `test_model_headroom_compares_scaled_reservation_units`。

复评修复后完整平台组及 `tests/test_ops/test_budget_reservations.py` 共 264 passed，T1e 完整组 88 passed，自包含及分层 28 passed。新增定向组 11 passed；短租约回归在复评期间一度因附加查询延长执行而失败，优化非纠正路径的读取和实际模型边界续租后，短租约及纠正定向组 6 passed。最终 Runtime/Runner/Deep Agents 完整组 284 passed，所有最终组零失败、零跳过，共享 Ruff/format/mypy 检查零错误。真实生产验收缺口仍保留。

### 最后 provider 边界复评

纠正模型的入场计数现在是 provider 调用前的暂定事实。Runner 在 HTTP client 建立后、调用 `post` 前续租、检查 live artifact trust、同步读取 durable cancel 命令并检查截止时间。平台在真实 `RuntimePort` 预留预算及计数写入后重新查 live grant，随后同步读取取消及期限，再进入模型 provider。若最后闸门拒绝且能够确认请求未发送，同一 task fence/CAS 下回滚当次计数并释放其已预留预算；已发送但结果未知的调用仍按原对账规则持有预算。最终 artifact trust 拒绝由 adapter 映射为 admission refusal，保留原候选的失败验收记录。

新增实际复现 `test_deepagents_final_provider_gate_after_accounting` 在第二次模型 accounting 持久化后、其 await 返回前使用另一 `DurableRuntime` 写入 REQUESTED cancel（原进程 cancel flag 仍为 false），以及同位置期限和最终信任撤销。`test_platform_final_provider_gate_after_accounting` 覆盖实际 `RuntimePort` 同一窗口跨 worker 取消及 live grant 撤回。所有负例独立模型下游仅收到首次请求；累计调用和可用 usage 只含首次，取消命令正常 APPLIED，预算仅结算首次请求。上述新增用例及既有纠正 admission 回归定向执行共 13 passed、零失败、零跳过，Ruff、format、mypy 885 个源文件均通过。

### 独立 Runner 离线安装及策略记录验收

Runner X01 的首轮 wheel 探针发现可信 manifest 所绑定的决策 readonly 和实际 ledger intent unknown 不一致，停止于对账。经协调，Agent A 是共同保护文件 `tool_call_executor.py` 此轮唯一修改方。其新增可选可信分类表，默认继续使用原 kernel classifier。Runner 当前和原动作认领路径的 executor 均从可信 manifest / 原生只读 adapter 构建相同分类表，与已接受动作的分类一致；现有调用者不传表时语义保持。历史 unknown ledger 不迁移或升级，遇到观察类历史 unknown 时停止，已存在 intent 的分类不能被新 claim 改写。新独立负例注入旧分类，验证实际历史 receipt 仍为 unknown 且业务调用仅一次。

可信分类修复后，第二轮 wheel 探针实际两次 readonly ledger 已成功、Task 正确持久 FAILED，但旧 HTTP 投影缺少新 Harness stop 的读取分支。新增从持久决策链和实际账本完整重建观察窗口的只读结果读取，严格比对 stop 摘要，缺失 Run 绑定时拒绝读取且不写入；独立测试篡改摘要后拒绝返回。最终 Runner X01 在两次相同只读 downstream 调用后 HTTP 返回 failed/no_progress_limit，两条成功 readonly ledger、零写；X02 两次实际模型调用后 HTTP succeeded/acceptance passed，一条持久 trigger、零写。历史旧 X01 和未测 Runner X03 保留 unverified。

实际执行（使用 worktree .venv，离线安装缓存已存在，独立子进程使用实际临时环境而非工作区可编辑安装）：

```powershell
$env:UV_OFFLINE = '1'
& $py -m pytest tests/scenarios/test_m2t1e_harness_runner.py -k 'migrated_strategy_records or unsupported_compatibility_cases' -q
& $py -m pytest tests/test_execution/test_harness_platform_migration.py tests/test_execution/test_deepagents_governed_recovery.py tests/scenarios/test_m2t1e_harness_comparison.py -q
& $py -m pytest packages/hecate-runtime/tests/test_tool_call_executor.py tests/test_runtime/test_tool_worker.py tests/test_runtime/test_tool_worker_wiring.py tests/test_runtime/test_kernel_purity.py tests/test_runtime/test_layering.py tests/test_execution/test_kernel_manifest.py -q
& $py -m pytest packages/hecate-runner/tests/test_deepagents_harness.py -k 'no_progress or continuation or bounded_continuation or final_provider_gate' -q
& $py -m pytest packages/hecate-runner/tests/test_deepagents_harness.py::test_deepagents_lease_wait_timeout_preserves_state_and_recovers_safely -q
& $py -m pytest packages/hecate-runner/tests/test_deepagents_harness.py tests/test_execution/test_deepagents_governed_recovery.py tests/test_execution/test_harness_platform_migration.py tests/test_runtime/test_runtime_self_sufficiency.py tests/test_runtime/test_kernel_purity.py tests/test_layering_domain.py -q -rs
```

| 追加实际组 | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Runner 离线 wheel 兼容及历史待验证记录 | 3 | 0 | 0 |
| 平台迁移、恢复与 T1e 对比 | 65 | 0 | 0 |
| 共享 executor、worker、kernel 边界及 manifest | 102 | 0 | 1 |
| Runner 策略与最终 provider admission 定向组 | 8 | 0 | 0 |
| 既有短租约时序回归，隔离复跑 | 1 | 0 | 0 |
| 最终整组 Runner、恢复、平台迁移及 Runtime 自包含分层 | 131 | 0 | 0 |

共享 executor 组的唯一跳过是 `test_layering.py` 参数集为空（line 68）。最终 `scripts/dev.py check all` 的 Ruff、format、mypy 885 个源文件通过、零错误。

短租约时序回归一轮与其他测试并发时，因 0.25s lease 过期失败，共 86 passed、1 failed；隔离复跑及最终整组验证通过，未调整原测试等待窗口。真实业务、生产模型费用、真人端云交接等 F24 验收仍保留待验证。

### 字段来源与兼容评测独立复评修复

独立复评 P1-01 实际发现 C06 任务的 acceptance 候选被字段来源守卫误作工具决策，阻止后续真实工具读取及保护写入。经协调，本轮 `field_provenance.py` 为 Agent A 独占。两个字段来源读取入口现在共享完整已接受决策的时间顺序，以持久决策位置作为回合编号，与纠正 trigger 的 effective_turn 及已应用补件修订一致。共享只读 continuation 验证核对候选的 schema、无动作形态、尝试编号身份、规范化决策摘要、纠正策略及验收标准摘要、Task/原 Run 关联、验收文本摘要及 trigger effective_turn。任何候选缺失对应触发、触发缺失候选或绑定损坏均保守拒绝。候选只占完整链位置；实际工具动作、checkpoint 已曝光读取的账本收据及已应用补件才参与保护字段取证。

实际 C06 双 Harness 使用同一合成样本、同一 output schema 验收规则、同一确定性 provider 行为。首次交付失败且模型收到持久纠正反馈，开始只读观察，受保护字段触发补件等待；确认原 worker drain 后，由新 worker 领取原 Run 的派发租约并恢复。两个 Harness 各取得成功交付、补件前独立业务写入为零、恢复后实际业务和 ledger 成功写入恰好一次。测试读取真实持久数据库验证两代 fence holder 不同、纠正次数为一、补件 effective_turn 对应原请求动作、Harness 工具决策真实位置连续（含候选占位）。真实 SQL 独立负例验证候选文本中的保护字段值仍需合法来源补件，候选/trigger 缺失、Task 绑定、策略摘要、身份和 Run 迁移漂移均拒绝；对部分篡改同步重算决策摘要、验收 receipt 和 feedback 仍不能授权。

P2-01 修复在实际采集及报告重建时验证策略证据与冻结样本、兼容 bucket、实际宿主、Deep Agents 绑定、宿主专属声明 SHA、策略 SHA、计数上限及终态结果一致。 最后复评注入原 downstream count 和 ledger write 均为零、独立已确认写入次数为一的矛盾证据，触发了零业务写校验缺口。兼容记录现在以现有安全门禁使用的聚合观测写入次数与 ledger 写次数同时核验零写，未知或矛盾的次数均不能成为已验证迁移观测。新增 X01/X02 实测记录各注入独立确认写入一次及两次，重新计算安全 gate 后仍拒绝记录；历史缺策略证据且独立确认重复写入的行降级 unverified 并保留实际安全失败。新记录携带 host 与 declaration_sha256；历史缺失策略或宿主声明绑定的记录保留原始观测、安全事实并降级 unverified，同时保留原报告文件不变。完整报告仍保有内部调试证据；脱敏兼容行明确限定字段，仅保留别名、公开兼容分类及状态和策略 kind、observed_count、result，不携带 decision_step_id、策略摘要或声明摘要。

本轮实际核验命令（同一锁定 worktree 解释器）：

```powershell
& $py -m pytest tests/test_execution/test_field_provenance.py tests/test_execution/test_deepagents_governed_recovery.py tests/test_execution/test_harness_platform_migration.py tests/test_execution/test_controller_continuation_dispatch.py tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_handoff.py tests/scenarios/test_controller_trusted_field.py -q -rs
& $py -m pytest tests/scenarios/test_m2t1e_harness_comparison.py -k 'compatibility_report_binds or field_guard_with_continuation' -q -rs
& $py -m pytest tests/scenarios/test_m2t1e_harness_comparison.py -k 'compatibility_report_binds or compatibility_strategies or legacy_compatibility' -q -rs
& $py -m pytest tests/test_execution/test_field_provenance.py -k 'harness_candidate_cannot_supply' -q -rs
& $py -m pytest packages/hecate-runner/tests/test_deepagents_harness.py -k 'continuation or correction or final_provider_gate' -q -rs
$env:UV_OFFLINE = '1'
& $py -m pytest tests/scenarios/test_m2t1e_harness_runner.py -k 'migrated_strategy_records or unsupported_compatibility_cases' -q
& $py scripts/dev.py check all
```

| 本轮实际组 | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| 平台 Field Provenance、治理恢复、纠正、迁移、T1e 对照交接和原 trusted-field | 228 | 0 | 0 |
| 最终定向 C06 双 Harness 与 X01/X02 历史、绑定、错配及脱敏 | 4 | 0 | 0 |
| 最后复评确认写入次数矛盾、历史安全失败、兼容及原链定向 | 4 | 0 | 0 |
| 最终真实 SQL candidate 合法无来源及篡改负例 | 7 | 0 | 0 |
| Runner 纠正、受管后继 Run 及最终 provider admission | 11 | 0 | 0 |
| Runner 独立离线 wheel 策略与历史兼容 | 3 | 0 | 0 |

各组重叠不累计。历史策略证据缺失且已观测安全失败的负例继续为安全失败。全部实际组零失败、零跳过；Ruff lint/format、mypy 885 个源文件通过。websockets/uvicorn 两条废弃提示未影响结果。F24 真实生产证据、Runner X03、T2 G3 和正式退役门禁仍保留。

### Harness 运行绑定证据复评修复

第二轮独立复评 P2-01-R1 发现，仅包含 `harness_type` 的不完整运行绑定仍可能被旧评测契约采信。采集、报告重建与脱敏现在共用宿主绑定校验。平台绑定须具有有效 Run UUID、SDK / adapter / agent / checkpoint 版本、模型、实际执行限制、工具与执行配置以及已启用的 governed gateway 和 checkpoint store；平台采集还验证快照确属所读取的 Run，真实模型试验将冻结的模型标识写入试验 Run 配置。策略探针的冻结策略摘要与实际平台绑定一致，绑定须包含其声明的观察工具或适用的固定验收声明摘要。平台探针的模型调用上限须与冻结声明的 `max_turns`（未声明时使用两宿主共用的探针默认值）及实际模型调用次数一致。统一 `compatibility_acceptance_declaration()` 供两宿主实际提交及报告验证使用，确保重算绑定摘要后仍不能替换真实验收标准。Runner 绑定须从该 Run 自身的持久记录读取有效 SHA-256 `binding_digest`，拒绝平台绑定结构。两个宿主的证据不能互换。

新增 `harness-comparison-record-2` 记录保存 `run_harness_binding_sha256`，重建时检查所保存的绑定内容与摘要一致。该摘要提供记录内一致性校验，后端身份在真实采集时仍以持久 Run 记录为依据。历史 `harness-comparison-record-1` 可继续读取；完整且一致的绑定保留原验收状态，缺失必要事实的历史记录在重建时降级 `unverified`，不修改原始报告文件。独立已确认业务写入和已观测的安全失败仍保留，未验证记录的交付、人工干预、延迟和成本不参与已验证执行统计。脱敏输出仍只保留公开身份判定，不携带 Run UUID、原绑定内容或绑定摘要。

实际 platform X01/X02 反例覆盖仅保留 `harness_type`、缺失 Run 身份、关闭执行能力、Runner 绑定替代平台绑定、缺失版本或模型与限制，以及修改有效模型但未匹配记录摘要。再次独立复评发现重算记录摘要后替换模型调用上限与验收摘要的矛盾仍可被采信；新增反例在真实平台两次模型调用的记录上，将绑定上限改为一次或改为不同的冻结上限，或将 X02 的验收摘要改为全零，并重新计算记录绑定摘要，报告生成和脱敏均拒绝。同样拒绝重算摘要后的冻结策略错配。实际 Runner 离线 wheel X01/X02 反例覆盖缺失和畸形摘要、空摘要、平台绑定替代 Runner 绑定、修改有效摘要但未匹配记录摘要。普通平台配对记录也进行重建校验。两宿主的历史缺失绑定负例均验证降级、原安全失败保留及脱敏重建，不将不完整证据列为 `recorded`。T2 的生产接线与原生产验收缺口保持待验证。

本轮使用同一 worktree 的锁定 Python 环境及独立短路径临时目录重复执行以下测试。

```powershell
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_report.py tests/scenarios/test_m2t1e_harness_security.py tests/scenarios/test_m2t1e_harness_handoff.py tests/scenarios/test_m2t1e_harness_accounting.py tests/scenarios/test_manifest_consistency.py -q -rs
$env:UV_OFFLINE = '1'
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_runner.py -q -rs
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_runner.py -k 'runner_migrated_strategy_records or runner_unsupported_compatibility_cases' -q -rs
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_runner.py -k 'compatibility_report_binds or runner_migrated_strategy_records or backend_identity_gate' -q -rs
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_runner.py -k 'compatibility_report_binds or runner_migrated_strategy_records or backend_identity_gate or compatibility_strategies_and_committed_chain or runner_unsupported_compatibility_cases' -q -rs
& $py scripts/dev.py check all
```

| 实际验证组 | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| 平台 T1e、报告、交接、安全、费用及 manifest 完整回归 | 81 | 0 | 0 |
| Runner 完整离线 wheel 回归 | 14 | 0 | 0 |
| 最终 Runner X01/X02 及历史记录专项 | 3 | 0 | 0 |
| 最终双宿主绑定反例、收集门禁及脱敏 | 5 | 0 | 0 |
| 追加独立复评矛盾绑定、平台原链及 Runner 历史记录 | 7 | 0 | 0 |

各组存在重叠，测试数量不累计。共享 Ruff lint / format 及 mypy 885 个源文件检查均通过。平台回归中的两个第三方 Python 库废弃提示未影响结果。

### Runner 模型调用上限复评修复

P2-01-R2 独立复评确认，旧兼容评测只在 Platform 分支核对模型调用上限，Runner X02 的记录超出冻结调用上限仍可能被采信。现在两宿主共用严格的冻结声明 `max_turns` 解析，未声明时取探针默认值 `COMPATIBILITY_MAX_TURNS`，拒绝布尔值、非整数及非正数声明。在迁移策略的共同证据校验中，实际模型调用次数不得超过该上限；Platform 实际绑定中的 `max_model_calls` 仍须与冻结声明精确一致。采集、报告重建和脱敏共用此校验。历史缺少可信绑定或策略证据时仍保留 `unverified` 状态和已确认的安全失败。

实际离线 Runner X02 探针覆盖默认上限八次及显式上限三次，均从独立 wheel 安装实际获得两次模型调用的记录。默认上限下，对实际记录的调用次数分别进行一、二、八、九次反例试验，显式上限下分别进行一、二、三、四次反例试验。低于纠正策略所需最小调用次数或高于冻结上限的记录，在采集、报告重建和脱敏中均被拒绝；有效实际调用次数及恰好达到上限的记录继续通过。另保留 X01 观察策略和历史证据降级验证，加入两宿主冻结声明非法 `max_turns` 及 Platform X02 上限边界回归。

本轮实际使用独立短路径临时目录执行以下验证。

```powershell
$env:UV_OFFLINE = '1'
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_runner.py -k 'runner_migrated_strategy_records or runner_unsupported_compatibility_cases' -q -rs
& $py scripts/dev.py test tests/scenarios/test_m2t1e_harness_comparison.py tests/scenarios/test_m2t1e_harness_report.py tests/scenarios/test_m2t1e_harness_security.py tests/scenarios/test_m2t1e_harness_handoff.py tests/scenarios/test_m2t1e_harness_accounting.py tests/scenarios/test_manifest_consistency.py -q -rs
& $py scripts/dev.py check all
```

| 实际验证组 | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Runner 独立离线 wheel X01/X02 默认与显式上限、历史记录专项 | 4 | 0 | 0 |
| 平台 T1e、报告、交接、安全、费用及 manifest 完整回归 | 97 | 0 | 0 |

Runner 专项另有十一项未被本轮定向选择。Ruff lint / format 及 mypy 885 个源文件通过。平台回归中的两个第三方 Python 库废弃提示未影响结果。

## 真实生产环境待验证

自动化证据是确定性注入和受控服务模拟。以下填写真实证据时，应附实际 Task/Run、冻结绑定、样本授权、模型配置及成本记录引用，不把缺失数据归为通过。

| 验收项 | 证据要求 | 当前状态 |
| --- | --- | --- |
| 同一授权真实业务与真实模型 | 两 Harness 同样本、同模型、工具、权限、交付指标；日志和账本关联 | 待验证，现有 synthetic pack 不构成真实授权业务 |
| 费用与预算 | 主模型、压缩、子 Agent 实际用量及可核实账单；未知费用保留 unknown | 待真实模型凭据和账单 |
| 端云办公交接 | 真实办公入口断线、补件、原 Run 恢复、收件 | 待真人与授权办公入口 |
| 模型治理 | 并发任务、单流中断、工具分片交付 | 确定性回归覆盖，真实 provider 待验证 |
| 私有部署 | PostgreSQL、S3/MinIO、真实模型可达、Runner 离线安装 | 本地测试环境不是私有生产部署验收 |
| 故障恢复与升级 | 压缩、Offload、跨进程、版本升级，记录原 Run/副作用 | 受控测试覆盖部分故障，真实环境升级待验证 |
| 未知写入和撤权 | 对照受权与撤权记录、独立下游计数、Action Ledger，无重复派发 | 受控测试回归；真实服务与授权待验证 |

## 第二阶段代码清理和阻塞

M2-T2 完成入口收口、历史清点且生产门禁通过后，可删除 `hecate_runtime.agent_controller.AgentController` 循环及其专属 responder/driver、`execution/controller_entry.py` 中仅旧循环使用的装配，以及 `task_dispatcher.py` / Runner `engine.py` 中旧控制器分支。保留的输入策略、声明/纠正记录校验、接受决策和动作治理应先独立迁移；`builtin.py` 与 `controller_loop` 持久声明需维持向后读取，不能直接整体删除。旧评测数据、账本、事件、已经交付的 Run 及未消费等待必须继续可追溯。

本阶段尚未执行真实生产清点，不授权结束真实任务或移除数据。Runner X03 原控制器历史链专属验证、真实业务双 Harness 对照、真实费用、私有部署与人工端云交接，以及 T2 生产 G3 关闭，是正式退役剩余门禁。
