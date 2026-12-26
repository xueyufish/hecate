# M3-T2 wake authorization and reconciliation

## S05 baseline reproduction

Baseline commit `ab7d3e91a2b76833b807e2297882e639d0116624`, tree
`3ee6822873c3d0df481dfce6b2dbcd4cd41ae32d`.

```powershell
.venv/Scripts/python.exe scripts/dev.py test tests/test_execution/test_task_control_service.py::test_pending_reconciliation_keeps_claimed_write_after_task_failed -q --tb=short
```

The baseline exited 1 with one assertion failure. The SQL action claim
succeeded, there was no outcome, the task entered `failed`, and ledger
recovery returned `pending_reconciliation=True`. The operational view
returned zero actions where the test expected one action attributed to its
original Run. Generated identifiers are omitted.

## 执行与结算边界

TaskControl 的普通补件、审批 RESUME、已验证端侧回调及 Child 和 Workflow 回调共用唤醒关口。Timer 在核对实际到期和原动作回执后重验。SQL Worker 在取得恢复租约、进入原执行之前重验。动作侧沿用 PlatformGovernance 的 RevocationView，覆盖 claim 后、审批消费前的重验以及派发前检查。现行资源 PEP 和原任务授权上限继续约束业务动作。

身份判定从原 Task 和首个 Run 解析发起人、Agent 和主键意义上的 Principal。后续 Run 必须匹配绑定。确认永久撤权通过任务 revision CAS 进入 `failed`，Worker 路径同时核验租约。暂挂、角色不足、身份证据过期和来源缺失保留恢复机会。对审批和参数绑定的预检不消费审批。取得合法恢复权限后仍需通过原有 token、revision、审批 CAS、当前租约及资源策略。身份读取与动作 claim 位于不同事务。实际不可逆执行仍由派发前检查和资源 PEP 保护，执行后失联留下待对账事实。

对账投影使用 workspace 限定的 SQL 分页，按 Action Ledger 主键关联原 Task 和 Run。未决动作与任务终态分开保存和读取。已 claim 非安全重放写入没有可信结果、或有显式未知写回执时进入对账。仅登记意图、只读、可安全重放的未完成动作和确定性回执不进入该投影。已有 `reconciliation_required` 任务诊断仍可读取。管理员从当前成员资格取得访问权，读取在请求事务审计。对账行不包含业务结果、结果引用或 claim token。故障与成功的空查询分别返回错误和空列表。

阶段一使用既有 Principal 生命周期事实，受保护的已准入任务缺少权威提供方时暂停。旧任务沿用已有治理契约。执行侧只消费 HECA-36 的身份事实。当前消费者要求带时区的观测，观测年龄最多一分钟，同时服从提供方给出的 `valid_until`。这个值是执行侧校验配置，生产 IdP 同步周期与撤权传播时限需随正式提供方实测。

## A01–A48 验收矩阵

