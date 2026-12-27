# M3-T3 企业身份映射、Sponsor 撤权与 AI 身份披露

## 登记与激活

`hecate.core.composition.principal_identity` 提供 `register_enterprise_principal`、
`resolve_enterprise_principal` 和 `refresh_enterprise_principal`。服务端从已授权操作
解析组织、Workspace、Agent 和操作人。IdP 须通过 HTTPS introspection 证实 `active`、
精确 `iss`、`sub`、目标 `aud`、`exp` 和 `identity_type=workload`。
`AGENT_IDENTITY_PROVIDERS` 按组织 UUID 配置 `issuer`、`introspection_url`、
`audience`、`client_id`、`client_secret` 和 `subjects`。每个 subject 明确绑定
`workspace_id` 与 `agent_id`。配置的来源和账户应专用于工作负载 introspection。

PrincipalRegistry 单独写入 Principal。已验证 issuer 和 subject 受部分唯一索引约束，
约束覆盖已暂停、撤销和已过期的登记。换绑需要当前 Workspace 管理员、最新 IdP 证据和显式
`allow_rebind`。Sponsor 使用 `owner_user_id`，由当前 Workspace 管理员登记或更换。
Sponsor 的账户、Workspace 成员资格和角色须有效，允许的角色为 admin 或 editor。
注册、换绑、生命周期与冲突审计使用稳定代码和平台定位标识。

部署注册、设为默认、对外发布通道启用或换绑，以及已有跟随通道的新版本生效，均在事务内
锁定并重验 Principal 与 Sponsor。工作区或 Agent 冻结仍经部署原有门禁检查。
Studio 可以先提交并发布供通道选用的版本，在外部通道激活时检查治理证据。

Alembic `006_principal_authority` 保留旧 Principal 和原有 IdP 字段。
历史记录在完成 Sponsor 补登记前处于待核实状态，带旧 IdP 字段的记录另需可信 IdP 补登记。
可用 `PrincipalRegistry.replace_sponsor` 明确补录既有合格 Sponsor，再按需调用
`refresh_enterprise_principal` 验证 IdP 绑定。永久撤销保持终态。
暂停中的已登记 Principal 需管理员显式恢复，并重新核实 Sponsor 及 IdP 时效。

## 权威查询契约

```python
from hecate.execution.principal_status import AuthorityState, read_principal_authority

snapshot = await read_principal_authority(
    db,
    workspace_id=verified_binding.workspace_id,
    agent_id=verified_binding.agent_id,
    principal_id=verified_binding.principal_id,
    initiator_user_id=verified_binding.original_initiator_user_id,
)
```

`principal_id` 来自 `AgentPrincipalModel.id`。Sponsor 由已绑定 Principal 解析，
发起人保留原始主体。状态、角色和当前成员关系来自同一条列查询。查询避开 ORM identity map，
保留调用方事务，并以 PostgreSQL READ COMMITTED 的语句快照观察其他事务提交的变化。
采用可重复读的调用方需新开事务获取新视图。数据库错误时返回 `authority_unavailable`，调用方负责
处理事务的后续状态。接口只读身份事实。

| 字段 | 契约 |
| --- | --- |
| `observed_at` | 平台完成权威读取的 UTC 时间。 |
| `valid_until` | 本次事实有效期上限，取本地短窗口与各外部证据截止时间的最小值。受限证据返回空。 |
| `revoked_at` | 当前限制中最早的已知实际生效时间。无权威时间戳时留空。 |
| `principal_state` | Agent Principal 本身的生命周期和可信登记状态。 |
| `initiator_state` / `sponsor_state` | 实时账户和成员状态。Sponsor 附带角色资格限制。 |
| `initiator_role` / `sponsor_role` | 仍有成员记录时的当前角色。 |
| `reason_codes` | 稳定的脱敏代码。主体和状态依据如下。 |

