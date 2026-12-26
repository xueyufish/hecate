# M3-T1 · Gateway 资源强制执行与 Sandbox 隔离

## 受控 Runtime 和 Skill

`hecate.core.composition.isolated_runtime.run_isolated_runtime(port, *, source, skill_invocations, context=None)`
在独立的 Docker Runtime 工作进程运行服务端批准的 Python 工作负载。工作进程只能通过标准输入输出
向宿主申请执行指定的 Skill 槽位。宿主持有已绑定主体、Workspace 和任务授权的 `RuntimePort`。
每个槽位通过 `RuntimeSkillInvocation(bundle, package_sha256, argv, invocation_id)` 固定到包和动作。
`context` 的 Task、Run 和会话关联来自服务端。由外部账本认领的动作不能作为此层子动作的本地认领。

```python
from hecate.core.composition.isolated_runtime import RuntimeSkillInvocation, run_isolated_runtime

result = await run_isolated_runtime(
    task_bound_port,
    source='from hecate_gateway import call\nprint(call("execute_skill_script", {"slot": "summary"}))',
    skill_invocations={
        "summary": RuntimeSkillInvocation(approved_bundle, published_sha256, ("record-7",), action_ref)
    },
    context={"task_id": task_id, "run_id": run_id},
)
```

Skill 专属装配可直接复用 `RuntimePort.tool_execute_sandbox("execute_skill_script", args, context)`。
在可信上下文 `context["_approved_skill_bundle"]` 中提供
`hecate_sandbox.sandbox.skill.ApprovedSkillBundle(workspace_id, version, archive, script, required_dependencies=(), gateway_tools=frozenset())`。
`args` 包含 `skill_version`、`package_sha256`、`script`、`argv`。调用沿用
`PlatformGovernance.execute_tool(..., sandbox_only=True)` 和 `ToolRegistry.execute_sandbox`。
工具注册器校验 Workspace、版本和批准脚本，执行器再校验原始 ZIP 摘要和规范包内路径。

Skill 脚本在容器内可调用 `hecate_gateway.call("records__lookup", {"record": "record-7"})`。
仅 `gateway_tools` 中的工具名可进入宿主代理。代理按每次请求独立核对 T0 读 Grant、作用域、目的地、
当前主体、证据可写性及撤权。请求只有工具名和参数，没有可发往任意 URL 的网络接口，也没有令牌。
父 Skill 的审批与动作认领不会转交给子读请求。代理每容器至多接受 16 次调用，单向帧 16 KiB。
数据经最小字段投影后返回容器。宿主对使用 Gateway 的已结算 Skill 动作拒绝通过此入口回放历史 stdout。
接入 M2-T5 的持久执行层时，若要呈现由外部账本保存的 Skill 结果，须在外部回执释放点执行对应授权。

运行镜像为预置的 `python:3.12-slim-bookworm`，支持 Python 3.12 标准库和随包交付的 Python 模块及数据。
显式声明额外依赖时执行拒绝。该出口当前没有 pip 安装、联网下载或原生扩展支持。归档拒绝链接、重复
路径及超限条目。独立 Runtime 和每次 Skill 分别使用 Docker `none` 网络、非 root 用户、只读根文件系统、
无宿主挂载、限额 tmpfs 及清空环境。启动前检查持有的容器配置。每容器限额包括 128 MiB 内存、
0.5 CPU、32 个进程和 30 秒执行期限。运行镜像应由部署方预置和维护在受信任的 Docker daemon 中。

Skill 执行结果包含 `exit_code`、`stdout`、`stderr`、`timed_out`、`wall_time_ms` 与本地
治理 `action_ref`。运行期限和资源限制见上文，未采集 CPU 或内存实际消耗。进程退出状态未知时
抛出错误，避免制造成功回执。运行时或脚本直接访问受保护资源由容器网络边界拦截。

## Gateway 资源授权

