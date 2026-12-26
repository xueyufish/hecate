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

## SCIM、撤权与时效

SCIM bearer 在部署配置中绑定 `SCIM_ORGANIZATION_ID`。新建用户持久绑定该组织，
查询、更新、停用与删除限定在该范围。为部署启用同步时，IdP 通过明确的 `active` 断言续期，
通过 PATCH 或 DELETE 立即缩小权限。同一 Sponsor 的所有 Agent 在下一次已提交权威读取时体现
变化。原有无归属 SCIM 用户先通过租户核准补录或重新配置后进入托管范围。

SCIM 停用记录平台实际生效时间，保留原始停用事实并阻止旧活动断言清除停用。
SCIM 删除保留终止状态。治理人员可通过显式换绑为 Agent 指定另一个健康 Sponsor。
本地账户在已有管理权限下恢复后按当前角色和登记重查，Principal 的永久撤销保持终态。
IdP 暂不可用时，观测窗口和外部证据期限一起限制使用。已确认的 Principal 撤权优先于 Sponsor
证据不全。

| 配置 | 默认值和行为 |
| --- | --- |
| `SCIM_EVIDENCE_MAX_AGE_SECONDS` | 900 秒。连接器活动断言续期周期需短于证据上限。 |
| `AGENT_IDENTITY_MAX_AGE_SECONDS` | 300 秒。有效期还受 IdP 返回的 token 到期时间约束，由可信服务调度续期。 |
| 权威读取窗口 | 30 秒。消费方按每个授权边界实时读，过期点使用 UTC 的 `<=` 比较。 |
| 时钟偏差 | 统一 UTC，过期判定零宽限。生产部署需校准平台和 IdP 时钟。 |

受控 ASGI SCIM 请求记录从 PATCH 发起到首次受限快照为 15.945 毫秒，从 PATCH 响应到快照
为 4.618 毫秒。测量通过真实路由、bearer 验证、提交及新查询完成。
测试台数字只代表本地样本。生产 IdP 同步周期、网络延迟和撤权传播时限需要在授权的真实环境测量。
NHI introspection 目前通过受控 HTTP transport 验证。对已下发 NHI 证据，管理员可直接暂停或永久
撤销 Principal，未收到撤权事件的证据最迟在自身期限失效。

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