| 编号 | 本轮证据 |
| --- | --- |
| A01 | 原基线单测复现，脱敏首败见上。 |
| A02 | `failed` 后原 claim 保持可见。 |
| A03 | 单测覆盖 `cancelled`，PostgreSQL S05 覆盖永久撤权失败。 |
| A04 | 后继 Run 保留前序原动作。 |
| A05 | 后继 Run 重新登记相同动作键仍只有一条对账记录，归属原 Run。 |
| A06 | 仅意图、只读、可安全重放 claim 以及确定失败均无误报。 |
| A07 | 正常完成且无未决动作的任务不进入告警。 |
| A08 | 持有效 claim token 写入可信成功后告警收敛。 |
| A09 | SQLite Workspace 隔离和 PostgreSQL 独立租户对照。 |
| A10 | OperationalError 测试区分账本不可用与成功空列表。 |
| A11 | 真实补件命令使用测试身份读取器重验并暂停或续行。 |
| A12 | 真实 RESUME 命令在校验审批之前重新读取原发起人。 |
| A13 | PostgreSQL S06 的已批准动作在 claim 后撤权，审批保持未消费。 |
| A14 | Timer 到期测试核对已撤权任务保留原 wait，无新增模型或工具调用。 |
| A15 | 已验证端侧回调经过公共唤醒关口，端侧回归通过。正式身份源负例待联验。 |
| A16 | Child Run 与 Workflow 回调经过公共唤醒关口，回调回归通过。正式身份源负例待联验。 |
| A17 | PostgreSQL S05 接管进程以当前已撤权 Principal 停止执行。 |
| A18 | 唤醒后撤权的动作关口和队列续行测试，加上 PostgreSQL S06 的派发前撤权。 |
| A19 | 测试读取器覆盖降为 VIEWER，S04 覆盖提交的用户停用。正式成员移除联动待验证。 |
| A20 | 既有冻结上限的单一权限链回归通过。正式身份升权与原上限交叉场景待联验。 |
| A21 | 测试覆盖观测过期与缺少身份提供方，继续保持原 wait。 |
| A22 | 风险解除后同一临时挂起命令可以重验，已经永久撤权终止的任务保持终态。 |
| A23 | 多进程 S06 修改 SKU 后旧审批保持未消费。 |
| A24 | 多进程 S06 的两个不同调用争用一份审批，一个调用被拒绝。 |
| A25 | 进程 barrier 后只见一个审批归属与一次工具派发。 |
| A26 | S06 受控 Hard Deny 层先于审批。既有真实 SecurityLayer 硬禁令回归通过。 |
| A27 | 旧 dispatch lease 对动作 claim 被实际 PostgreSQL fencing 拒绝。 |
| A28 | S05 原动作副作用未知时没有第二次业务调用。 |
| A29 | 第三个进程携旧 lease 和原 claim token 提交回执被拒绝。 |
| A30 | S05 拒绝旧所有权伪成功并持续告警。更广的业务回执来源联验延续 Gateway 证据。 |
| A31 | 三级冻结既有回归通过，同时撤权的正式身份联合场景待验证。 |
| A32 | 测试原发起人通过结果授权后撤权被拒绝，Task、Run 及 SSE 路由接入该检查。 |
| A33 | 真实新进程读取 PostgreSQL 中已提交的停用用户，测试身份提供方下补件唤醒被拒绝。 |
| A34 | PostgreSQL 真进程接管推进 fencing，旧 Worker 的 claim 和迟到回执均被拒绝。 |
| A35 | 受控 loopback HTTP 确认写入并返回 204，Worker 在保存结果前通过退出码 73 终止。 |
| A36 | 新进程真实接管，Principal 撤权使原 Task 变为 `failed`，管理员对账保留原 Run。 |
| A37 | HTTP 服务仅提交一次写，原动作 claim 一次，接管不重派。 |
| A38 | 迟到回执与接管在独立进程中竞争，原动作仍未知且没有权威结果。 |
| A39 | S06 使用独立进程实际争用 PostgreSQL 审批 CAS，覆盖篡改、硬禁令和 claim 后撤权。 |
| A40 | S05 同库不同组织和 Workspace 的控制任务用独立 Worker 成功完成，对账结果隔离。 |
| A41 | 待 HECA-36 合入后用正式 `read_principal_authority` 复跑。 |
| A42 | 待正式提供方验证停用发起人。 |
| A43 | 待正式提供方验证停用 Sponsor。 |
| A44 | 测试替身区分两个主体，正式的双主体绑定待联验。 |
| A45 | 测试替身覆盖过期观测，实际 IdP 同步与证据过期待联验。 |
| A46 | 测试替身覆盖撤权优先，正式多来源故障待联验。 |
| A47 | 待正式 Sponsor 撤权、真实 PostgreSQL 崩溃和未决 HTTP 写联合演练。 |
| A48 | 待主线整合、最终 Git Tree 独立评审及整合后的复跑。 |

## PostgreSQL 演练口径

S04 用测试提供方读取当前数据库里的用户状态，身份判断和 TaskControl 命令路径由新进程执行。S05 使用实际 SQL claim 和 fencing、真实 loopback HTTP 与真正进程退出。过期通过可注入的租约时钟推进，接管进程执行平台 Dispatcher。正常租户控制任务使用确定性的执行结果，隔离和持久化路径实际执行。S06 用两个独立进程和 barrier 同时进入生产审批和 claim 链，以已提交的消费归属和工具调用数观察效果。一般一次性绑定用于 CAS，带有效期的跨进程绑定单独验证会因既有时钟连续性规则拒绝。Hard Deny 过程使用受控策略层，库内 SecurityLayer 另有回归。上述场景未使用正式 IdP 或具名业务下游。

