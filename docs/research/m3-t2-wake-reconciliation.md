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

阶段二基于合入 HECA-36 的主线 `79fc9571bed2530d8901c9e83cd3c0e6a6800933`（Tree `7c2023acdc574535b171ea4833ea1830f3c1cb50`）。执行侧直接调用正式 `read_principal_authority`。存在冻结授权上限、企业身份映射或已验证 Sponsor 绑定的任务使用实时身份事实。无这些能力的旧 Principal 保留已有生命周期和冻结检查。无人值守任务须从原持久化提交读取由可信调度器或事件入口写入的触发证明，证明与 Workspace、原 Run 和原身份链绑定。正式查询在 PostgreSQL READ COMMITTED 下每次读取：快照有效期取三十秒与 IdP、SCIM 截止时间的最小值，消费者同时执行一分钟观测年龄上限。M3-T3 的配置默认值为 OIDC 证据三百秒、SCIM 证据九百秒。每次唤醒和派发重新查询；生产 IdP 同步和传播时限依赖实际连接器，未声明生产 SLA。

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
| A15 | 已验证端侧回调经过公共唤醒关口，运行端侧回归。当前身份的拒绝语义由同一关口的正式身份专项覆盖。 |
| A16 | Child Run 与 Workflow 回调经过公共唤醒关口。回调回归和公共关口的正式身份专项分别覆盖。 |
| A17 | PostgreSQL S05 接管进程以当前已撤权 Principal 停止执行。 |
| A18 | 唤醒后撤权的动作关口和队列续行测试，加上 PostgreSQL S06 的派发前撤权。 |
| A19 | 正式查询读取持久化角色降至 VIEWER 和成员软删除，S04 独立进程分别验证停用与成员撤销。 |
| A20 | 实测发起人由 Editor 升为 Admin，合法读动作可执行，超出原任务上限的写入仍拒绝。 |
| A21 | 正式查询遇到过期 IdP 证据和缺失 Sponsor 绑定时保留原 wait。 |
| A22 | 风险解除后同一临时挂起命令可以重验，已经永久撤权终止的任务保持终态。 |
| A23 | 多进程 S06 修改 SKU 后旧审批保持未消费。 |
| A24 | 多进程 S06 的两个不同调用争用一份审批，一个调用被拒绝。 |
| A25 | 进程 barrier 后只见一个审批归属与一次工具派发。 |
| A26 | S06 受控 Hard Deny 层先于审批。既有真实 SecurityLayer 硬禁令回归通过。 |
| A27 | 旧 dispatch lease 对动作 claim 被实际 PostgreSQL fencing 拒绝。 |
| A28 | S05 原动作副作用未知时没有第二次业务调用。 |
| A29 | 第三个进程携旧 lease 和原 claim token 提交回执被拒绝。 |
| A30 | S05 拒绝旧所有权伪成功并持续告警。更广的业务回执来源联验延续 Gateway 证据。 |
| A31 | 逐项验证 Workspace、Agent、Deployment 冻结和 Sponsor 身份同时变化。暂挂时保留冻结拒绝原因，确认永久撤销时立即拒绝。 |
| A32 | 测试原发起人通过结果授权后撤权被拒绝，Task、Run 及 SSE 路由接入该检查。 |
| A33 | 真实新进程调用正式接口，分别读取 PostgreSQL 已提交的发起人停用和成员移除。暂停保留原 wait，永久撤销终止任务。 |
| A34 | PostgreSQL 真进程接管推进 fencing，旧 Worker 的 claim 和迟到回执均被拒绝。 |
| A35 | 受控 loopback HTTP 确认写入并返回 204，Worker 在保存结果前通过退出码 73 终止。 |
| A36 | 新进程真实接管，Principal 撤权使原 Task 变为 `failed`，管理员对账保留原 Run。 |
| A37 | HTTP 服务仅提交一次写，原动作 claim 一次，接管不重派。 |
| A38 | 迟到回执与接管在独立进程中竞争，原动作仍未知且没有权威结果。 |
| A39 | S06 使用独立进程实际争用 PostgreSQL 审批 CAS，覆盖篡改、硬禁令和 claim 后撤权。 |
| A40 | S05 同库不同组织和 Workspace 的控制任务用独立 Worker 成功完成，对账结果隔离。 |
| A41 | 正式 `read_principal_authority` 直接接线。联合专项使用实际身份和成员记录。 |
| A42 | PostgreSQL 真进程读取停用的发起人，命令暂挂且等待令牌未消费。 |
| A43 | 正式接口允许有可信来源的系统任务；Sponsor 停用后派发关口返回 `sponsor_suspended`。 |
| A44 | SQLite 和 PostgreSQL 均用不同的发起人及 Sponsor。两类撤权分别通过正式路径阻断。 |
| A45 | 持久化 IdP 证据过期时原任务暂停，已认领的未决外部写入仍可查；续期后重新授权。 |
| A46 | 发起人的真实 SCIM 证据过期时，已确认的 Sponsor 成员撤销仍终止任务。 |
| A47 | 真实 HTTP 写入及进程退出后移除不同 Sponsor 的成员关系，实际接管执行正式权限重验。原 Task 失败，账本告警保持归属原 Run。 |
| A48 | 主线整合与本地复验已执行，最终 Git Tree 待独立评审。 |