受保护注册设置 `spec["x-hecate-controlled"] = true`。以完整工具名为键，在服务端
`GATEWAY_RESOURCE_GRANTS` 配置 `hecate.tools.gateway.connector.ConnectorGrant`。匹配必须唯一，
且注册、主体、环境、请求和结果都满足约束。撤下 Grant 后受保护注册继续关闭。

| 范围 | 字段 |
|---|---|
| 资源路由 | `target_id`、`workspace_id`、`destination`、`operation` |
| 已验证主体 | `actor`、`agent_principal`、`deployment_id`、`on_behalf_of`、`delegation_id` |
| 请求依据 | `environment`、`arguments_digest`、`expires_at`、`action` |
| 释放和出站 | `release_fields`、`write_receipt`、`receipt_lookup`、可选 `token_exchange` 或 `database` |

`arguments_digest` 使用 `hecate_governance.action.tool_arguments_digest(arguments)`。
REST 操作示例为 `GET /records/{id}`，MCP 使用上游工具名。读调用例如
`client.call_tool("records__lookup", {"id": "record-7"})`，结果只释放批准的标量字段
`{"eligible": true}`。受保护 MCP 使用独立连接注册。当前 MCP 只接入无需令牌交换的
声明只读操作，支持 JSON 对象或承载该对象的 JSON 文本。T1/T2 的环境上限仍使用已验证设备、
应用和窄能力名单。T0 Runtime 由冻结任务策略校验实际目的地。接收方、参数或权限变化后重验，
回执重放也校验当前 Grant 和目标。

### PostgreSQL 只读出口

在已有保护型工具投影上增加 `spec["x-hecate-database"] = true`，使用无凭据的
`postgresql://host:5432/database` 地址。工具仍用固定 GET 投影描述请求形状。
Grant 下的 `database` 由 `hecate.tools.gateway.database.DatabaseReadConfig` 解析。
示例声明 `parameters = ["record"]`，`statement` 为
`SELECT eligible FROM records WHERE tenant_id = $1::text::uuid AND id = $2`。第一个绑定值始终
是已验证 Workspace，之后是已校验的精确参数。注册期固定语句和参数次序。
Gateway 建立新的受限 PostgreSQL 连接并在只读事务内设置 `hecate.workspace_id`，供下游 RLS 使用。
业务数据库账号声明 `role`，密码通过仅 Gateway 进程可读的 `password_ref` 解析。
默认校验数据库 TLS，只有显式配置的数字 loopback 地址可关闭 TLS 校验以运行本地参考实验。
部署时授予专用低权限角色、列级权限及强制 RLS，固定业务查询，以释放规则投影结果。
受保护的数据库目标无写出口。

### REST 写入、因果回执和对账

本轮外部 Gateway 写入口要求已验证的 T1、稳定的 `x-hecate-invocation-id`、一次性的已消费审批，以及持久权威决策。
T0 Runtime 和 Skill 的代理当前为只读。获得认领权后且在派发前，将目标、目的地、操作和回执查询路径绑定到已有动作认领。下游收到
该动作的 `Idempotency-Key`。该键在调用者与同一目标的逻辑动作内稳定。下游需在实际业务事务
中将动作键与独立流水标识、参数摘要一起记录，并约定留存和去重期限。

- `write_receipt: "native"` 的直接响应须包含匹配的 `action_key` 和下游 `receipt_id`。
- 配置 `receipt_lookup: "/journal"` 后，调用方可以按原工具、原参数、原
  `x-hecate-invocation-id` 发送 `x-hecate-reconcile: true`。Gateway 只执行同一目标上固定的
  `GET /journal?action_key=<original-action>`。回执须匹配动作键、原参数摘要及非空因果流水。
  核验后通过已有账本条件写入完成，再走当前授权的回执释放。对账请求不会消费新审批。
- 超时、断连、流水缺失或证据不匹配保持待对账。同一动作重试零重复业务派发。
  `write_receipt: "manual"` 始终在一次派发后保留未知，供人工核查。