| 原因代码 | 含义 |
| --- | --- |
| `authority_unavailable` | 数据库权威查询失败，本次事实无法使用。 |
| `principal_binding_unverified` | 请求中的 Workspace、Agent、Principal 或组织缺失或不一致。 |
| `principal_suspended` / `principal_revoked` | Principal 明确暂停或撤销。 |
| `sponsor_binding_unverified` | 需要显式补登记 Sponsor。 |
| `principal_evidence_missing` / `principal_evidence_expired` | 外部 NHI 证据缺失或已过期。 |
| `initiator_unspecified` | 发起人为空，系统触发还需调用端独立证明。 |
| `{initiator,sponsor}_missing` / `{initiator,sponsor}_deleted` | 账户无法核实或已删除。 |
| `{initiator,sponsor}_membership_missing` | 当前成员资格缺失或已移除。 |
| `sponsor_role_ineligible` | Sponsor 降为当前治理规则不接受的角色。 |
| `{initiator,sponsor}_inactive` | 本地停用或 SCIM 停用已生效。 |
| `{initiator,sponsor}_source_mismatch` / `{initiator,sponsor}_evidence_expired` | SCIM 证据租户不符或已过期。 |
| `principal_missing` | 注册表在生产激活入口没有找到当前 Workspace 的 Principal。 |

M3-T2 在每次唤醒和派发边界重查事实。已确认撤权优先进入相应终止路径并保留对账；
暂停和缺证停止新动作，等待有权恢复。活动身份随后仍须过角色、策略、审批、租约和资源检查。
无发起人的运行只在调用端证明服务端系统触发后继续，且仍需有效 Principal 与 Sponsor。
`entry_service.py` 的 Agent ID 回退和 `task_control.py` 的 `platform-system` 回退均应纳入
消费端原始绑定核验。已认领但未知副作用的 S04/S05 联合验证随 M3-T2 进行。

## 渠道执行重验

已启用的 Published、Pinned 渠道和版本覆盖请求，使用服务端解析的 Workspace、Agent、
Principal 和 Sponsor。同一身份检查适用于指定生产 Agent 的 HTTP Chat、已绑定发布渠道的 IM
消息、A2A 和 MCP Chat。HTTP 使用已经认证的调用者身份，签名 IM 和服务端 A2A 使用受信的
渠道或部署绑定。未发布且没有 Principal 的 Studio 草稿仍可按原有授权试跑。

HTTP 在解析成功和等待会话锁结束后重验。IM 在解析发布路由和工作者出队时重验。
模型轮次、输出校验重试、每次实际 provider 重试或 fallback 和工具派发均重新读取当前授权。受治理的模型调用由应用控制重试次数，并关闭 SDK 的内部重试。流式响应已经发出时，后续受限内容停止
发送，HTTP SSE 返回稳定的 authority_unavailable 终止原因。已交付的消息保留。
执行检查不取得发布时的行锁，认证或数据库读取失败会阻断生产执行。公开拒绝信息不包含 Sponsor、
目录 subject 或治理内部标识。既有工具策略仍使用其 Agent ID 字段，权威查询以独立解析的
AgentPrincipalModel.id 为准。

## SCIM、撤权与时效

SCIM bearer 由 SCIM_ORGANIZATION_ID 限定组织。首次成功的新账号供应仍建立一次有界的初始
证据。普通 SCIM PUT、PATCH 的 active=true 事件可重复提交，只有独立的可信确认可以更新期限。
active=false 及 DELETE 仍立即限制执行，删除保持终态。对 Active、Suspended、Revoked 和
Unverified 的消费规则维持兼容，新增 {initiator,sponsor}_enrollment_pending 表明账户由可信历史
映射识别、组织认领尚未完成。显式停用或撤销的限制优先。

### 历史身份认领

1. 升级到 007_scim_evidence。迁移保留历史 sso_id、external_id、已有 SCIM 组织、到期时间及停用
   事实。它仅为受验证的目录绑定增加组织内唯一索引，并保留未确认的重复历史映射。
2. 从组织认可的历史映射或当前企业目录取得本地用户 UUID 与稳定目录 subject 的配对。将核准的配对
   作为 SCIM_LEGACY_BINDINGS JSON 对象部署到 SCIM_ORGANIZATION_ID 对应的实例。邮箱、单独的
   sso_id 或 external_id 只适合查找候选人。所有应用副本必须部署相同的映射，未完成的配对需保留。
