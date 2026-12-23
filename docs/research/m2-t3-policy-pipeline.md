# M2-T3 · 单一确定性动作权限链实施及验收记录

## 状态与边界

本任务在 `origin/main` 的 `572a3ae7b8d5d2e0ae9c4ff7e650afa4ea99caa6` 上独立实施，分支 `feat/HECA-24-m2-t3-policy-pipeline`，一个分支、一个 PR，先于 M2-T4 合入。T3 不依赖 T4 的冻结状态服务：`RevocationView.check_action` 契约、`GovernanceService` 的拒绝语义、`PlatformGovernance` 装配、`task_dispatcher` 接线和策略证据产生端由本任务交付；`PrincipalLifecycleRevocation` 的三级冻结实现、新任务与 Child Run 准入、冻结展示仍归 T4。T3 以 Stub 覆盖主体撤权、三级冻结、无法核验、查询异常和已批后冻结。

演进计划 M2-T3 要求删除“分散在 `middleware`、`guardrail_assembly` 与入口处重复且顺序不一致的工具权限判断”。本轮核对后，`guardrail_assembly` 已在 step5b 收敛为内核纯装配，`middleware` 不含权限判断；仍存在的重复是 `ToolCallExecutor` 访问策略预过滤、Harness 网关策略回调与 `PlatformGovernance` 边界判断三处，且三处原先都在字段来源检查之前征询审批。平台在领取动作之前通过 `PlatformGovernance.preflight()` 执行同一权限链前三层。Controller 与 Harness 使用注册表的可信工具属性和当前任务约束决定是否进入审批。候选工具可见性过滤保留。

## 固定顺序权限链

`GovernanceService`（`packages/hecate-governance/src/hecate_governance/policy.py`）是平台与受管 Runner 共用的唯一判定链，`authorize()` 严格按以下顺序执行，任一层拒绝即短路：

| 层级 | 判定 | 实现 |
| --- | --- | --- |
| 1 Hard Deny & Kill Switch | 身份信封缺失、证据不可写、`RevocationView.check_action` 撤权或冻结、撤权查询异常或无法识别的返回值、策略异常、企业硬禁令（内置危险模式） | `evaluate()` 安全底线 + `PolicyOutcome.layer == hard_deny` |
| 2 Environment & Task Ceiling | 计量预算耗尽、策略管线中的环境/租户/委派/工作区规则拒绝、OBO 委派交集、补偿声明、任务授权上限（`max_grantable_scope` 与 `egress_policy`） | `PolicyOutcome.layer == task_ceiling` + 新增 `ceiling_check` 钩子 |
| 3 Parameter & Provenance | REST 写入账户约束、JSON Schema、字段可信来源（`conflict`/`unbound`/`unavailable`）与 write-once 重复写 | 新增 `parameter_check` 钩子，由 `PlatformGovernance._parameter_verdict` 实现 |
| 4 Minimal Human Approval | 仅当策略要求审批且前三层与沙箱能力检查均通过时校验并消费审批绑定（主体指纹、工具、参数摘要、资源、部署、数据域、任务作用域，一次性消费） | `check_approval()` |
| 5 Scoped Allow & Dispatch | 领取（claim）、受控派发、回执 | `PlatformGovernance.execute_tool` |

`evaluate()` 停在第 4 层之前并返回 `awaiting_approval`，供执行器和网关的审批前置过滤使用；`authorize()` 在其后消费审批。策略结果新增 `layer`、`rule_ids`、`policy_digest` 和逐层 `trace`；`ToolAccessPolicy.explain()` 说明是危险模式、访问规则、工作区边界还是风险等级默认值做出判定，`PolicyLayer.judge()` 为每层提供原因与稳定规则标识。

权限模式不能放宽硬禁令：`ModeLayer` 只收窄，管线对 `DENY` 短路，内置危险模式标记 `hard_deny`；审批绑定在硬禁令之后才校验，因此从未被消费。

## 平台统一边界

`PlatformGovernance.execute_tool()` 是平台全部入口的唯一权威边界。本轮调整：

- Schema 在前三层的最后一层校验。Controller 和 Harness 在发起审批前使用同一个权威预检，派发时按当前撤权与可信元数据再判断。
- 字段来源检查从“审批消费与领取之后”移到第 3 层。被拒或需要补件的动作不再征询审批，也不消费审批；受控结果作为动作的记录结果写入 claim，重放时直接返回已记录结果，不重新判定。
- 任务授权上限同时绑定到边界（`with_task_authorization`），直接经端口派发的调用无法绕过；执行器的 `TaskAuthorizedAccessPolicy` 保留为预过滤，确保超限动作在审批回调之前即被拒绝。
- 审批与沙箱要求同时生效。平台注册表为 `execute_code` 提供独立容器出口。需要沙箱但注册表无法提供对应出口时，审批前拒绝动作。实际派发按判定调用沙箱出口。
- 证据写入失败的受控动作拒绝派发（`EVIDENCE_UNWRITABLE`）；`require_durable_evidence=True` 且无持久写入器时同样关闭。