- 普通资源字段值不能作为动作成功证据。认领前的授权拒绝为确定拒绝。派发阶段无法建立结果时保留待对账。
  有因果回执才能将未知动作转为成功。

REST OBO 使用 RFC 8693。仅 Gateway 解析配置的 HTTPS 端点、受众、作用域和秘密引用，
服务端绑定被委派身份，短期令牌只注入请求。真实发行方测试见待验环境。共享高权限账号需由具名
系统提出接入需求才触发 S08。

## B01–B18 独立验收

| 条目 | 证据 |
|---|---|
| B01 | 默认 `deny_all`，真实 Docker 的受控进程仅见 loopback。 |
| B02 | 无法通过容器检查时模拟验证零启动，实际启动前检查生效。 |
| B03 | 受管 LocalEnvironment 拒绝不能隔离的 shell，Skill 路由只进入容器。 |
| B04 | 两个独立容器中的 Runtime 与 Skill 均不能直连参考业务 HTTP 和 PostgreSQL；服务端 Gateway 仍可访问授权目标。 |
| B05 | 独立 Runtime 请求批准的 Skill，Skill 经宿主代理与 Gateway 调用真实本地 HTTP；数据库窄读连接实际 PostgreSQL。 |
| B06 | 真实两个容器均读不到宿主注入的测试秘密，PostgreSQL 凭据仅在 Gateway 注入。真实 OBO 仍待部署验收。 |
| B07 | REST/MCP 跨 Workspace 无目标可调用，外部参数和目的地被拒绝。真实 PostgreSQL RLS 和字段投影返回当前租户结果。 |
| B08 | 显式身份、委派和授权作用域绑定；模拟 RFC 8693 发行方通过主令牌拒绝与交换边界，真实发行方待验。 |
| B09 | T0 经真实参考服务只返回最小业务结果，拒绝任务出口超范围。 |
| B10 | 接收主体变化、授权过期和撤下 Grant 都阻止回放，代理型 Skill 历史输出回放被拒绝。 |
| B11 | 真实 TLS 参考下游回执重放和恢复均无重复业务派发。 |
| B12 | 独立 TLS 服务提交业务写后断开，原动作保持未知；准确因果流水驱动账本结算，错误证据保持待对账。 |
| B13 | 同一记录由另一动作更新后按原动作流水恢复。字段已匹配但参数摘要不符的响应不会结算。 |
| B14 | 指定 T3、S06、撤权与 PostgreSQL 审批并发和三级冻结测试组见实际验证。 |
| B15 | 真实独立 Runtime 调用受治理 ToolRegistry 执行 ZIP，校验包及代理许可，另外验证未部署依赖被拒绝。 |
| B16 | S03 专项启动真正的 Runtime 和 Skill 进程并核对网络、测试秘密及合法代理；历史同编号审批测试不计入本项。 |
| B17 | 历史 S06 MCP/REST 权限一致性与本任务 REST/MCP 授权、跨租户、重放回归通过。 |
| B18 | 无具名共享高权限账号，S08 不适用。 |

## 外部环境待验和 M2-T5 接入

| 待验事项 | 所需环境与输出 |
|---|---|
| 真实 OBO | 提供支持 RFC 8693 的实际发行方、受控客户端、已验证 OBO 委派及具名下游受众。记录令牌受众、作用域、到期、撤权及拒绝结果，证据不能包含令牌。 |
| 具名业务系统 | 提供真实业务对象与租户、受限账号、同源流水查询和留存约定。重跑丢失响应、并发修改、重复派发和跨租户场景。 |
| 生产 PostgreSQL | 提供受信任服务器证书及专用受限账号，执行验证 TLS 的连接与证书错误路径。参考容器使用显式 loopback 明文选项。 |
| M2-T5 联合装配 | M3-T1 优先合入后，接入已发布包、冻结能力描述、可信 Task/Run/Action 关联和生产隔离入口。参考 Runtime 入口目前独立可用，现有通用 `hecate-runner` 启动路径未迁移。使用真实发布包重跑联合场景，并对接外部账本的结果释放。 |
| S08 | 接入提出具名共享高权限账号需求的业务系统后，以最小范围视图、绑定和审计证据验收。 |