3. 使用目标 Workspace 当前管理员凭据调用 GET /scim/v2/Users/legacy-enrollment 预检。
   返回本地 UUID 和启用状态，支持 offset 和 limit。该请求可用于逐页检查候选人，无数据库写入。
4. 核对组织、Workspace 和目录证据后，向 POST /scim/v2/Users/{id}/legacy-enrollment 提交
   {"confirm":true}。响应 state=enrolled 表示成功或已完成。state=conflict 表示已有组织、
   目录 subject 或配对存在冲突。管理员需先核查目录，修正或撤回错误配对，再重试。
5. 历史未归属账号成功认领后，其证据期限为空，须完成目录确认才可作为有效 Sponsor。
   已停用账号保留停用事实。已绑定同组织但缺少规范 subject 的账号也可经该入口补录，并保留原期限。
   认领后通常的 SCIM 停用、删除可按组织范围执行。操作保存本地账号、管理员和 Workspace 审计，
   响应及审计决策不返回目录 subject、邮箱或凭据。

### 同步模式和续期

标准 SCIM 推送处理属性、供应和限制性更新。对需要持续执行的账号，连接器在证据到期前使用同一组织的
SCIM bearer 调用 POST /scim/v2/Users/{id}/authority-confirmation。请求无需提交事件正文。
平台使用 SCIM_DIRECTORY_CONFIRMATION_URL 指定的专用 HTTPS 目录确认服务和单独的
SCIM_DIRECTORY_CONFIRMATION_TOKEN，向该服务 POST organization_id 和 subject。
响应须包含同一 organization_id 和 subject、严格递增的 version、布尔 active，以及带时区的
effective_at 和 valid_until。连接器的权威服务应提供本次当前状态证明和单调版本。同一账号的
周期性确认可返回相同业务状态，续期需要新版本和新鲜的生效时间。目录切换前要核对其 subject
和版本连续性。

确认时锁定用户并比较最后接受的源版本和生效时间。重复、乱序、未来生效及已过期的正面证明无权改变当前
期限。没有版本的限制性事件仍被执行，并阻止更早的正面证据恢复权限。正面确认不能恢复已删除账号。
本地单独停用的账号先经既有管理流程恢复。证据截止取 source valid_until 与
effective_at 加 SCIM_EVIDENCE_MAX_AGE_SECONDS 的较早者。连接器故障、错误组织、无可信来源或
证据耗尽期间，受管身份保持未核实或更严格状态。恢复可信来源后提交新确认。重放客户端时间、请求头或
旧正面事件无法更新期限。SCIM_DIRECTORY_CONFIRMATION_TOKEN 独立于入站 SCIM bearer。

SCIM_DIRECTORY_CONFIRMATION 审计记录配置来源、版本、源生效时间、观察时间、证据期限和处理决定，
且不持久化原始请求、Bearer Token 或完整 IdP 声明。业务侧通过同一权威快照观察已提交的停用和撤权。

| 配置 | 默认值和行为 |
| --- | --- |
| SCIM_EVIDENCE_MAX_AGE_SECONDS | 证据时间上限，默认 900 秒。 |
| AGENT_IDENTITY_MAX_AGE_SECONDS | 默认 300 秒，同时受 NHI 令牌到期时间约束。 |
| 权威读取窗口 | 30 秒，执行授权边界重新读取当前事实。 |
| 时钟偏差 | 比较使用 UTC，统一平台与目录时钟，过期以边界时刻为准。 |

目录请求失败会使同一源版本的旧证据失效。并发提交的更新源版本保留原证据。真实企业 IdP、IM 平台、业务租户和生产撤权传播 SLA 为 **production unverified**。

## 对外 AI 披露

`AI_DISCLOSURE_MODE` 默认 `required`，部署可显式配置 `off`。应用启动日志记录生效值。
Chat、Agent Chat 和发布通道 Chat 使用 `X-Hecate-AI-Generated: true`，浏览器可读取这一响应头，
流式只在响应头标识一次。IM 在 adapter 实发文本前加一行 `[AI-generated]`。
A2A 普通任务结果和最终状态事件通过 metadata 给出 `hecate.aiGenerated`。
标识在传输和序列化边界生成。模型原文、JSON Schema 内容、工具调用、签名原文和回执保持
各自原来的载荷。终端 metadata 仅包含 AI 标识。