## PostgreSQL 演练口径

阶段二的 S04 由新进程通过正式身份查询读取 PostgreSQL 已提交的用户和成员状态。阶段一使用测试提供方的运行作为历史基线。S05 使用实际 SQL claim 和 fencing、真实 loopback HTTP 与真正进程退出。过期通过可注入的租约时钟推进，接管进程执行平台 Dispatcher。正常租户控制任务使用确定性的执行结果，隔离和持久化路径实际执行。S06 用两个独立进程和 barrier 同时进入生产审批和 claim 链，以已提交的消费归属和工具调用数观察效果。一般一次性绑定用于 CAS，带有效期的跨进程绑定单独验证会因既有时钟连续性规则拒绝。Hard Deny 过程使用受控策略层，库内 SecurityLayer 另有回归。上述场景未使用正式 IdP 或具名业务下游。

数据库使用本机 loopback 的一次性 PostgreSQL。Approval、Worker 和冻结测试配置 `HECATE_STEP6_POSTGRES_URL` 的 psycopg URL，Managed 审核测试配置 `HECATE_REVIEW_POSTGRES_URL` 的 asyncpg URL，Durable 与权限链组按各自夹具配置 `DURABLE_TEST_POSTGRES_URL`。报告省略连接凭据和任务、身份及动作的运行期原始标识。

## 阶段一验证记录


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

## 阶段二验证记录

下面的命令均从本任务 checkout 运行，使用其独立虚拟环境。代码基线为 HECA-36 的合并提交。各组可有重叠。