第一本地提交 `ab48d1940e010bd13a7bde8363bc0fac2d76d7b0` 保留核准的 20 文件基线，Git Tree 为
`f26e5f1a99b74ce061514feda7ba4fe437adb8eb`。本报告中的新增验证针对后续实现提交。

## 实际验证命令

下列命令使用 worktree 内的 `.venv/Scripts/python.exe`。计数按测试组统计，组间可有重复用例。

| 命令 | 结果 |
|---|---|
| `scripts/dev.py check all` | Ruff、格式和 mypy 通过。 |
| `scripts/dev.py test tests/test_tools/test_gateway/ tests/test_core/test_credential_governance.py -q --tb=short` | 172 通过、1 跳过。包含真实独立 HTTPS 下游和 Docker 代理链。真实 PostgreSQL 用例在隔离矩阵补跑。 |
| `scripts/dev.py test tests/test_services/test_environment/ tests/test_services/test_sandbox/ tests/test_execution/test_sandbox_contract.py tests/test_runtime/test_sandbox_router.py tests/test_runtime/test_sandbox_enforcement_integration.py tests/test_integration/test_environment_security_e2e.py tests/test_layering_sandbox.py -q --tb=short` | 168 通过、11 跳过。真实 Docker 专项实际执行。原有环境矩阵根据镜像与集成条件跳过部分用例。 |
| `scripts/dev.py test tests/test_core/test_policy_chain_m2t3.py tests/test_execution/test_policy_chain_real_wiring_m2t3.py tests/test_execution/test_harness_policy_chain_m2t3.py tests/scenarios/test_s06_mcp_rest_parity.py -q --tb=short` | 92 通过。 |
| `scripts/dev.py test tests/test_tools/test_gateway/test_database_connector.py 'tests/test_tools/test_gateway/test_connector.py::test_runtime_t0_reaches_reference_over_gateway[True]' tests/test_core/test_policy_chain_postgres_m2t3.py tests/test_execution/test_kill_switch_postgres.py --tb=short -q` | 隔离 PostgreSQL 实测 15 通过，其中包含真实数据库出口与 Runtime、Skill 的实际 PostgreSQL 对端 TCP 拒绝。 |
| `scripts/dev.py test tests/test_execution/ -k "revocation or kill_switch" -q --tb=short` | 串行复跑 64 通过、7 跳过、1548 取消选择。并行首轮有 1 项工作区冻结用例等待终态超时，该用例在指定 T3 组及串行组通过。PostgreSQL 冻结跳过项由隔离组补跑。 |
| `git diff --check 4f343b6fcbc2e9ceb47401f96f0b1b3f1574dc03` | 退出码 0。 |

数据库专项只用于可丢弃的隔离 PostgreSQL。测试环境为临时 `postgres:16-alpine`，
宿主端口只映射在数字 loopback。建立受限角色 `hecate_reference_reader` 并为角色设置本次
测试密码。将无凭据地址设置为 `HECATE_GATEWAY_REFERENCE_DATABASE`，管理员连接设为
`HECATE_GATEWAY_REFERENCE_ADMIN_DSN`，读账号密码设为 `HECATE_GATEWAY_SECRET_REFERENCE_READER`。
将容器实际 IPv4 设置为 `HECATE_GATEWAY_REFERENCE_PEER`，让独立 Runtime 与 Skill 验证拒绝直连。
审批并发使用 `DURABLE_TEST_POSTGRES_URL` 的 asyncpg URL，三级冻结使用
`HECATE_STEP6_POSTGRES_URL` 的 psycopg URL。测试完成后停止本次临时服务。


## 独立 Runner 的隔离 worker