## 验收矩阵

| 编号 | 结论与证据 |
| --- | --- |
| B01 | 通过。受控 introspection 登记并通过同一工作负载解析回 Principal。 |
| B02 | 通过。无配置、错误 issuer、非 workload、非活动和错误 audience 被拒绝。 |
| B03 | 通过。登记接口及适配分别覆盖不成对和缺失 subject。 |
| B04 | 通过。重复登记及 PostgreSQL 并发冲突得到确定性结果。 |
| B05 | 通过。错误 Workspace 和 Agent 绑定被拒绝。 |
| B06 | 通过。错误组织来源被拒绝，SCIM 其他组织的账户不可更新。 |
| B07 | 通过。缺 Principal 或未补录 Sponsor 时禁止新部署。 |
| B08 | 通过。删除、停用、移除成员和角色失权收窄权限，失权后新通道和重新启用均被拒绝。 |
| B09 | 通过。暂停和撤销阻断激活，撤销保持终态。 |
| B10 | 通过。隔离 PostgreSQL 保留历史重复映射，历史证据字段保持空。 |
| B11 | 通过。有效 bearer 发起 SCIM PATCH 后查询反映停用。 |
| B12 | 通过。SCIM DELETE 后 Sponsor 进入 REVOKED，后续活动断言被拒绝。 |
| B13 | 通过。本地账户停用在 PostgreSQL 跨连接即时可见。 |
| B14 | 通过。成员移除变成缺少资格，原移除时间可用。 |
| B15 | 通过。角色降级后返回当前角色，应用 Sponsor 资格限制。 |
| B16 | 通过。同一 SCIM Sponsor 的两个 Agent 同时受限。 |
| B17 | 通过。另一个 Sponsor 继续有效，外租户绑定被拒。 |
| B18 | 通过。换绑要求 Workspace 管理员并追加 Sponsor 审计。 |
| B19 | 通过。SCIM 暂停保留 Principal 生命周期，永久撤销禁止恢复。 |
| B20 | 通过。旧活动断言无法覆盖停用和删除。 |
| B21 | 通过。缺失、失败和过期来源返回 UNVERIFIED。 |
| B22 | 通过。Principal 已知撤权与 Sponsor 证据过期同时可见。 |
| B23 | 通过。执行域正式模块可独立导入和调用。 |
| B24 | 通过。快照包含正确 Agent、Principal、原发起人和 Sponsor。 |
| B25 | 通过。错把 Agent ID 作为 Principal ID 时拒绝核实。 |
| B26 | 通过。契约从绑定解析 Sponsor，接口无覆盖参数。 |
| B27 | 通过。已有 ACTIVE ORM 实例所在的 PostgreSQL 会话读到新撤权事实。 |
| B28 | 通过。UTC 观察、期限和实际撤权时间独立验证。 |
| B29 | 通过。等于证据截止点和已超过截止点均不放行。 |
| B30 | 通过。错绑、缺失和查询异常均为受限结果。 |
| B31 | 通过。空发起人有独立状态和原因，消费方系统触发证明待 M3-T2 联验。 |
| B32 | 通过。查询无 autoflush，契约和分层测试通过，原因和快照脱敏。 |
| B33 | 通过。真实 Chat HTTP 非流式响应返回平台标识。 |
| B34 | 通过。Chat SSE 响应标识一次，保留结束帧。 |
| B35 | 通过。IM 队列消费经 adapter 实发路径标识。 |
| B36 | 通过。A2A SendMessage 真实路由返回任务 metadata。 |
| B37 | 通过。A2A SendStreamingMessage 最终状态事件标识一次。 |
| B38 | 通过。请求中的关闭字段对强制披露无效。 |
| B39 | 通过。部署 off 模式保持既有交付格式。 |
| B40 | 通过。JSON Schema 输出和通道工具调用回归通过。 |
| B41 | 通过。披露位于响应 transport，现有审批、签名和执行输出回归通过。 |
| B42 | 通过。终端新增内容只有 AI 标识，身份查询不返回凭据或 IdP 声明。 |
| B43 | 通过。隔离 PostgreSQL 唯一索引并发测试通过。 |
| B44 | 通过。独立 PostgreSQL 连接提交撤权后既有会话可重查。 |
| B45 | 通过。PostgreSQL 观察到激活被撤权事务阻塞，撤权提交后激活拒绝。 |
| B46 | 通过。空库、带存量数据的基线库升级和单 Alembic head。 |
| B47 | 通过。身份、审计、分层和渠道回归。 |
| B48 | 通过。本页包含正式入口、调用示例、字段和原因，契约测试独立运行。 |
| B49 | 受控测试通过。记录实际配置和本地传播样本，生产 IdP 时限待验。 |
| B50 | 本轮本地相关回归与共享检查通过。最终提交树由独立评审确认。 |