| 命令 | 退出码及结果 |
| --- | --- |
| `uv run --no-project --python 3.12 scripts/dev.py sync` 和 `scripts/dev.py doctor` | 均退出 0，hooks 就绪。 |
| `scripts/dev.py test tests/test_execution/test_task_control_service.py tests/test_execution/test_task_run_registry.py tests/test_execution/test_approval_decision.py tests/test_execution/test_timer_wait.py tests/test_execution/test_managed_channel.py tests/test_execution/test_kill_switch_admission.py tests/test_execution/test_kill_switch_managed.py tests/test_execution/test_kill_switch_cross_surface.py tests/test_channel/test_task_control_api.py -q -rs --tb=short` | 0，159 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_channel/test_workflow_callback_api.py tests/test_execution/test_attended_edge_wait.py tests/test_execution/test_agent_child_run.py tests/test_execution/test_workflow_approval_combo.py -q -rs --tb=short` | 0，105 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_execution/test_task_authorization_enforcement.py tests/test_execution/test_m3_t2_wake_authorization.py tests/test_execution/test_kill_switch_state.py tests/test_execution/test_m3_t3_principal_status.py tests/test_layering_domain.py tests/test_execution/test_contract_purity.py -q -rs --tb=short` | 0，93 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_execution/test_m3_t2_postgres.py tests/test_execution/test_m3_t3_identity_postgres.py -q -rs --tb=short -o junit_family=legacy --junitxml=.pytest_cache/heca35-final-pg.xml` | 0，HECA-35 五项真实跨进程演练通过。上游的两项测试因未设置专用迁移数据库连接而跳过，下一组单独补跑。 |
| `python -m alembic upgrade head` 连续两次，设置专用 `HECATE_M3_T3_POSTGRES_URL` 后执行 `scripts/dev.py test tests/test_execution/test_m3_t3_identity_postgres.py -q -rs --tb=short` | 两次升级及专项退出 0，2 通过，0 失败，0 跳过。 |
| `scripts/dev.py test tests/test_execution/test_approval_decision_postgres.py tests/test_execution/test_managed_lease_postgres_review.py tests/test_execution/test_kill_switch_postgres.py tests/test_core/test_policy_chain_postgres_m2t3.py -q -rs --tb=short` | 0，23 通过，0 失败，0 跳过。 |
| `scripts/dev.py test packages/hecate-durable/tests -q -rs --tb=short` | 0，488 通过，0 失败，2 跳过。两个跳过项为仅适用于 PostgreSQL 的 SQLite 变体。 |
| `scripts/dev.py check all` 和 `git diff --check origin/main` | 均退出 0，Ruff、格式、mypy 通过。 |

更换正式身份读取器后，原授权上限回归首跑有三项失败。预期可派发的只读工具因测试 Principal 未绑定 Sponsor 被拒绝。测试夹具补齐有效 Sponsor、Workspace 成员及角色，并在实际派发前将发起人从 Editor 提升至 Admin。复跑中合法读动作实际执行，原上限外的写入仍被拒绝，审批数仍为零。

S05 在同一台隔离 PostgreSQL 上分别验证了 Principal 撤销和 Sponsor 成员撤销，均真实提交一次 HTTP 写入。原进程均以退出码 73 退出，原 claim token 为 1，接管后 fencing 为 3。Principal 场景的崩溃、接管、迟到回执进程为 56688、32376、22936；Sponsor 场景为 41796、14068、4436。两个场景旧 claim 和迟到回执均被拒绝，权威 outcome 仍为空，原 Run 的未决动作继续出现在原 Workspace 对账视图，独立租户仍可完成任务。

正式身份联验使用本机 PostgreSQL 与确定性的隔离执行器。业务副作用由真实 loopback HTTP 服务计数。生产 IdP 通信、同步节奏和具名业务下游尚无部署数据。最终提交和 Git Tree 以实现交接记录为准，独立评审和 GitHub CI 属于下一阶段。

## HECA-37 执行侧身份重验

开发基线为 `df4bbc90a1b0dfacc961fb546d8b5a4f242b5709`，基线 Tree 为 `b6233486e736ad59ce0579ff553de036a428988e`。本节追加 RA 记录，原 A01–A48 保留为历史证据。

- **P1-01** 从 Task、首个 Run 与部署核对原始身份链，使用正式身份查询重读发起人、Principal 与 Sponsor。可信服务端触发仍需核对 Principal 与 Sponsor。确认撤销优先，临时不可核实或暂停保留原等待及重验机会。
- **P1-02** Dispatcher 在登记修复后、创建后继 Run 前以及进入执行器前检查身份。身份暂缓时以 CAS 保留队列任务和原重试次数。正常 Worker 与内联 Worker 在下一次领取前重新读身份，持续暂缓期间保持同一队列 revision。动作执行仍经过现有审批 CAS、claim、fencing 和资源 PEP。
- **P2-01** 受管交付能力协商使用 `wake_authority_version=1`。平台拉取接口核对已接受的 Task/Run 绑定，受管宿主在消费令牌前通过 `/managed/host/wake-authority` 重验，恢复执行还需要 `/managed/host/attempts` 返回对当前 Run 的授权凭据。暂停时仅发送可用于补交既有回执的命令元数据。旧宿主继续接收取消等非唤醒命令，唤醒须升级到支持重验的宿主。证据上传可显式使用 `starting_execution=false`，该响应不具备启动执行的授权凭据。

数据库读取与外部网络写入之间仍有竞态窗口。作用域、批准和租约的最终检查继续由既有派发及资源侧边界执行，已派发但未知的动作结果继续由对账处理。

| 范围 | 本轮证据 |
| --- | --- |
| RA01–RA10 | 修前两项定向测试退出 1。历史发起人已停用的补件返回 `applied`，Sponsor 已停用的首次提交进入 `waiting_input`。修后历史发起人停用时保持 `requested`，令牌未消费。实时角色、过期证据、Sponsor 未绑定、确认撤销优先和可信系统触发由 `test_m3_t2_wake_authorization.py` 验证。 |
| RA11–RA22 | 同步、异步、内联和无租约四条首次派发路径在 Sponsor 停用时执行器调用均为零，任务没有生成业务等待，重试计数为零。持续暂停时再次领取没有新 revision，恢复后仍使用初始 Run。登记修复与授权上限回归见 Task Control 和 Task Authorization 测试组。 |
| RA23–RA34 | 修前宿主未接入查询仍能应用 `resume`。修后真实 ASGI 传输覆盖 `provide_input`、`resume`、拉取后停用、恢复前停用、错误 Run、永久撤销、取消和迟到回执。停用阶段宿主工具调用为零，令牌未消费。恢复后实际受控工具调用一次，重复命令复用原回执。缺失、未知或不兼容的查询响应暂缓执行。 |
| RA35–RA42 | 隔离 PostgreSQL 与 loopback HTTP 执行 S04、S05、S06。S05 分别撤销 Principal、Sponsor 成员关系及发起人成员关系，每组实际 HTTP 写入一次，原 claim token 为 1，接管 fencing 为 3。旧 claim 和迟到回执拒绝，原 Run 保留未决对账，独立租户任务成功。S06 并发争用合计一次审批消费与一次业务调用。 |
| RA43–RA50 | HECA-38 合入后，在本分支 rebase 并执行跨任务联合验收和最终 Tree 独立复评。 |

### 本轮验证记录

按任务书 §11 的命令组执行。Windows 上通过 `.venv/Scripts/python.exe` 固定使用 Python 3.12。回归组中的新增测试与原测试同批运行，计数存在重叠。

| 命令组 | 退出码 | 结果 |
| --- | ---: | --- |
| `uv run --no-project --python 3.12 scripts/dev.py sync`、`scripts/dev.py doctor` | 0 | 锁定依赖已同步，仓库 hooks 已安装并通过环境检查。 |
| §11.2 执行、任务控制、注册、Timer | 0 | 128 通过。 |
| §11.2 受管、Kill Switch、Task Control API，另含受管 ASGI 回路和 Runner 协议专项 | 0 | 80 通过。受管接受绑定及重启场景追加后，24 项受管用例再次通过。 |
| §11.4 隔离 PostgreSQL | 0 | 20 项执行、租约、Kill Switch 与政策链测试，以及 9 项独立审批竞态，共 29 项通过。 |
| `pytest packages/hecate-runner/tests -q -rs --tb=short` | 0 | 591 通过，3 项 Windows 符号链接用例跳过。首轮 Windows 临时路径过长导致归档长文件名用例失败。缩短 `tempfile.tempdir`，使用当前 checkout 构建隔离镜像并设置 `HECATE_TEST_ISOLATED_RUNNER_IMAGE`，全量复验通过。 |
| `scripts/dev.py test packages/hecate-durable/tests -q -rs --tb=short` | 0 | 配置隔离 PostgreSQL 后 488 通过，2 项 SQLite 参数因需要 PostgreSQL 锁语义而跳过。 |
| `scripts/dev.py test tests/test_execution/test_m3_t2_wake_authorization.py tests/test_execution/test_managed_execution_loop.py tests/test_layering_domain.py tests/test_execution/test_contract_purity.py -q -rs --tb=short` | 0 | 57 通过。 |
| `scripts/dev.py check all`、`git diff --check origin/main` | 0 | Ruff、格式、mypy 及 Git 空白检查通过。 |

工作流中以系统身份运行的子任务通过受信的持久化父任务绑定重验发起人。已有工作流继续使用原租户键。新增回归使用有效且独立的 Sponsor，在父发起人停用后读取到 `initiator_suspended`。

S05 报告的崩溃、接管与迟到回执进程按撤权主体分别记录。Principal 组为 `29232 / 56736 / 6968`，Sponsor 组为 `26476 / 33684 / 48476`，发起人组为 `52036 / 59676 / 56800`。每组崩溃进程退出码为 `73`，接管与回执进程均为 `0`。

### 补充复验

- `scripts/dev.py test tests/test_execution/test_task_authorization_enforcement.py -k initial_authority_hold -q -rs --tb=short` 退出 `0`，2 项通过。过期 IdP 证据和权威查询不可用时，生产执行装配的测试模型、工具、审批登记及 Action Ledger 调用或记录均为零。
- 规划交接的 Workflow Callback、Attended Edge、Agent Child、Workflow Approval、Approval Decision、Kill Switch 和 Policy Chain 合并回归退出 `1`，244 项通过。唯一失败用例的合成 Run 缺少可验证的发起人和 Sponsor 绑定。补齐夹具后 `scripts/dev.py test tests/test_execution/test_kill_switch_state.py -q -rs --tb=short` 退出 `0`，21 项全部通过。
- `scripts/dev.py test tests/test_execution/test_m3_t2_postgres.py -o junit_family=xunit1 -q -rs --tb=short` 在父任务授权分支修正后退出 `0`，S04–S06 的 6 项全部通过。

## HECA-37 与 HECA-38 合入后的联合验收

HECA-38 通过 PR #466 合入 `main`。在原托管 worktree 将阶段一提交 `572d9d9faaa5d16c6fdb17ab1f3d7ce78921a019` rebase 到 `db4eb8c727a2d200527bca2e3ba39eaf2027f36c`，基线 Tree 为 `c84aa72a9f928139eda8d8db2a8bc1d2b29a9bec`。唯一文件交集是 `tests/test_execution/test_unified_entry_cross_surface.py`，两边夹具变更自动合并。执行侧继续调用 M3-T3 合入的正式身份查询。

| 编号 | 本轮证据 |
| --- | --- |
| RA43 | 已核对合入后的正式身份事实查询接口，执行侧无生产代码冲突。迁移后的隔离 PostgreSQL 上 M3-T3 身份并发与撤权可见性测试通过。 |
| RA44 | 待认领的 SCIM Sponsor 令首次 Durable 派发保持排队，受管调度器拒绝启动且工具调用为零。 |
| RA45 | 调用正式认领端点后仍需通过来源确认。确认后可以派发，通过正式 SCIM `PATCH` 停用后，Durable 与 Managed Runner 都保留未消费的等待令牌。 |
| RA46 | 人为过期的证据在重复或较旧的目录版本确认后仍拒绝唤醒。停用后重放认领与目录版本仍保持拒绝。 |
| RA47 | 同一合成租户的活动渠道入口授权关口和 Durable 执行共同拒绝待认领及停用的 Sponsor，新鲜证据通过两个关口。另复跑渠道发布和 IM 路由。 |
| RA48 | 对同一类正式 SCIM 事实完成首次派发、Durable 等待恢复、Managed Runner 拉取后应用及重启再派发验证。 |
| RA49 | 按阶段一矩阵、共享身份接口和任务书 §11 分组复验，命令组与退出结果见下。 |
| RA50 | 将本轮最终提交交由独立评审复核 Git Tree。 |

两条新联合路径使用真实 SCIM 认领、来源确认和停用路由。仅目录查询返回合成证明，平台和受管宿主通过 ASGI 实际交换命令与回执。认领返回成功时仍保持暂缓，直到第一份有效的目录证明提交。

| 复验组 | 结果 |
| --- | --- |
| §11.6 主体、IdP、披露、发布、IM，加统一入口交叉测试 | 66 通过，退出 0。M3-T3 PostgreSQL 独立迁移测试另有 3 通过，退出 0，Alembic 应用至 `007_scim_evidence`。 |
| §11.2 执行、Task Control、Timer、受管与 API | 174 通过，退出 0。新增 SCIM 场景及认领、目录新鲜度合并复验 33 通过，退出 0。最终定向复验 5 通过，25 项因 `-k` 筛选未选中，退出 0。 |
| §11.3 Runner 专项及分层、契约 | 120 通过，退出 0。 |
| §11.5 Runner 全量 | 591 通过、3 跳过，退出 0。Windows 使用短临时路径及既有隔离镜像 `hecate-runner-isolated:heca-37`。3 项因本机账户不支持符号链接而跳过。rebase 前后 Runner 源码包与构建输入一致。 |
| `scripts/dev.py doctor`、`scripts/dev.py check all`、`git diff --check origin/main` | 退出 0。Ruff、格式和 mypy 检查通过。 |
| §11.4 隔离 PostgreSQL | 29 通过，退出 0。S04、S05、S06 均实际运行。 |
| A01–A48 补充执行组 | Workflow Callback、Attended Edge、Agent Child、Workflow Approval、Approval Decision、Kill Switch 和 Policy Chain 共 245 通过，退出 0。 |
| §11.5 Durable 全量 | 配置隔离 PostgreSQL 后 488 通过、2 跳过，退出 0。跳过的是需要 PostgreSQL 锁语义的 SQLite 参数。 |

S05 在联合基线上复跑的进程、fencing 和实写计数如下。各组都验证原 Run 保留未决对账，旧 claim 与迟到回执被拒绝。

- principal 组崩溃、接管、迟到回执 PID 为 `[12580, 9056, 19172]`，fencing 为 `[1, 3]`，HTTP 写入 1 次，原 claim token 为 1。
- sponsor 组崩溃、接管、迟到回执 PID 为 `[37040, 35256, 50616]`，fencing 为 `[1, 3]`，HTTP 写入 1 次，原 claim token 为 1。
- initiator 组崩溃、接管、迟到回执 PID 为 `[51684, 31000, 20536]`，fencing 为 `[1, 3]`，HTTP 写入 1 次，原 claim token 为 1。

## PR #467 CI 返工

基线 `db4eb8c727a2d200527bca2e3ba39eaf2027f36c` 的三个同名作业通过。PR 初始发布快照 `aca1606d0bb23728716170dbe481fcac11bc18fe` 的 continuation、受管进程矩阵和全量测试分别报告 7、22、168 项失败。

- 工作流和受管场景由夹具显式绑定具有工作区角色的测试用户。等待恢复和 API 夹具补齐 Sponsor 登记、成员资格及用户记录。观察流夹具使用独立订阅者，分别验证凭证撤权与原发起者的业务结果访问约束。
- 交互式 Harness 对账仍按已持久化的运行记录收敛。恢复审批或接管运行时，在审批桥接及构建执行器前重验绑定和实时身份。
- 修复前，SQLite 单步工作流停在 `queued`，等待恢复的 input 用例因缺少 Sponsor 成员而以 `sponsor_revoked` 失败，两个命令均退出 1。修复后，工作流与等待恢复组合为 17 通过、3 跳过（SQLite 缺少 PostgreSQL 参数），退出 0。
- SQLite 受管场景 26 通过、1 跳过。隔离 PostgreSQL 容器上的 SC04、SC05、SC06 矩阵 49 通过。两组均退出 0。
- Harness、控制器、Worker、真实策略链、SCIM 唤醒及受管回归组合 135 通过。观察流 30 通过，命令边界 47 通过。各组均退出 0。
- PostgreSQL 子工作流 7 通过。审批恢复、固定流程、工作流审批与控制器跨进程矩阵合计 25 通过、2 跳过（真实模型未启用）。其余受影响 API、Harness 迁移及工作流子任务契约合计 248 通过。各组均退出 0。
- PostgreSQL continuation 补充批次 149 通过、1 失败（退出 1）。首次并行执行时 G3 断连测试未观察到预期的两条成功工具回执，独立串行复跑 G3 后 2 通过（退出 0）。
- 补齐夹具前的 PostgreSQL 合并批次为 47 通过、24 失败、2 跳过（退出 1）。补齐后，子工作流和四个跨进程文件见上，等待恢复、实时输入、Agent Child PostgreSQL 矩阵在独立数据库上合计 39 通过（退出 0）。