独立 Runner 可以通过可信 `runner.json` 的 `deepagents.isolated_worker_image` 选择隔离。托管 Deep Agents 任务要求配置此字段，值为本机预安装镜像的完整 `sha256:` ID。Runner 在既有提交及恢复流程中使用同一装配入口。部署时运行以下命令获取镜像 ID，并将它写入可信配置。更换 worker 镜像会改变 Harness 绑定，已有 checkpoint 需要沿用其原绑定。

```powershell
docker build -f docker/runner-isolated.Dockerfile -t hecate-runner-isolated .
docker image inspect --format '{{.Id}}' hecate-runner-isolated
```

Runner 宿主负责控制平面、租约、checkpoint 存储、模型流和已接受动作网关。独立 worker 运行实际 Deep Agents 图，只使用有上限且绑定当前 Run 的标准输入输出协议。模型调用和业务动作沿用宿主的现行治理，checkpoint 写入沿用宿主持有的 fencing token。Worker 以非 root 身份和只读根文件系统启动，只有 loopback 和独立临时文件区。Docker 在宿主运行，worker 不挂载 Docker socket、宿主文件或凭据。镜像或握手不可用、检查失败和绑定不匹配时会停止受保护的执行，原有对账流程仍管理未结算动作。

设置 `HECATE_TEST_ISOLATED_RUNNER_IMAGE` 为上面的镜像 ID，再执行 Runner 专项。测试从正常的提交与审批恢复入口启动 worker，并在 Runner 调用模型时检查隔离边界及监听端口不可直连。

```powershell
.venv/Scripts/python.exe scripts/dev.py test packages/hecate-runner/tests/test_deepagents_harness.py -q -rs --tb=short
```

### 托管 Runner 派发冻结 Skill

只有使用固定镜像、托管控制面和签名 Deep Agents 制品的 Runner Profile 可以声明 `execute_skill_script`。
在制品 Manifest 中将该工具标记为 `approval_required`，并由 Profile 将其列入 `tool_allowlist`。
工具的签名参数 Schema 只接受 `domain` 和受限的 `argv`。额外的 `x-hecate-managed-skill` 声明固定
`skill_version`、`package_sha256` 和目录内的 Python 脚本路径。Runner 验证制品签名并在运行中复验信任策略，
模型侧工具声明只包含业务参数。

平台运维在 `HECATE_MANAGED_SKILL_STORES` 中配置 enrollment UUID 到 Runner 权威 durable 数据库
连接串的 JSON 映射。生产中使用绑定到该库的只读身份，开放接受决定、动作认领、任务状态、提交关联、
派发租约和本地审批表的查询权限。数据库配置由平台持有，通过现有托管认证和 enrollment 查询选择。
Runner wheel 继续独立安装，隔离 worker 和 Skill 容器都没有该数据库连接。未配置的 enrollment 拒绝
Skill 派发。

托管请求只携带协议版本、Task 和 Run 的定位键、原动作引用和配置指纹。平台从 Runner 账本重新取回
已提交的参数、签名脚本绑定、原审批和当前租约。对后继 Run，平台检查它和原 Run 均属于同一已接受交付，
派发继续使用原动作身份。平台按原任务的冻结授权上限和当前 Grant 解析 Skill Catalog，再通过生产
RuntimePort、受控 Docker Sandbox 和 Gateway 执行。平台在派发和释放结果前复验租约、审批与撤权。

经 Gateway 授权的受限结果只返回当前活跃动作，Runner 动作账本记录成功状态。普通 Offload 不保存
Skill 工具响应。恢复过程中，如果 checkpoint 可能携带过去的 Skill 结果且缺少实时回执依据，Runner
进入待对账。历史结果需要同一平台边界重新证明其释放权限。

生产验收使用 [托管 Skill 端到端场景](../../tests/scenarios/test_runner_managed_skill_gateway.py)。
用例从独立安装的签名 Runner wheel 启动，实际运行隔离 Deep Agents worker 和 Docker Skill Sandbox。
审批恢复后，参考服务收到一次授权请求，模型只收到允许的字段，成功回执仍归属于原动作。
撤销 Gateway Grant 并重启后，Runner 保留已知成功的账本事实，拒绝重用包含受保护结果的 checkpoint。
该场景也在临时 PostgreSQL 上验证了通过独立只读身份核验 Runner 账本，Skill 包存储另有真实 MinIO 回归。