真实企业租户、真实 IdP、实际 IM 平台和生产传播时限待授权环境验证。
M3-T3 先合入 main，M3-T2 随后接入并验证运行中撤权和未知副作用对账。


## 本地验证记录

使用 checkout 内的 `.venv/Scripts/python.exe`。组间用例有交集。

| 验证组 | 收集结果 |
| --- | --- |
| `uv run --no-project --python 3.12 scripts/dev.py sync` 与 `scripts/dev.py doctor` | 退出码 0。按仓库规则安装 hooks 后复跑 doctor。 |
| `scripts/dev.py test tests/test_enterprise tests/test_execution -k "principal or auth" -q -rs --tb=short` | 退出码 0。202 通过、17 跳过、1508 未选择。 |
| 身份回归与专项 | 退出码 0。88 通过，覆盖 `test_auth`、SCIM Users、IdP 映射、DeploymentRegistry、Step4、IdentityChain、TaskRunRegistry、Principal 状态。 |
| 渠道、发布与评估门禁回归 | 退出码 0。256 通过，覆盖 `test_a2a`、`test_channel`、IM 路由、Chat、发布通道、发布版本与评估门禁。 |
| `scripts/dev.py test tests/test_execution/test_live_input_restart.py -k default_deployment_cutover -q -rs --tb=short` | 退出码 0。1 通过、10 未选择。 |
| `scripts/dev.py test tests/test_layering_domain.py tests/test_execution/test_contract_purity.py -q` | 退出码 0。29 通过。 |
| `scripts/dev.py test tests/test_execution/test_m3_t3_identity_postgres.py -q -rs --tb=short` | 退出码 0。隔离 PostgreSQL 16 上 2 通过。 |
| Alembic `heads`、`upgrade head`、`current` | 退出码 0。空库和已装载旧数据的 `005_kill_switch` 基线库均到单个 `006_principal_authority`。 |
| `scripts/dev.py check all` 与 `git diff --check origin/main` | 退出码 0。 |

宽筛中的 17 项跳过为其他功能的 PostgreSQL 审批与冻结场景（5 项，需
`HECATE_STEP6_POSTGRES_URL`）和没有单一契约文件的样例（12 项，由具名绑定测试覆盖）。
本任务的 PostgreSQL 并发和迁移测试单开隔离库并实际执行。


最终代码调整后复跑受影响身份、Chat、IM、A2A、生产通道和评估门禁测试，102 项通过，退出码 0。


## 缺陷修复验收证据