### 入口接线

| 入口 | 权威边界 | 审批前校验 |
| --- | --- | --- |
| Deep Agents Harness（持久任务、交互入口） | 网关内 `ToolCallExecutor` → 端口 → `execute_tool` | `PlatformHarnessActionGateway(pre_approval_check=...)` 在审批门或恢复消费之前预检 |
| AgentController 兼容路径 | `_InputRequestExecutor` → 端口 | `ToolCallExecutor(pre_approval_check=...)` 在审批回调之前预检 |
| 固定业务处理函数 | `dispatch_orchestration` 的执行器 → 端口 | 执行器使用端口预检，边界复核参数和任务上限（该路径无字段来源守卫） |
| REST Task、Chat 同步与 SSE | `EntryExecutionService` → 引擎执行器 → 端口 | `port_pre_approval_check(port)` |
| Schedule、Event、Child Run | 同一 `PlatformTaskDispatcher` 派发路径 | 同上 |
| MCP 与 REST 受控工具出口 | `GatewayMiddleware` 直接调用 `execute_tool` | 边界自身 |
| 受管 Runner 及本地治理策略 | Runner `_dispatch_tool` → `GovernanceService.authorize` | 执行器和 Runner Deep Agents 网关在审批前调用 `_pre_approval_governance`，已撤权主体与未授权工具不再泊车审批 |

保留：候选工具可见性过滤、已接受决策、审批消费（平台审批账本与 Harness 本地审批账本）、租约围栏、Action Ledger、持久恢复；已结算动作零重复派发，未知副作用保持待对账。

## 决策证据与离线复验

预检和实际派发分别产生一条 `DecisionEvidence`，通过 `action_ref` 对应同一动作。证据包括`policy_version`（管线版本 + 规则集摘要前缀）、`policy_digest`、最终 `decision`（allow / deny / require_approval / input_required）、`policy_decision`、命中的 `decision_layer` 与 `violation`、稳定 `rule_ids`、逐层 `trace`、脱敏的 `scope_basis`（主体指纹的摘要引用、授予范围、任务上限、环境与风险属性）与 `input_attributes`（参数键名与类型、参数摘要、目标资源字段名以及策略检查使用的工具属性），以及 Task/Run/Action 关联。

- 可靠写入：`SqlDecisionEvidenceWriter.persist_required()` 在派发前提交一行 `tool_decisions`，失败即拒绝派发；`ToolDecisionService.emit()` 保持非阻塞批量写入，满队列丢弃只影响解释性的逐层事件。无数据库的 Stub 装配退回尽力而为审计。
- 存储：迁移 `004_tool_decision_evidence` 为 `tool_decisions` 增加证据列与 `action_ref` 索引，`down_revision = 003_harness_run_record`，保持单头；旧行证据列为空且 `evidence_schema_version = 0`。同一迁移把 `timestamp` 改为带时区列：模型默认值与查询边界均为带时区的 UTC，PostgreSQL 对原来的无时区列直接拒绝写入，原批量写入路径在生产上会静默失败，写前路径则把该问题暴露为受控动作被拒。
- 离线复验：`reverify_historical()` 只用记录中留存的属性和调用方提供的原始留存事实（例如账本 intent 中的原参数）在指定新版策略下重新判定。复验核对参数和运行时规则摘要，并要求新版策略所需的完整工具属性。缺少留存事实，或新版策略需要实时可用性查询时，返回 `historical_input_insufficient`。撤权、冻结、预算或参数来源决定的结果也按该规则处理。

## 共享撤权接口（T3/T4）

`RevocationView.check_action(context: PolicyContext) -> str | None`：`None` 表示相关作用域已核验，可进入下一层；`principal_revoked`、`kill_switch_workspace`、`kill_switch_agent`、`kill_switch_deployment`、`revocation_unverified` 均进入最高优先级 Hard Deny 并记录对应原因。兼容默认实现只委托 `is_revoked(principal)`，现有实现无需改动；T4 在 `PrincipalLifecycleRevocation` 中实现具体作用域核验。查询异常与无法识别的返回值按 `revocation_unverified` 关闭受控动作。

