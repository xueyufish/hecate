# M2-T4 · 三级紧急停止实施与验收

## 当前基线

HECA-25 在原 Multica 托管 worktree 的 `feat/m2-t4-kill-switch` 分支开发。初始基线为 `572a3ae7b8d5d2e0ae9c4ff7e650afa4ea99caa6`。M2-T3（HECA-24）通过 #449 合入后，T4 在原分支 rebase 到 `2df428378a5337f56ba5d8b715d3d033d96c3ec0`，并完成本地联合工程验收。

## 操作与持久化

- Task API 在 `/api/kill-switch` 提供当前状态、`/activate`、`/release` 和 `/audit`。写入须有有效的 Workspace 管理员成员关系。Agent 和 Deployment 以数据库归属核验，Deployment 查询从部署推导所属 Agent。三个粒度可叠加，解除一个粒度后继续应用其余有效冻结。
- `005_kill_switch` 从 T3 的 `004_tool_decision_evidence` 升级，持久化冻结状态和管理回执。操作号按工作区幂等，请求摘要绑定操作者、操作种类、作用域及原因。拒绝操作写入现有管理审计。
- 统一入口检查 Chat 同步和 SSE、REST、Schedule、Event、Child Run 和唤醒。创建与 PostgreSQL 冻结写入以工作区行锁排序，冻结继续允许合法的幂等读取并保留异参冲突。队列 Worker 在取得租约前和状态迁移前复核冻结。已排队任务在冻结期间保留，解冻后走原有调度和租约。
- 任务详情显示三层状态、管理员操作和审计。动作面板沿用实际台账事实，展示已记录参数摘要、结果、待对账标记及下游查询主体。失败后重试复用操作号和操作类型。冻结详情反映 T3 派发边界上的新动作阻断。状态查询失败时界面显示待核实。
- 受管入口在工作区冻结期间拒绝 pull、accept 和新执行关联，并停止发放新的工作租约。Agent 或 Deployment 冻结会保留相关待投递项，并拒绝相关 accept 和已有映射上的新执行关联。读取既有事实和上传回执沿用原鉴权路径。

## 验收范围

| 项目 | 证据 |
| --- | --- |
| K01–K03、K11 | 状态服务与真实 Task API 路由覆盖三级持久化、越权与错配、幂等、审计及叠加解除 |
| K04、K06 | 跨入口测试覆盖同步和 SSE Chat、REST、Schedule、Event、Child Run 和恢复入口，保留查询及既有回执 |
| K05、K07、K08 | Controller 在运行中、Deep Agents 在已有审批后、固定流程在派发前经过真实 T3 链拒绝新动作。PostgreSQL 在预授权后和实际认领后分别提交冻结，确认进到最终派发检查的调用未到达下游。冻结写入持有工作区锁时并发提交等待，并在锁释放后被拒绝 |
| K09–K10 | 独立进程读取冻结、保留排队任务，Worker 异常退出后由新 Worker 在解冻后接管一次。真实 Action Ledger 保留成功、确定失败和结果未知，无回执的已领取写入仍待对账，重复认领无执行权 |
| K12 | Vitest 覆盖管理员操作、解除重试、多个同时生效的冻结、非管理员视图和冻结期间的原动作证据 |
| K13 | 受管渠道覆盖工作区、Agent 和 Deployment 冻结。实际 Runner 在同一在途任务中验证三种冻结和断线时阻止新的业务写入，CLI 装配也覆盖已有审批后的最终复核，既有回执仍可读取 |
| K14 | HECA-24 合入后执行本地联合工程验收。真实生产外部连接器和资源侧强制执行点按 M3-T1 验收 |

隔离 PostgreSQL 使用 `HECATE_STEP6_POSTGRES_URL`、`HECATE_REVIEW_POSTGRES_URL` 和 `DRIFT_ADMIN_URL`。相关测试为每项开独立 schema 或临时测库。Alembic 单头为 `005_kill_switch`。测试覆盖 schema 漂移、真实 TCP 的 G3 断线恢复及持久入口。

```powershell
$py = ".venv/Scripts/python.exe"
& $py scripts/dev.py test tests/test_execution/ -k "revocation or kill_switch" -q -rs
& $py scripts/dev.py test tests/test_execution/test_kill_switch_postgres.py tests/test_execution/test_managed_lease_postgres_review.py tests/test_migrations/test_upgrade_drift.py tests/test_channel/test_g3_real_tcp_disconnect.py tests/test_execution/test_entry_contract_pg_e2e.py -q -rs
& $py scripts/dev.py test tests/test_channel/test_kill_switch_api.py tests/test_execution/test_task_control_service.py tests/test_execution/test_agent_child_run.py tests/test_execution/test_unified_entry_cross_surface.py tests/test_channel/test_task_control_api.py tests/test_api/test_run_action_evidence_api.py tests/test_api/test_run_stream_revocation.py -q -rs
& $py -m alembic heads
& $py scripts/dev.py check all
npm --prefix web test -- run-action-evidence tasks-page task-detail
& web/node_modules/.bin/tsc.cmd --project web/tsconfig.json --noEmit --incremental false
```