| 验收项 | 本地证据 |
| --- | --- |
| RB01、RB23、RB35 | 在未改生产代码的基线上运行定向回归。活跃渠道停用后仍返回 HTTP 200，模型被调用一次。旧形状账号收到 HTTP 404，Sponsor 仍为 ACTIVE。重复活动断言把已过期的证据更新到未来。 |
| RB02–RB14 | test_channel_publishing 覆盖 Published、Pinned、版本覆盖、流式和非流式、会话排队、移除成员、降级角色、Principal 暂停及撤销、NHI 和 SCIM 到期、数据库故障，以及 provider 重试前的检查。停用后的新调用返回 HTTP 403，模型次数为零。已开始的流返回原有 HTTP 200，撤权后的内容由 SSE 终止事件替代。 |
| RB15–RB22 | 两类直接 Agent Chat、IM 出队、A2A 普通与 SSE 拒绝、MCP 运行和协议披露回归。IM 已收到的 HTTP ACK 保留，后续工作流派发次数为零。A2A 任务状态为 failed，模型及工具派发次数为零。 |
| RB24–RB34 | test_m3_t3_scim_enrollment 与历史身份测试覆盖待认领、管理员权限、组织绑定、重复映射冲突、幂等认领、脱敏和审计。实际 PATCH 停用成功、DELETE 后保留终态。 |
| RB36–RB46 | test_m3_t3_scim_freshness 验证重复、乱序、未来时间、组织错误、在线确认、来源故障和新版本续期。并发 PostgreSQL 测试用独立连接提交停用；延迟到达的旧正面证明保留 Suspended，并记录来源版本和 precedes_restriction。 |
| RB47–RB50 | 隔离 PostgreSQL 的 Alembic 空库和带历史账号的 005→006→007 分阶段测试，检查既有正面证据、停用事实和新索引，单 head 为 007_scim_evidence。 |
| RB51–RB53 | read_principal_authority 的签名及快照字段保持兼容。M3-T2 继续消费相同四态和 reason_codes，SCIM 存储及来源证据由身份提供方封装。 |
| RB54 | 由独立评审者核对待发布 Git Tree。 |

下一阶段以经评审、并入 main 的本任务提交为准。Agent A 通过 read_principal_authority 消费
enrollment_pending、evidence_expired 和现有四态。用户与渠道的原始服务端绑定继续作为调用输入。
集成环境使用独立测试专用数据库和模拟目录。真实目录提供方和生产传播时限保持待验。

## HECA-39 多来源限制与目录确认

P1-04 的独立复评发现，首次停用后的正面证明可跨过后续停用并错误放行 Channel 与 Durable。P1-05 的复评发现，原本由本地管理员停用的账号在追加 SCIM 停用后可被目录确认错误恢复。修复前结果见 HECA-39 任务书 §4.2、§5.2。

- `scim_disabled_at` 保存本次目录限制最早的已知生效时间。`scim_last_restriction_at` 保存本次目录限制的最新边界。普通 SCIM 停用采用服务端观察时间，可信负面证明采用来源生效时间。乱序的负面证明无法降低最新边界。
- `local_restricted` 独立表达本地限制。`local_disabled_at` 保存有记录的生效时间。添加或解除任一来源的限制时，同一事务投影 `active`。删除优先，待认领和证据过期仍由正式身份快照表达为 `UNVERIFIED`。
- 可信正面证明必须通过组织、主体、版本和来源生效时间校验，且生效时间严格晚于当前最新限制边界。UTC 比较保留微秒精度，相等拒绝。可信证明的期限取来源有效期和部署证据上限的较小值。普通 `active=true` 不恢复或续期。
- 目录请求在获取用户写锁前完成。回调通过 PostgreSQL 行锁刷新账号、校验组织与主体，再应用更新和审计。审计保存裁决、版本、证据期限及限制时间。`read_principal_authority()` 继续以一次读取提供原签名、四态及原因码。Sponsor、Initiator 的 `revoked_at` 取适用限制中最早已知的生效时间。

### 历史账号和人工恢复

`008_scim_restrictions` 接续 `007_scim_evidence`。迁移保持组织、主体、版本、期限和索引，保留已停用账号的目录事实，并为旧停用记录保守保留本地限制。旧版可能已丢失本地限制来源或后续目录停用时间，迁移用空 `local_disabled_at` 表示未知时间。已删除账号继续停用。部署时先停旧版身份写入方，再运行迁移并启用新版。

部署操作员可在隔离的管理会话中用以下只读查询列出待核验账号。由具备全局账号治理权限的操作员核对租户归属、本地停用审批和目录记录，记录批准人、账号 ID 与变更单。

```sql
SELECT id, scim_organization_id, scim_disabled_at, scim_last_restriction_at
FROM users
WHERE local_restricted AND local_disabled_at IS NULL AND NOT deleted
ORDER BY id;
```