## 验收结果

| 编号 | 结果 | 证据 |
| --- | --- | --- |
| P01 | 通过 | `test_action_chain.py` 逐层短路。组合回归验证企业硬禁先于预算耗尽和环境拒绝 |
| P02 | 通过 | 危险模式在 allow 规则、三种 PermissionMode 与已批绑定下仍硬拒，绑定未消费 |
| P03 | 通过 | 上限违规与硬禁目的地在审批与派发前拒绝，无审批记录；直接端口派发同样被拦 |
| P04 | 通过 | 非法 Schema、四种来源拒绝与 write-once 重复均零派发，补件请求不征询审批 |
| P05 | 通过 | 参数篡改、跨动作借用、跨主体借用、重复消费均拒绝；同动作恢复可重绑定 |
| P06 | 通过 | 五种 `check_action` 返回值均在策略咨询前阻断；已批绑定不能覆盖冻结；查询异常关闭动作 |
| P07 | 通过 | allow / deny / ask 证据同形，含版本、摘要、层级、规则、脱敏范围与关联；写入失败拒绝派发 |
| P08 | 通过 | 仅按工具名的策略可复现/分歧；需要未留存属性、冻结决定、参数层决定的记录返回输入不足 |
| P09 | 通过 | `test_policy_chain_real_wiring_m2t3.py` 覆盖真实 Controller 与 Harness 接线及原动作撤权恢复。Runner 与平台沙箱出口另有针对性测试 |
| P10 | 通过 | S01、S06 场景回归 |
| P11 | 通过 | 既有账本回归；补件结果从 claim 重放，零重判、零重派发；PostgreSQL 上三个派发竞争同一审批仅一次业务调用 |
| P12 | 通过 | T1f/T2/G3 指定回归与 Runtime 自包含检查，见下 |

## 验证命令

实现交接评论记录本轮实际执行的命令、退出码和结果；本文件只描述验证范围。隔离 PostgreSQL 验证使用任务专属容器 `postgres:16-alpine`，覆盖迁移漂移门禁、审批并发消费（内存 / SQLite / PostgreSQL 三层同一契约）、三个派发竞争同一已批绑定的并发消费与逐条证据落库、证据表不可写时拒绝派发、并发证据写入，以及持久审批决定与入口契约的进程矩阵。

复测覆盖真实 Controller/Harness 接线、审批恢复和原动作关联、S01/S06、G3 及 Runtime 自包含。沙箱组合用例通过生产 RuntimePort 和 ToolRegistry，使用容器后端替身记录实际调用的出口。Runner 全量在宿主默认长临时目录下有一项发布包回归失败，将 `TMPDIR`、`TMP` 和 `TEMP` 设为较短的 Windows 用户临时目录后，该用例单独复跑通过。

审批等待后的恢复对当前撤权有两道闭合的守卫：网关的权威预检在咨询审批门和消费之前复核，并以原动作 ID 记录拒绝证据；派发器的恢复准入校验可能更早一步以“主体不再有效”停止，任务以同一身份进入对账。两者均不消费审批、不派发。已结算动作在恢复时只读重放回执，不重新判定参数、不再次审批、不再次派发。`authorize_tool_call` 未显式传入审批引用时沿用调用上下文携带的引用，与执行器交接审批绑定的方式一致。

## 独立评审补充验证

- Controller 和 Harness 的冻结桩逐项核对服务端的工作区、Agent、Run 关联部署及原任务 ID。审批校验沿用签发时的绑定，避免用当前会话替代原任务。交互接管与固定流程在审批前执行同一预检。
- Harness 恢复时从已消费且匹配原任务和动作的等待记录取回平台审批引用。正常恢复只派发一次，撤权后恢复不消费审批、不派发。
- Runner 对提案只做预检，正式派发时重新校验。缺少必填参数时不进入审批等待，也不消耗本地审批。过期租约的审批例外在预检时只核对绑定。受管动作把判定、规则、策略摘要、作用域与动作关联写入本地证据，写入失败时停止派发。
- 旧策略层单独返回 `EXECUTE_SANDBOX` 时仍保留沙箱约束。离线复验核对留存的工具身份，不向实时审计队列发送事件。

## 待验证事项

- 资源侧强制执行点（PEP）与通用连接器契约属 M3-T1；本轮的进程内权限链不替代其生产验证。
- T4 合入后以正式冻结实现替换 Stub，完成三级冻结的实际联合验收。
- Runner 未声明平台字段来源，本轮不对 Runner 侧的平台字段来源守卫作验收结论。