数据库使用本机 loopback 的一次性 PostgreSQL。Approval、Worker 和冻结测试配置 `HECATE_STEP6_POSTGRES_URL` 的 psycopg URL，Managed 审核测试配置 `HECATE_REVIEW_POSTGRES_URL` 的 asyncpg URL，Durable 与权限链组按各自夹具配置 `DURABLE_TEST_POSTGRES_URL`。报告省略连接凭据和任务、身份及动作的运行期原始标识。

## 验证记录


- `uv run --no-project --python 3.12 scripts/dev.py sync` 退出 0。首次 `scripts/dev.py doctor` 报告未安装托管 hooks，执行 `scripts/dev.py hooks install` 后重跑 `doctor` 退出 0。
- 以下测试使用 checkout 的 `.venv/Scripts/python.exe` 执行。各组可有重叠。

| 命令 | 退出码及结果 |
| --- | --- |
| `scripts/dev.py test tests/test_execution/test_task_control_service.py tests/test_execution/test_task_run_registry.py tests/test_execution/test_approval_decision.py tests/test_execution/test_timer_wait.py tests/test_execution/test_managed_channel.py tests/test_execution/test_m3_t2_wake_authorization.py -q -rs --tb=short` | 0，128 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_execution/test_kill_switch_admission.py tests/test_execution/test_kill_switch_managed.py tests/test_execution/test_kill_switch_cross_surface.py tests/test_channel/test_task_control_api.py -q -rs --tb=short` | 0，37 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_channel/test_task_control_api.py tests/test_execution/test_m3_t2_wake_authorization.py tests/test_execution/test_kill_switch_cross_surface.py -q -rs --tb=short` | 0，结果扣留改动后 25 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_channel/test_workflow_callback_api.py tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_agent_child_run.py tests/test_execution/test_workflow_approval_combo.py -q -rs --tb=short` | 0，105 通过，0 失败，0 跳过。 |
| `scripts/dev.py test packages/hecate-durable/tests -q -rs --tb=short` | 0，488 通过，0 失败，2 跳过。两个跳过都是矩阵中仅 PostgreSQL 适用的 SQLite 分支。 |
| `scripts/dev.py test tests/test_execution/test_approval_decision_postgres.py tests/test_execution/test_managed_lease_postgres_review.py tests/test_execution/test_kill_switch_postgres.py tests/test_core/test_policy_chain_postgres_m2t3.py -q -rs --tb=short` | 0，23 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_execution/test_m3_t2_postgres.py -q -rs --tb=short -o junit_family=legacy --junitxml=.pytest_cache/heca35-pg.xml` | 0，3 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_core/test_policy_chain_m2t3.py tests/test_layering_domain.py tests/test_execution/test_contract_purity.py -q -rs --tb=short` | 0，103 通过，0 失败，0 跳过。 |
| `scripts/dev.py check all` | 0，Ruff、格式和 mypy 通过。 |
| `git diff --check origin/main` | 0。 |

S05 最后一轮崩溃、接管和迟到回执进程 PID 为 3556, 34820, 47092，dispatch fencing 从 1 推进到 3，原 claim token 为 1。HTTP 实际写入一次，崩溃进程退出码为 73。接管后 Task 为 `failed`，旧回执未产生 outcome，原 Run 留有一条待对账记录。独立租户的控制任务正常完成。

S06 第一次跨进程竞赛使用带有效期审批，两个执行者均被既有重启时钟规则阻断。复验将跨进程过期语义保留为显式拒绝用例，并用已有的一次性无截止绑定演练 CAS。最终两个竞争进程合计一个已提交消费和一个业务调用。改参、Hard Deny、跨进程过期和 claim 后撤权各为零次业务调用、零次对应审批消费。

## 正式联验前置

当前主线仍需纳入 HECA-36。合入后在本任务分支 rebase，接入正式身份事实查询，核对系统触发来源、当前角色和授权上限、Sponsor 撤权、IdP 观测期限、权限恢复、回调及结果扣留。重新执行联合矩阵并对最终 Git Tree 独立评审。