确认后，在平台受信任的操作员进程内执行以下事务。`sessions` 是当前部署配置的异步会话工厂，操作员和审计组织 ID 来自已核验的变更单。

```python
from hecate_enterprise.scim.restrictions import set_local_restriction

async with sessions.begin() as db:
    changed = await set_local_restriction(
        db, user_id, restricted=False, operator_id=operator_id, audit_org_id=audit_org_id
    )
```

如果账号已受 SCIM 管理，解除未知来源的本地限制会在核验时建立一个新的目录边界，并清除旧证据。由组织的 SCIM 集成在目录确认身份可用后请求可信证明，其生效时间须晚于该边界。核对 `LOCAL_USER_RESTRICTION_CHANGED` 和 `SCIM_DIRECTORY_CONFIRMATION` 审计及最终身份快照。待认领账号仍须执行正常认领流程。

降级前保留数据库备份和限制清单，并暂停应用写入。迁移会拒绝在存在生效中的目录限制或 SCIM 账号本地限制时降级，防止旧版丢失来源和最新时间。普通本地停用在旧版仍通过 `active=false` 保留，独立时间须从备份和审计恢复。需要回滚而受限制阻止时，保持新版数据库并修复或恢复经核对的备份。

### RC 验收映射

| 编号 | 状态 | 验证证据 |
| --- | --- | --- |
| RC01 | PASS | 任务书 §4.2 修复前复评，`test_live_directory_confirmation_is_scoped_ordered_and_audited` 定向回归。 |
| RC02–RC08 | PASS | `test_live_directory_confirmation_is_scoped_ordered_and_audited`，覆盖首次和重复停用、最早与最新时间、两次限制间及等时证明、仅更新鲜的证明恢复。 |
| RC09–RC12 | PASS | 同一 SCIM 时效用例覆盖版本及来源时间倒退、普通更新、未来时间、过期、无效窗口与组织主体校验。 |
| RC13 | PASS | 任务书 §5.2 修复前复评，独立限制用例和联合场景覆盖修复。 |
| RC14–RC19 | PASS | `test_local_release_preserves_directory_and_deletion`、PostgreSQL `local_overlap`、Durable 联合场景覆盖独立写入、两个解除顺序与恢复。 |
| RC20 | PASS | `test_role_downgrade_and_expired_idp_evidence_leave_wait_retryable` 与 `test_m3_t3_principal_status.py` 验证证据过期继续暂停执行。 |
| RC21–RC23 | PASS | `test_local_release_preserves_directory_and_deletion` 和 SCIM 时效用例覆盖幂等、删除终态与本地登录。 |
| RC24 | PASS | 身份筛选回归，另由本地独立限制用例验证密码签发和刷新。 |
| RC25–RC28 | PASS | 隔离 PostgreSQL 上单 head、空库及两次 `upgrade head`，`test_single_head_and_upgrade_twice_is_idempotent` 和 `test_baseline_schema_matches_both_metadatas`。 |
| RC29–RC34 | PASS | `test_scim_evidence_upgrades_legacy_rows_and_preserves_existing_restrictions` 和 `test_release_of_unknown_local_restriction_requires_new_directory_proof`。 |
| RC35–RC38 | PASS | `test_postgres_scim_confirmation_racing_disable_cannot_restore_authority` 针对 `latest_boundary`、`local_overlap`、`monotonic_version` 各五轮，覆盖回滚。 |
| RC39–RC42 | PASS | SCIM 时效、认领回归及独立事务审计。 |
| RC43–RC45 | PASS | `test_m3_t3_principal_status.py`、PostgreSQL 用例在同一快照验证 Sponsor 和 Initiator。 |
| RC46–RC48 | PASS | `test_joint_scim_sponsor_authority_controls_initial_dispatch_and_durable_wake` 与 `test_initial_dispatch_holds_disabled_sponsor`。 |
| RC49–RC52 | PASS | `test_managed_wake_checks_platform_before_pull_apply_and_resume` 及联合 Durable、审批回归，覆盖重启、幂等和单次受控业务执行。 |
| RC53 | PASS | `test_confirmed_sponsor_revocation_wins_over_expired_initiator_evidence` 和永久撤销 Runner 场景。 |
| RC54 | PASS | `test_m3_t2_postgres.py` 的 S04、S05 三类主体、S06 及独立审批和租约专项。 |
| RC55 | NOT RUN | 对照上一节 RB01–RB54。Channel 与协议、SCIM、MCP、迁移及查询证据见本节，RB54 等待最终独立评审。 |
| RC56 | NOT RUN | 对照 M3-T2 文档 RA01–RA50。实时授权、Managed Runner、联合回归、隔离 PostgreSQL 见本节，RA50 等待最终独立评审。 |
| RC57 | PASS | `scripts/dev.py check all`、Runner 分层和契约回归及下列执行记录。 |
| RC58 | NOT RUN | 已核对单 checkout、单任务分支及线性迁移。PR 在发布步骤创建。 |
| RC59 | PASS | 本节提供模型、历史核验、人工恢复、回滚及脱敏证据。 |
| RC60 | NOT RUN | 待独立评审最终 HEAD 和 Tree，再发布和验证 CI。 |