| rebase 前独立验证组 | 通过 | 跳过 |
| --- | ---: | ---: |
| Kill Switch 状态、准入、管理、跨入口、受管与证据 API | 76 | 0 |
| 隔离 PostgreSQL 紧急停止矩阵 | 5 | 0 |
| 隔离 PostgreSQL、迁移、G3、受管租约组合（新增准入竞态用例前） | 19 | 0 |
| REST、Task、Child Run、统一入口与 Run 回执回归 | 151 | 0 |
| 受管渠道与 G3 入口 | 46 | 0 |
| Durable Worker 与 Task API 等组合 | 99 | 1 |
| T1f 迁移门与 Runtime 自包含 | 24 | 0 |
| Web 动作证据、任务列表及任务详情 | 77 | 0 |

SQLite 组合跳过仅支持 PostgreSQL 的 Durable Worker 并发写入用例。隔离 PostgreSQL 紧急停止矩阵全跑。TypeScript 类型检查及共享 Ruff、格式和 mypy 检查通过。各组存在覆盖重叠。

## 受管 Runner 的停止边界

调度新执行时，Runner 通过 `/managed/host/attempts` 验证任务映射和冻结范围。受管动作授权及实际派发前调用 `/managed/host/action-revocation`。平台根据已接收的任务和原 Run 确定租户、Agent 和 Deployment。缺少映射、网络断开、无可核验响应或单次检查超过 30 秒时，拒绝新的受管动作。升级受管 Runner 前需先部署提供该端点的平台版本。已批准的动作仍须经过实时撤权检查。租约及审批约束继续生效，已派发的调用继续按原台账对账。

冻结传播以各次服务端权威查询为界。冻结提交后开始的查询读取已提交状态。已通过最后一次核验的调用按在途动作处理，平台和 Runner 保留真实结果或待对账记录。真实生产连接器和资源侧强制执行点留给 M3-T1 验收。

## 基于 T3 的联合验收

`PlatformGovernance` 在认领和审批检查后、调用业务 Registry 前再执行同一撤权层。隔离 PostgreSQL 的测试在真实权威边界拿到认领后提交冻结，验证拒绝层级为 `hard_deny`、原因是 `kill_switch_workspace`、下游零次调用。解除冻结后同一动作允许一次，随后再次冻结仍返回已完成的回执。Deep Agents 的审批恢复验证冻结后零派发且审批未消费。

| 本地验证组 | 通过 |
| --- | ---: |
| Controller、Deep Agents、固定流程与冻结状态 | 40 |
| 隔离 PostgreSQL 紧急停止与并发竞态 | 6 |
| 隔离 PostgreSQL 迁移、受管租约与真实 TCP G3 | 15 |
| 管理 API、跨入口、受管动作、G3 和 T3 权限链 | 106 |
| 受管渠道、Runner CLI 授权、离线与最后派发复核 | 40 |
| 任务控制、子任务、统一入口、回执和 Worker 回归 | 185（另有一项 PostgreSQL 专属用例在 SQLite 环境跳过） |
| T1f 迁移门、Runtime 自包含与 Harness 权限链 | 30 |
| Web 动作证据、任务列表及任务详情 | 77 |

`scripts/dev.py check all`、TypeScript 类型检查与提交 hooks 通过。

## 独立评审回归

- 交互入口在登记 Task 和 Run 的事务中对工作区加共享锁并复核部署，避免预检之后提交的冻结被漏掉。Agent 子任务在最终准入时通过父任务引用读取原部署，校验归属并复核冻结。测试覆盖预检后冻结、持锁并发提交以及子任务零创建。
- Durable Worker 和受管渠道按可派发任务计算批次。队首的冻结项保留，其他 Agent 的任务仍可执行。批次大小为一的回归覆盖冻结与解冻。
- 受管 Runner 在派发前被拒绝时保留授权结论，避免业务输出校验误报外部结果未知。管理状态读取失败或无法核实时，面板不再显示已确认无冻结。
- 评审复跑的隔离 PostgreSQL 组合覆盖并发冻结、跨进程、接管、迁移、真实 TCP G3、子任务及审批。Worker 的 PostgreSQL 并发写入用例在 PostgreSQL 参数下通过。前端任务组、Runner、Runtime 自包含、Harness 迁移、类型和格式检查通过。完整 CI 和 M3-T1 生产外部强制执行不在本地结论内。
