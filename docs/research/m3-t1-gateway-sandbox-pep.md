# M3-T1 · Gateway 资源强制执行与 Sandbox 隔离

## Sandbox 调用

平台入口为 `RuntimePort.tool_execute_sandbox(name, args, context)`，沿用
`PlatformGovernance.execute_tool(..., sandbox_only=True)` 和
`ToolRegistry.execute_sandbox(name, args, context)`。受信任的 Skill 包装配器将
`hecate_sandbox.sandbox.skill.ApprovedSkillBundle` 放在
`context["_approved_skill_bundle"]`。该对象携带工作区、已发布版本、原始 ZIP 字节及批准的
Python 路径。调用方从服务端解析包，使用控制面的调用关联填充执行上下文。

```python
result = await port.tool_execute_sandbox(
    "execute_skill_script",
    {
        "skill_version": approved_bundle.version,
        "package_sha256": published_package_sha256,
        "script": approved_bundle.script,
        "argv": ["summary"],
    },
    {"_approved_skill_bundle": approved_bundle},
)
```

返回 `exit_code`、`stdout`、`stderr` 和 `timed_out`。工作区、版本、脚本或摘要不符时
拒绝运行。ZIP 仅接收包内规范路径，拒绝链接、重复路径及超限包。执行镜像提供 Python
标准库，声明额外依赖的包会被拒绝。评估生产接入时需要独立确定包解析来源、有效能力和
依赖策略。

每次受控执行创建独立容器并在启动前检查 Docker 的实际隔离设置。镜像
`python:3.12-slim-bookworm` 必须预装在受信任 Docker daemon 中。容器使用 `none` 网络、
非 root 用户、只读根文件系统及限额 tmpfs。源代码经标准输入传输，进程清空继承环境，
容器退出后强制清理。隔离无法验证或进程状态无法确认时调用失败。默认
`AGENT_ENV_NETWORK_POLICY=deny_all`，管理的本地文件环境在需要网络或凭据隔离时拒绝 shell。

## Gateway 调用

将受保护目标的管理规格设为 `{"x-hecate-controlled": true}`，然后在 Gateway 进程的
`GATEWAY_RESOURCE_GRANTS` 中按完整工具名配置授权列表。注册与授权同时匹配才会派发。
授权结构由 `hecate.tools.gateway.connector.ConnectorGrant` 校验。

| 生效范围 | 字段 |
|---|---|
| 路由 | `target_id`、`workspace_id`、`destination`、`operation` |
| 已验证主体 | `actor`、`agent_principal`、`deployment_id`、`on_behalf_of`、`delegation_id` |
| 请求 | `environment`、`arguments_digest`、`expires_at`、`action` |
| 释放与写入 | `release_fields`、`write_receipt`、可选 `token_exchange` |

`arguments_digest` 使用 `hecate_governance.action.tool_arguments_digest(arguments)`。
REST `operation` 示例为 `GET /records/{id}`。MCP 使用上游工具名。已登记的 MCP
读操作需由接入方保证只读，返回 JSON 对象或承载该对象的 JSON 文本。受控工具调用示例为
`client.call_tool("records__lookup", {"id": "approved"})`。若仅授权字段 `eligible`，
Gateway 向调用方返回 `{"eligible": true}`，同时按原权限链核对审计及回执释放。重放前
复核当前目标、授权和接收主体。T0 Runtime 通过正常的 `RuntimePort.tool_execute` 出口
调用，要求有显式任务作用域绑定，并依据冻结的任务 egress 策略校验真实下游目的地。

REST 写入需要 T0/T1 环境、稳定的 `x-hecate-invocation-id`、一次性的已消费审批以及
持久决策证据。下游收到平台动作标识作为 `Idempotency-Key`。选择 `native` 时，下游
须返回该动作的 `action_key` 与非空独立 `receipt_id`，并在约定的去重范围内持久化两者。
选择 `manual` 时，一次派发后保持未知并交由人工核查。断连、超时、回执缺失或因果标识
不符时保留待对账语义。同一已认领动作不会盲目重派。普通数据读取得到的字段现值不会用于
证明写入成功。独立对账查询与自动结算的生产接线仍待完成。

REST OBO 令牌交换使用显式配置的 HTTPS 端点、受众、作用域和仅 Gateway 部署可读的密钥
引用。短期令牌只注入本次下游调用，交换后复核当前资源授权与平台撤权。真实令牌签发方及
下游范围验证仍需部署验收。受保护 MCP 当前要求隔离的注册，且仅接入无需令牌交换的只读
工具。没有具名共享高权限账号需求，S08 不适用。

## B01–B18 验收状态