### 执行结算与回执扣留

托管 Skill 的 Sandbox 入口在调用执行器前记录已进入派发，并在首次回执复核前记录 Sandbox 的可信退出状态。
资源绑定在执行前持久化，用于核验动作和资源的关联。动作结算依据 Sandbox 结果及 Runner 原动作账本。
平台先区分执行事实，再决定能否披露内容。授权监控与执行同时结束时，已取得的退出状态继续用于结算。

| 情形 | 原动作账本 | 披露与恢复 |
| --- | --- | --- |
| 派发前明确拒绝 | 现有拒绝语义 | 禁止启动 Sandbox 或调用下游 |
| 退出状态确认成功，两次复核通过 | `succeeded` | 仅活跃动作取得受限内容，账本保留状态 |
| 退出状态确认成功，授权撤回、缩小或证据不可用 | `succeeded` | 托管通道只返回 `succeeded_withheld`，Runner 停在对账边界 |
| 派发后无可信退出状态 | `unknown` | 停在对账边界，禁止自动重派 |
| 退出状态确认失败 | `failed` | 仅保留脱敏失败诊断 |
| 租约已丢失 | 由当前持有者恢复 | 旧持有者无法结算或释放 |

后继 Run 使用原动作、参数摘要和审批。重启后的 checkpoint 缺少可供释放的实时证据时停止恢复。
共享 RuntimePort 签名、托管请求、动作账本枚举和数据库结构保持兼容。
旧 Runner 会把无法识别的扣留响应视为需要对账。

#### 动作结算所有权

受 dispatch lease 约束的账本 Hook 在同一事务中锁定租约、Task 和原动作，校验 lease holder、fencing token、过期时间、Task 与 Run 关联、claim holder 及 active claim token，再消费 claim 并写入结果。PostgreSQL 使用行锁，SQLite 使用写事务的 `BEGIN IMMEDIATE`。宿主确认幂等动作仍使用独立的确认路径。合法 successor 按 Task 持久化的待处理引用验证原 Run、工作区和动作身份，继续沿用原 claim 与审批语义。

失权是执行停止信号。旧 worker 丢弃实时 Skill 内容并退出执行。回执晚到时，可保留关联原动作的 `late_outcome_rejected` 事件，内容限于结果类别和 fencing 信息。接管者在缺乏足以确认权威结果的证据时进入对账，已经发出的非幂等调用保持一次。

#### 实时 Skill 输出契约

Runner 在确认当前租约、平台允许释放、stdout 类型及字节上限后，按 `tool_output_schemas.execute_skill_script` 校验实际输出。无配置时继续交付受控字符串。顶层 `type: string` 直接校验原始 stdout。其余 Schema 优先把有效 JSON 映射为对象、数组、字符串或标量。普通非 JSON stdout 作为字符串处理，结构化类型要求由 Schema 判定。每次只校验一次映射，组合 Schema 与本地引用仍按 Draft 2020-12 处理。无效配置在加载时拒绝，引用解析不访问外部网络。

| 执行事实 | 结算时拥有 dispatch lease 和 claim | 实时披露条件 | 权威结果及后续 |
| --- | --- | --- | --- |
| 已成功 | 是 | 当前授权和 Schema 均通过 | `succeeded`，实时回执一次交付 |
| 已成功 | 是 | 当前授权或 Schema 拒绝 | `succeeded`，仅记录 `succeeded_withheld` 并安全停止 |
| 已成功 | 否 | 任意 | 保留脱敏迟到证据，由接管者判定或对账 |
| 副作用未知 | 是 | 任意 | 保持待对账，禁止自动重派 |

账本和执行证据保存状态，不保存实时 stdout。Schema 拒绝诊断只记录稳定分类及动作标识。成功但扣留后的重启使用原账本结果，保护型输出不进入普通 Offload。