### 联合验收与运行记录

- J01、J02 通过正式 SCIM 路由、Channel 执行授权和 Durable 唤醒。两次限制之间的证明返回 `precedes_restriction`。目录限制清除后本地限制仍阻止 Channel 和 Durable，唤醒保持 `requested`，令牌未消费，业务派发计数未增加。
- J03 使用受管平台路由和真实宿主。限制生效后，从平台拉取的命令仅可补交回执，先前拉到的命令无法消费令牌。重启后再次查授权，恢复后仅执行一次业务动作。
- J04 原始 Task 和 Run 保留。暂停期间保持令牌，合法恢复后消费一次。原始 Initiator、撤销优先级、审批重验与永久撤销由对应 Durable 和 Runner 回归验证。
- J05 使用隔离 PostgreSQL 复验 S04、S05 和 S06。S05 分别覆盖 Principal、Sponsor 和原始 Initiator。测试验证审批消费、租约、fencing、迟到回执和未决副作用对账。

通过当前 checkout 的 Python 3.12 虚拟环境执行任务书 §12。各组有交集，计数独立记录。

| 命令组 | 退出码 | 结果 |
| --- | --- | --- |
| §12.1 环境初始化、安装 hooks、`doctor` | 0 | 依赖与检查环境就绪。 |
| §12.2 SCIM 与身份专项（含独立限制测试） | 0 | 22 通过。 |
| §12.2 广泛身份回归 | 0 | 240 通过，33 跳过，1,511 未选中。21 项 PostgreSQL 用例由隔离数据库组覆盖，其余 12 项由专用绑定测试覆盖。 |
| JWT、API Key、密码、工作区切换及 OIDC/SAML/LDAP | 0 | 68 通过。 |
| §12.3 Channel 及协议 | 0 | 90 通过。 |
| §12.4 M3-T2 与 Managed Runner 联合回归 | 0 | 103 通过。 |
| §12.5 Runner、分层和契约 | 0 | 65 通过。 |
| §12.6 `alembic heads` 与两次 `alembic upgrade head` | 0 | 单 head `008_scim_restrictions`，两次升级成功。 |
| §12.6 PostgreSQL 执行、审批、租约及身份竞态 | 0 | 46 通过，包括 15 项身份时序测试和 S04、S05 三类主体、S06。首轮误用 `asyncpg` 运行需要同步 `psycopg` 的执行夹具，退出 1（24 通过，22 项初始化错误）。更正夹具连接后全组通过。 |
| §12.6 PostgreSQL 迁移和漂移 | 0 | 4 通过，包括带 `007_scim_evidence` 历史数据的升级。 |
| §12.6 MCP（独立空 PostgreSQL） | 0 | 8 通过。 |
| §12.8 `scripts/dev.py check all`、`git diff --check origin/main` | 0 | Ruff、格式、mypy 和 Git 空白检查通过。首轮 Ruff 发现一处测试上下文嵌套，合并上下文后复验通过。 |

生产企业 IdP、具名租户和生产撤权传播时延待验证。