| 条目 | 当前证据与缺口 |
|---|---|
| B01 | 受控 Sandbox 默认使用 `deny_all`，真实 Docker 只见 loopback。 |
| B02 | 容器检查失败时模拟用例确认零启动，实际容器在启动前通过检查。 |
| B03 | 隔离要求下管理的 LocalEnvironment 拒绝 shell。 |
| B04 | 容器内网络和凭据隔离通过。独立 Runtime 进程的网络部署边界与受控数据库出口待实现。 |
| B05 | T0 Runtime 经 Gateway 向本地参考 HTTP 服务发送真实受控请求。Skill 容器采用零网络，脚本业务访问桥接待实现。 |
| B06 | Docker 实测进程无宿主测试变量。真实 Gateway 与 Runtime 进程分离的凭据验收待完成。 |
| B07 | 绑定工作区、精确参数摘要、注册操作、目标和释放字段。专项测试覆盖超参数、目的地、接收主体和到期。跨租户生产链仍需联合验收。 |
| B08 | REST RFC 8693 交换使用模拟发行方验证作用域和主令牌拒绝。真实发行方、下游绑定和 MCP 令牌交换待验证或实现。 |
| B09 | T0 真 HTTP 返回最小字段，源数据未进入运行时响应。 |
| B10 | 变更接收主体或撤下许可后，回放被拒绝，未再次派发。 |
| B11 | REST 原生写回执和 MCP/REST 读回执在模拟下游测试中零重复派发。 |
| B12 | 缺回执或人工对账模式保持未知，重复请求保持单次派发。真实下游失联演练与自动对账待完成。 |
| B13 | 模拟下游仅返回目标现值时拒绝判定写入成功。真实并发变更演练待完成。 |
| B14 | 现有审批、撤权和三级 Kill Switch 回归及隔离 PostgreSQL 矩阵见任务交接。 |
| B15 | 独立测试 ZIP 通过生产 RuntimePort 和 ToolRegistry 在真实 Docker 执行。非标准库依赖、包解析及脚本业务访问生产接线待完成。 |
| B16 | 真实 Docker 单次执行验证隔离，包含独立 Runtime 进程和脚本业务代理的完整 S03 尚未通过。 |
| B17 | 历史 S06 与 T3 权限回归、专项网关 REST/MCP 正反例见任务交接。完整生产联合场景待确认。 |
| B18 | 未启用具名共享账号连接器，S08 不适用。 |

HECA-26 应在正式合入且接口复评后接入包解析与受控业务通道。当前 checkout 包含可验证的
实现与测试，完整里程碑仍需补齐表内的生产隔离、脚本代理和对账能力。

## 实际验证

以下检查使用 worktree 的 Python 3.12 环境。测试组之间的重复用例分别计数。

| 命令或测试组 | 实际结果 |
|---|---|
| `scripts/dev.py check all` | 退出码 0，Ruff 检查、格式与 mypy 通过。 |
| `scripts/dev.py test tests/test_tools/test_gateway/ tests/test_core/test_credential_governance.py -q --tb=short` | 退出码 0，169 通过，含 8 项连接器专项。 |
| `scripts/dev.py test tests/test_services/test_environment/ tests/test_services/test_sandbox/ -q --tb=short` | 退出码 0，125 通过、11 跳过。 |
| `scripts/dev.py test tests/test_execution/test_sandbox_contract.py tests/test_runtime/test_sandbox_router.py tests/test_runtime/test_sandbox_enforcement_integration.py tests/test_integration/test_environment_security_e2e.py tests/test_layering_sandbox.py -q --tb=short` | 退出码 0，42 通过。 |
| `scripts/dev.py test tests/test_core/test_policy_chain_m2t3.py tests/test_execution/test_policy_chain_real_wiring_m2t3.py tests/test_execution/test_harness_policy_chain_m2t3.py tests/scenarios/test_s06_mcp_rest_parity.py -q --tb=short` | 退出码 0，92 通过。 |
| `scripts/dev.py test tests/test_execution/ -k "revocation or kill_switch" -q --tb=short` | 退出码 0，64 通过、7 跳过，跳过矩阵由下项补跑。 |
| `scripts/dev.py test tests/test_core/test_policy_chain_postgres_m2t3.py tests/test_execution/test_kill_switch_postgres.py --tb=short -q` | 隔离 PostgreSQL 容器实测，退出码 0，13 通过。 |
| `scripts/dev.py test tests/test_services/test_sandbox/test_controlled.py -q --tb=short` | 退出码 0，6 通过，含 2 项真实 Docker 实验。 |
| `git diff --check origin/main` | 退出码 0。 |

T0 参考 HTTP 服务使用真实本地 TCP，REST 写回执、MCP 与令牌交换专项使用模拟下游。
Sandbox 段跳过项是现有镜像或集成条件受限的用例，真实 Docker 专项没有跳过。
PostgreSQL 两个测试组分别使用 asyncpg 和 psycopg URL，在同一个临时容器中运行。