#### 接管和输出契约验证

在真实签名 Runner、隔离 worker、Docker Skill Sandbox 和 HTTP 参考服务下，首次和最终回执复核后分别完成不同 holder 与同名 holder 换代。SQLite 和隔离 PostgreSQL 的故障注入中，dispatch fencing token 均从 2 变为 3，原 claim token 为 1，Sandbox 退出码为 0，下游请求和审批消费各一次。接管前后均无旧 worker 的权威结果、模型工具消息或 Offload 文件，合法重启后进入对账。PostgreSQL 并发测试还验证独立进程无法在结算事务提交前更新 lease 行，并验证事务失败后 claim 和 outcome 一起回滚。

SQLite 和 PostgreSQL 上的匹配 Schema 均产生一次模型工具消息并正常完成；拒绝全部 Schema 的组合中，业务仍成功，账本保留扣留状态，模型工具消息及 Offload 均为零，重启无重派。PostgreSQL 场景使用独立 Runner 写入身份，平台读取身份有 SELECT 权限且无 UPDATE 权限。独立 worker 镜像中的实现文件已与测试工作树逐一核对摘要。

### 原 Run 的冻结能力

派发使用原 Run 的 `AgentVersion`、配置及资源清单，并与工作区、Agent、部署的不可变版本和 Task Catalog 核对。
签名脚本的名称、版本、包摘要、脚本路径和声明的 Gateway 工具须满足冻结证据及当前授权。
有版本标识的历史记录可以从同一不可变版本补齐缺失字段。缺少版本标识的历史记录必须已有同版本的 Task Catalog。
发生冲突时保留原 Catalog，拒绝派发。

### Offload 验收

场景测试对默认及自定义目录递归检查实际文件，并写入测试用 `.bin` 文件验证检测有效。
低阈值下，正常、扣留和恢复的受保护 Skill 结果不产生普通对象或引用。
普通大结果在同样的阈值下生成 `<namespace>/<digest>.bin`，并验证受控引用、内容摘要、授权读取及范围撤销后的拒读。

联合验证使用真实签名 Runner、隔离 worker 和 Docker Skill Sandbox。首次和最终回执复核分别注入撤权，
并覆盖字段缩小、监控竞争、丢失 Sandbox 完成回执、明确脚本失败、扣留后的重启以及冻结版本冲突。
检查同时核对原动作结算、原审批消费、参考服务请求数、模型消息和实际 Offload 目录。
隔离 PostgreSQL 复跑回执撤权和版本冲突，平台使用单独的 SELECT 身份读取 Runner 账本。
隔离 MinIO 复跑原生 MinIO 和 S3 兼容备份路径。Windows 上需要短临时目录运行归档长文件名用例，
本机权限限制的符号链接用例由跨平台 CI 补验。

### Strict managed Skill output validation

An explicit top-level string schema validates raw stdout. Otherwise the Runner
parses stdout as JSON and uses ordinary text only after a JSON syntax error.
Duplicate decoded object keys and unsupported numeric values withhold output.
JSON numbers and managed schema constraints are validated using exact rational
arithmetic with bounded token lengths and decimal exponents. The Runner
preserves the original stdout for valid releases.

The managed gateway scenario uses a test-only database trigger to record
committed approval consumption transitions. The observation distinguishes
these transitions from sandbox dispatches and HTTP requests. Approval check
attempts lack a separate test counter. Failing scenario runs store a unique JSON
record with stack locations and operation counts in the pytest cache.

The audit trigger fires on committed updates from an unconsumed approval to a
bound invocation. This includes updates from other Runner processes using the
same test database. Approval checks that return without updating the database
cannot be inferred from these events, so the attempt count is reported as
unknown. A measured zero has meaning only when the observer was installed.

Failure records include the database dialect, run identifier, last tracked
phase, commit and tree, and a digest of tracked worktree changes. Exceptions
are represented by type and stack locations. The evidence omits exception
messages, subprocess output, raw identifiers, and connection configuration.
