# M2-T5-R1 · S02 跨入口产物与分段隔离验收

## 当前结论

本轮复现并修复了 Controller 来源预取越过冻结任务上限、产物重复声明导致来源信息缺失、畸形证据来源按普通证据读取，以及证据预取和不受控写入并存的缺口。实现保存在 `fix/HECA-47-m2-t5-r1-s02-isolation`。对应实现提交为 `977adb1baa227b65d49db4b18743f7aebfb1eb79`。初始基线为 `1e8a2e7395910d4231a9dc7185746c2eed2a7a8b`，基线 Git Tree 为 `510ca11e42648947b46aa73b0eab50f92cc2cc43`。HECA-46（M3-T5a）已合入，集成基线为 `2c04b2a53b290d5ada50b70678fac4ac68aa5b05`。本节的实现提交为变基前记录。

原 M2-T5 A10 和 A11 要求同一 Artifact 的跨入口交接和端到端分段隔离。本轮验证了交接所需的持久来源、实时权限及 Controller 门禁，初次验证发现入口缺少显式引用消费路径。后续实现已接通 Chat、REST 和 Child Run，按宿主授权投影字段。A13 的既有 Gateway 重判和 A14 的权限链、冻结、发布回执与 Child Run 独立回归已执行，补验记录见文末联合验收。A16 的真实 Skill 包、Docker 与 T0 Gateway 独立专项已通过。

## 生产调用链与修复

1. 产物声明经 `EntryExecutionService._extract_artifacts()` 验证发布者、workspace 和有效 Evidence ID。`extract_declared_artifacts()` 保留每个可信 ID 的一个引用。`_persist_artifact_provenance()` 按 ID 顺序锁定有效行并重新读取，合并原来源及本次冻结来源。没有新增来源时照样从权威行读取已有分类，普通旧产物可以保留无来源的形式。
2. Durable Dispatcher 在每次来源读取时核对原始 Run 的 workspace 和 Task，取该 Run 的冻结来源与当前授权的交集。对于 Child Run，还从持久任务输入核对父任务、主体与工作区，再取父任务冻结来源及实时授权的交集。来源读取策略保留证据依赖集合与可用授权的不同语义。
3. `RuntimePort.evidence_query()` 对缺失分类的普通旧证据保持兼容，对已记录但畸形的来源元数据拒绝交付。同一 workspace 内已分类证据需要覆盖全部来源。
4. Controller 普通入口在启用受保护证据预取且存在有效工具时，将预取计入不可信输入和机密读取。拥有第三类能力的组合在首个模型调用前按既有 Rule of Two 拒绝。无受保护来源的写入正例仍进入正常的模型和动作治理路径。
5. 共享 Artifact 使用平台 Evidence 引用。Offload 继续通过原 workspace、task、run 绑定、可信存储元数据和当前作用域校验进行读取。Gateway 业务出口继续使用对应目标、对象、参数、审批和动作账本的现有校验。

## 初次验证发现的跨入口缺口

`BackendExecutionRequest.input_artifact_refs` 在基线内有序列化契约和 Stub 的消费实现。初始基线的生产 Chat、REST 和 Child Run 缺少按引用消费接线。普通 Controller 的工作区证据预取按作用域读取，Child Run 的正例专项通过已装配的真实 RuntimePort 读取证据。两者提供可复核的权限边界证据，显式引用交接、同一产物身份进模型和完整字段隔离仍待验。

建议由规划负责人复核现有引用契约的兼容消费方案。由宿主在入口接收 Artifact 引用，以权威 Evidence 行和消费主体的实时授权验证绑定。在读段向模型应用现有机密能力门禁，在写段仅装配服务端批准的字段投影。父子交接及恢复从持久事实重验同一引用、来源依赖和有效授权。设计复核确认的接线和后续实测见文末。

## 独立验收矩阵

“通过专项”对应具名、可重复的测试。统一受控业务样本尚待补齐的条目明确记录为部分或待验。

| 编号 | 结果 | 证据 |
| --- | --- | --- |
| B01 | 通过 | 真实 MinIO 下 `test_import_replacement_rollback_and_cross_workspace` 和 `test_frozen_skill_runs_in_docker_through_the_t0_gateway` 完成导入、冻结和执行。 |
| B02 | 通过 | `test_commit_with_package_binding_persists_and_reloads`、`test_resolve_package_downloads_and_verifies_digest` 查验完整包；T0 联合节点拒绝摘要变化。 |
| B03 | 通过 | `test_pg_entry_maps_owned_artifacts_and_rejects_foreign_refs` 核对真实 Evidence 行和终态引用。 |
| B04 | 通过 | 同一 PostgreSQL 节点核对 workspace 归属。 |
| B05 | 通过 | `TestDerivedArtifacts::test_declared_artifacts_inherit_the_frozen_source_scopes` 以新会话读取持久化来源。 |
| B06 | 通过 | 同一节点核对原来源与本次运行来源的并集，重新声明节点核对重复引用仅产生一个可信元数据记录。 |
| B07 | 通过 | PostgreSQL 产物节点和 `TestDerivedArtifacts` 核对无效、跨租户和已删除证据。 |
| B08 | 通过专项 | 受保护引用缺可信来源或字段授权时扣留。REST 拒绝后该幂等键仍可用于无引用请求。 |
| B09 | 通过 | Skill 旧文本、资产发布回归及 `test_source_evidence_read_withholds_malformed_classification` 的旧版普通证据正例。 |
| B10 | 通过 | `test_referencing_an_existing_artifact_preserves_trusted_sources_without_a_new_grant` 核对客户端来源字段无法覆盖持久化事实。 |
| B11 | 通过专项 | Chat 发布同一 Evidence ID，REST 从持久任务检索并消费获准字段。同键异引用返回 409。 |
| B12 | 通过专项 | REST Worker 成功终态携带可信引用。后续 Chat 按同一 ID 消费。 |
| B13 | 通过专项 | 生产父任务委派同一 Evidence ID。子任务持久层将引用与消息分存，子模型只收到获准字段。 |
| B14 | 通过专项 | 父任务根据验证过的 Child Run 回调重新读取获准字段。原始结果不进入可回放补件。 |
| B15 | 通过专项 | 父任务创建子任务后撤销父来源，子 Worker 零模型调用和零业务派发。 |
| B16 | 通过 | `test_model_requests_carry_only_approved_evidence` 在实际 Controller 模型输入核对当前主体无权内容。 |
| B17 | 通过 | `test_dispatched_evidence_retrieval_keeps_the_admitted_source_ceiling` 在实际模型调用核对历史任务的来源上限。 |
| B18 | 通过 | `test_pg_entry_maps_owned_artifacts_and_rejects_foreign_refs` 验证跨租户引用拒绝。 |
| B19 | 通过 | `test_model_requests_carry_only_approved_evidence` 覆盖同租户同 Agent 中的不同主体。 |
| B20 | 通过专项 | Deep Agents 的真实审批 checkpoint 唤醒后沿用原 Run，复核同一 Artifact 引用并完成获准字段派发。 |
| B21 | 通过专项 | 备份前的 Chat 只读入口用当前来源许可消费本轮业务 Evidence。 |
| B22 | 通过专项 | 显式 Artifact 与不受控写能力同现时，入口在模型调用前拒绝。备份前的只读入口正常完成同一业务引用读取。 |
| B23 | 通过专项 | Chat/REST 的成功终态以权威 Evidence ID 标识合成交接样本。 |
| B24 | 通过专项 | Controller 和 Deep Agents 的受控写段只获得宿主授权的 quantity。 |
| B25 | 通过专项 | 模型请求缺席干扰证据、原文标记和直接交付的 Evidence ID。 |
| B26 | 通过专项 | 受控写段模型可用工具仅为账户绑定 REST 操作。 |
| B27 | 通过专项 | 恢复后写段模型不含内部字段、原文或同作用域干扰 Evidence。子回调补件和跨 Run Offload 均按隔离边界执行。 |
| B28 | 通过专项 | 真实 MinIO 上同 Run 恢复读取成功，其他 workspace 的 Offload 读取拒绝。 |
| B29 | 通过专项 | Child Run 回调移除子模型原输出，父模型按当前父子授权重新取得 quantity。 |
| B30 | 通过专项 | 真实本地 HTTP 接收端每个合法参数收到一条请求，正文只有 note，值来自 quantity。 |
| B31 | 通过专项 | 同一合成 Evidence 经 Chat 终态、独立 REST Worker、Gateway 到账户绑定的本地 HTTP 接收端。 |
| B32 | 通过专项 | 真实审批 checkpoint 唤醒后只写获准字段。原动作重派、未知副作用及撤权场景均验证零新增 HTTP。 |
| B33 | 通过 | `test_commit_and_force_publish_hard_block` 和 `test_parent_egress_and_child_confidential_tools_refuse_delegation`。 |
| B34 | 通过 | `test_progressive_loading_and_dynamic_rule_of_two` 以及真实 MinIO、Docker、T0 Gateway 专项。 |
| B35 | 通过 | 真实 Skill Gateway 专项和 `test_controlled_rest_does_not_exempt_other_egress` 覆盖新增外发工具。 |
| B36 | 通过专项 | 显式引用与注册表中的不受控写入能力一起进入 Rule of Two，入口在模型调用前拒绝。两个引擎的限定写入保持正常派发。 |
| B37 | 通过 | `test_child_catalog_and_offload_use_the_delegated_surface` 及 Offload 组验证装配与读取边界。 |
| B38 | 通过 | `test_parent_egress_and_child_confidential_tools_refuse_delegation`。 |
| B39 | 通过专项 | `test_recovery_refuses_corrupt_or_rebound_catalog`、`test_restored_batch_rechecks_current_policy`。统一恢复交接待验。 |
| B40 | 通过 | 新 `write-only` 正例与已获准的 Skill、来源、Gateway 回归。 |
| B41 | 通过 | `test_commit_and_force_publish_hard_block`。 |
| B42 | 通过专项 | 同一显式引用交接在 Controller 和 Deep Agents 的账户绑定 HTTP 写段中执行。 |
| B43 | 通过 | `test_controlled_connector_grant_and_replay`、`test_write_receipt_is_bound_to_the_claim`。 |
| B44 | 通过专项 | Deep Agents 的同一投影写段改用其他业务账户，Gateway 拒绝且接收端零请求。 |
| B45 | 通过专项 | `test_harness_reauthorizes_settled_reference_receipt[fields]` 核对释放字段变化。 |
| B46 | 通过专项 | 同一节点的 `destination`、`actor`、`delegation` 参数。 |
| B47 | 通过专项 | 同一节点的 `parameters` 参数，另见 PostgreSQL 审批绑定变更。 |
| B48 | 通过 | 真实 HTTP 未绑定审批时写入为零，PostgreSQL 审批超限与硬禁分支记录业务调用为零。 |
| B49 | 通过 | `test_s06_approval_cas_across_independent_execution_processes` 校验参数绑定。 |
| B50 | 通过 | 同一 S06 节点有且只有一个成功消费归属、一条业务调用。 |
| B51 | 通过 | 同一 S06 节点的竞争失败分支，以及 `test_approval_consumed_by_another_invocation_blocks_dispatch`。 |
| B52 | 通过专项 | 新 Worker 尝试派发已完成的投影业务写入，账本及 HTTP 请求计数保持原值。 |
| B53 | 通过专项 | 本地接收端写入后丢弃回执。原动作保持 pending_reconciliation，后续零新增派发。 |
| B54 | 通过 | 跨入口写入组按 Run、Action Key、终态回执关联实际执行次数。 |
| B55 | 通过专项 | 产物发布后撤销当前来源，独立 Worker 执行时扣留，有稳定错误分类。 |
| B56 | 通过专项 | 提交投影写段后撤权，独立 Worker 零模型调用、零动作、零 HTTP 请求。 |
| B57 | 通过专项 | 子任务执行前撤父来源，父任务回放前撤子来源。两条路径都扣留且零新增模型或业务派发。 |
| B58 | 通过专项 | 恢复真实审批 checkpoint 前撤销来源；原审批许可可唤醒任务，模型和下游零新增调用，原审批未消费。 |
| B59 | 通过 | Gateway 的 settled receipt 回放与 checkpoint 拒绝释放专项。 |
| B60 | 通过 | 隔离 PostgreSQL Kill Switch 跨进程和认领后激活专项。 |
| B61 | 通过联合 | 同一 Evidence ID 和生产者、来源及字段绑定摘要经参考备份恢复后逐项核验。 |
| B62 | 通过联合 | 参考备份恢复验证完整 MinIO Skill ZIP、冻结版本、对象引用和包摘要。 |
| B63 | 通过联合 | 恢复后同 Run 读取、跨租户及撤权拒绝、对象或元数据缺失和内容摘要异常均执行。 |
| B64 | 通过联合 | 恢复后重验审批消费、冻结、已成功动作及未知副作用，重复派发为零。 |
| B65 | 通过专项 | 真实 MinIO、Docker Python Sandbox、T0 Gateway 和本地 HTTP 完成冻结 Skill 回归。 |
| B66 | 通过专项 | 隔离 PostgreSQL 完成入口、冻结、跨进程授权、审批和崩溃接管回归。完整恢复联验见 J 项。 |
| B67 | 通过专项 | 合入后执行 M2-T3、M2-T4、M3-T1 Gateway、M3-T2 与真实 Managed Runner 恢复回归。 |
| B68 | 通过专项 | 本报告只记录测试字段名、次数和分类。生产式全链路脱敏验收随 J15。 |
| B69 | 通过 | 共享 Ruff、格式、mypy、Git hook 安装状态和差异检查。 |
| B70 | 待评审 | 集成树的工程验证完成。独立评审及 GitHub CI 在后续步骤执行。 |

## 联合验收矩阵

J01–J16 在 HECA-46 合入后的同一集成树执行。端到端节点使用参考 Compose 和公开备份恢复入口。

| 编号 | 结果 | 验证证据 |
| --- | --- | --- |
| J01 | 通过 | 真实 MinIO 完整 Skill ZIP 随公开备份和恢复入口迁移到隔离目标。 |
| J02 | 通过 | 恢复核验 SkillVersion、逻辑存储、对象键和包摘要闭包。 |
| J03 | 通过 | 同一个真实 Chat 终态 Evidence 在备份前后具有相同归属、来源、发布者和绑定摘要。 |
| J04 | 通过 | 恢复后经实际 Chat 和 REST 入口消费同一 Evidence。 |
| J05 | 通过 | 其他租户的 Evidence 查询和无来源授权主体的 Chat、REST 请求均拒绝。 |
| J06 | 通过 | 真实 MinIO 上的 Offload 可由原 Run 读取，其他租户、其他执行范围和撤权读取拒绝。 |
| J07 | 通过 | 恢复后的第二阶段模型只收到获准字段，本地 HTTP 接收端只收到获准字段。 |
| J08 | 通过 | 备份前撤权的主体在恢复后仍不可读。REST 接纳后本轮撤权，后续派发零模型调用，零 HTTP 请求。 |
| J09 | 通过 | 原成功动作保持成功，原审批消费保持原归属，重复消费和重复请求均为零。 |
| J10 | 通过 | 恢复账本原未知动作仍待对账，不重新认领，重复派发为零。 |
| J11 | 通过 | 恢复前与恢复后重启均在 ASGI 启动前退出，显式放行前应用和 Worker 均未启动。 |
| J12 | 通过 | 放行后正例各派发一次，旧冻结、旧撤权及拒绝恢复审批后再利用均有效。 |
| J13 | 通过 | 删除真实 Offload 正文及可信元数据、篡改对象内容分别触发扣留，不返回内容。 |
| J14 | 通过 | 用另一工作区上下文读取已恢复的 Evidence、Offload 及 Run 动作账本均被拒绝。 |
| J15 | 通过 | 公开演练标准输出和错误不含部署密码及密钥。另取私有清单核对，未发现凭据或原文。业务输出及台账投影不含受保护原文。 |
| J16 | 通过 | 在同一合入后源树执行存储、Skill、治理、备份恢复、跨入口与 Managed Runner 回归。 |

## 实测记录

所有模型场景使用确定性模型替身。容器使用回环绑定和一次性数据库或对象存储。报告仅记录字段名、数量和判定分类。

| 分组 | 退出码 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: | ---: |
| Skill、发布、Controller、Child Run、统一入口、来源和 Deep Agents 恢复基线 | 0 | 354 | 0 | 0 |
| M2-T3、Kill Switch、M3-T2、Gateway、Offload、对象存储及分层 | 0 | 205 | 0 | 1 |
| 中间修复后的授权、Child Run 及跨入口回归 | 0 | 111 | 0 | 0 |
| PostgreSQL 与首次配置 MinIO 的组合 | 1 | 33 | 10 | 0 |
| 修正 MinIO 端点后的真实 MinIO、Docker、T0 Gateway 专项 | 0 | 21 | 0 | 0 |
| 独立隔离 PostgreSQL 入口、Kill Switch 与 M3-T2 跨进程复验 | 0 | 22 | 0 | 0 |
| 来源、Child Run 端口、旧来源生命周期、跨入口和 Controller 门禁 | 0 | 63 | 0 | 0 |
| Artifact 来源并集与权威元数据复验 | 0 | 3 | 0 | 0 |
| 入口、Controller 目录与绑定、权限链和分层复验 | 0 | 99 | 0 | 0 |
| PostgreSQL 最终产物发布节点复验 | 0 | 2 | 0 | 0 |
| Managed Runner 原样专项 | 1 | 13 | 1 | 0 |
| Managed Runner 合成 Sponsor 登记后复验 | 1 | 14 | 1 | 0 |

对象存储组跳过一个 Windows 不允许创建符号链接的测试。首次 MinIO 使用了 URL 形式的端点，SDK 未能建立对象存储连接，修正为主机和端口后全部补跑通过。Ruff、格式、mypy、Git hooks、doctor 和差异检查均退出 0。

修复前的定向测试分别观察到超出冻结范围的来源进入模型、同一引用重复出现且缺少权威来源、畸形分类仍可读取，以及混合工具面实际进入模型。修复后对照正例与反例，混合面零模型调用、零入账动作，写入正例仅看见 `write_file` 且无受保护预取内容。父任务撤权后，已创建 Child Run 的读取返回零条受保护证据。

- 跨入口写入回归每个场景观察到一条写入和同 Run 的一条成功动作回执。三个丢失回执场景分别观察到一条首次调用、零重复调用及一个 `pending_reconciliation` 动作。
- Gateway 已结算受限回执的行为比对按单个测试计数。首次请求为一条，恢复后请求数仍为一条，允许释放字段为 `eligible`。变更后恢复可见结果被扣留，未再次请求下游。
- 真实参考 HTTP 写入在审批绑定缺失时记录零写入。原动作首次写入为一条，测试故意引入的独立写入为一条，后续对账和回放使原动作新增写入为零。
- PostgreSQL 审批争用记录两个独立进程的业务调用数分别为零和一，持久消费归属唯一。参数变更、硬禁、到期及认领后撤权路径各记录零业务调用。

### 命令和环境

使用任务 checkout 的 Python 3.12 环境。下列测试组均通过 `.venv/Scripts/python.exe scripts/dev.py test <目标> -q -rs --tb=short` 运行，定向前后复现使用单个节点或具名测试类。

- 独立基线目标为 `tests/test_tools/test_skill_package_governance.py`、`test_skill_versioning.py`、`test_skill_version_packages.py`、`test_skill_dependency.py`，`tests/test_api/` 下的 `test_agent_versioning.py`、`test_agent_publication_receipt.py`、`test_skills.py`，以及 `tests/test_execution/` 下的 `test_controller_skill_catalog.py`、`test_controller_skill_binding.py`、`test_agent_child_run.py`、`test_unified_entry_cross_surface.py`、`test_unified_entry_execution.py`、`test_entry_service.py`、`test_task_authorization_enforcement.py` 和 `test_deepagents_governed_recovery.py`。
- 共享回归目标为 `tests/test_core/test_policy_chain_m2t3.py`、`tests/test_execution/test_harness_policy_chain_m2t3.py`、`test_kill_switch_admission.py`、`test_kill_switch_cross_surface.py`、`test_m3_t2_wake_authorization.py`、`tests/test_tools/test_gateway/test_connector.py`、`packages/hecate-deepagents/tests/test_offload.py`、`test_offload_integration.py`、`tests/test_core/test_object_storage.py` 和 `tests/test_layering_domain.py`。
- 真实环境使用 `postgres:16-alpine`、`minio/minio:RELEASE.2024-01-16T16-07-38Z` 和 `python:3.12-slim-bookworm`。通过 `HECATE_STEP6_POSTGRES_URL` 执行 `test_entry_contract_pg_e2e.py`、`test_kill_switch_postgres.py`、`test_m3_t2_postgres.py`。通过 `HECATE_M2T5_TEST_MINIO` 及其测试账号变量执行 Skill 资产治理文件。
- 定向复验目标为 `test_task_authorization_enforcement.py`、`test_agent_child_run.py::test_child_evidence_respects_the_parent_sources`、`test_unified_entry_cross_surface.py`、`tests/scenarios/test_m1t5a_source_scopes_lifecycle.py` 和 `TestDerivedArtifacts`。
- 入口最终复验目标为 `test_entry_service.py`、`test_unified_entry_execution.py`、`test_controller_skill_catalog.py`、`test_controller_skill_binding.py`、`test_harness_policy_chain_m2t3.py` 和 `test_layering_domain.py`。最终 PostgreSQL 复验执行 `test_pg_entry_maps_owned_artifacts_and_rejects_foreign_refs` 的同步及流式参数。
- 共享静态检查执行 `scripts/dev.py check all`、`scripts/dev.py hooks check`、`scripts/dev.py doctor`、`git diff --check origin/main`。

Managed Runner 使用当前锁文件构建的隔离镜像，设置镜像 ID 而非标签，并配置独立 PostgreSQL 主机查询及只读账本角色。原样运行 `scripts/dev.py test tests/scenarios/test_runner_managed_skill_gateway.py -q -rs --tb=short --maxfail=1` 时，`[none]` 预派发收到 `/managed/host/attempts` 的 HTTP 422，Sandbox、HTTP 业务请求和模型工具消息均为零。

补充运行使用 `pytest.main` 的同一目标和选项。仅在测试进程包装 `_seed_agent`，先断言 `read_principal_authority()` 返回 `sponsor_binding_unverified`，再以夹具管理员调用 `PrincipalRegistry.replace_sponsor()` 并提交。补齐授权后 `[none]` 通过。`[restart]` 在 `observe_delivery` 阶段超时，平台 SQLite 夹具在事件写入及重新登记时返回 `database is locked`。Runner 主机 PostgreSQL 上已观察到一次 Sandbox 调用并退出 0、一次参考 HTTP 请求、一次模型工具消息。恢复后的完整审批消费记录和终态未取得，余下参数因首个失败停止。后续需为 Managed Runner 平台侧提供隔离 PostgreSQL 夹具，再按原恢复断言复跑。

## 剩余验收

确认引用消费及字段投影方案后，使用两租户和一个具名合成业务样本，贯通 Chat、REST、Child Run、受控参考 HTTP 及恢复。HECA-46 合入后记录其合入提交和本任务新基线，完成 J01–J16 后以该集成树送审。真实企业模型、企业 IdP、OBO 和具名企业下游是后续生产联验项。

## 设计复核后的继续实现

在 `71045169e39f0b4b23aa9649bbd8285ff580a66d` 上复用原任务分支。本轮按 [设计复核] 的边界验证平台显式引用，保留独立的 PostgreSQL Managed Runner 夹具。HECA-46 尚未合入，J01–J16 仍待在集成树执行。

### 同一 Evidence ID 的入口观测

`tests/test_execution/test_m2_t5_r1_artifact_transport.py` 使用生产 Chat、REST、持久 Worker 及委派回调。生产端从同一条合成 Evidence 发布引用，另有同租户同作用域的干扰证据。Chat 消费探针使用具备来源授权的只读 Agent 和真实证据预取装配。只读探针检查原文和干扰证据是否进入模型，委派探针观察实际子执行和父回调。

初始正例探针退出 1，共 6 个失败。

| 路径 | 实际结果 | 需协调的生产接线 |
| --- | --- | --- |
| Controller Chat 同步或 SSE 生产 → REST | 同一 Evidence ID 已在 Chat 终态被接受。REST 返回 201，持久任务输入仅保留原消息，显式 Artifact 列表未保留。 | `execution/task_control.py` 持久化和恢复结构化引用，并保证规范引用参与幂等摘要。 |
| Agent Chat 同步或 SSE 消费 | Agent Chat 接收请求并执行模型，消耗端未出现指定 Evidence 字段。同一作用域的干扰证据和原文标记也未出现。 | `channel/api/v1/agents.py` 与 `channel/api/v1/chat.py` 贯通可选引用，交给宿主验证。 |
| REST 生产 → Chat | 真实 REST Worker 完成 Tool 调用，原运行成功。Run 终态投影缺少已接受的 Evidence ID，因此阻塞 Chat 的权威消费。 | `execution/dispatch_orchestration.py` 传递经验证的输出引用，`execution/task_run_registry.py` 在持久终态收敛时保留它。 |
| Chat 产物 → 父子委派和回调 | 父子均成功，结构化委派字段在子任务持久层只出现为模型消息正文。按 ID 重新授权和字段投影待接通。 | `execution/agent_child.py` 由宿主绑定显式引用，`execution/task_control.py` 在持久父子回调边界只接收获准的字段。 |

统一入口现在对暂时无法持久绑定的非空或畸形 `input_artifact_refs` 返回 HTTP 422，在创建任务和占用幂等键之前停止。同步与 SSE 生产的两条保护测试验证了 422、无额外工具派发，以及相同幂等键随后可正常创建无引用任务并重放。未接通的四个探针用严格 XFAIL 保留，仅对已经复现的传输缺失分类生效。通过的门禁证明独立防护生效，同一产物完整交接及写段字段的实达仍待验。

### PostgreSQL 平台与恢复

`tests/scenarios/test_m2_t5_r1_managed_recovery.py` 复用现有 19 个安装式 Runner 参数。平台应用与命令账本使用独立的 PostgreSQL 宿主 schema，Runner 主机账本使用另一个一次性 schema，并配置只能读取该 schema 的角色。合成主体通过正式 Sponsor 登记服务绑定。Managed Router、审批、Gateway 与 Sandbox 维持实际运行路径。

`scripts/dev.py test tests/scenarios/test_m2_t5_r1_managed_recovery.py -q -rs --tb=short --maxfail=1` 退出 1。初版夹具的操作员认证及命令账本已补齐。最终全 PostgreSQL 配置 `[none]` 通过，完成原用例对一次沙箱派发、一次参考 HTTP 请求及唯一审批归属的断言。首个 `[restart]` 在拉取恢复所需的命令时超时，此次失败记录含零 Sandbox 派发、零参考 HTTP 请求、零模型工具消息。未观察到最终审批消费或恢复终态，剩余 17 参数在首个失败后尚未执行。

实际拉取记录显示 PostgreSQL 生成的 UTC 游标带 `+00:00`。Runner 的 `ManagedChannel.pull_once()` 直接把游标拼接进查询串，HTTP 参数解码将加号转为空格，平台拒绝解析。对现有函数捕获其发出的 URL，使用 HTTPX 读取参数也独立复现同一缺陷并退出 1。恢复全矩阵前需协调 `packages/hecate-runner/src/hecate_runner/managed.py` 的最小查询编码变更，并以真实 PostgreSQL 重跑。夹具保留了当前生产编码路径。

### 本轮检查

| 命令组 | 退出码 | 结果 |
| --- | ---: | --- |
| 初始显式引用探针 | 1 | 6 个入口缺口复现 |
| 最终显式引用专项目标，SQLite | 0 | 2 通过，4 严格 XFAIL |
| 最终显式引用专项目标，隔离 PostgreSQL | 0 | 2 通过，4 严格 XFAIL |
| 入口服务、终态契约、跨入口、授权和分层 | 0 | 108 通过 |
| Managed Runner 参数收集 | 0 | 19 个参数 |
| Managed Runner 独立 PostgreSQL | 1 | 1 通过，1 失败，17 尚未运行 |
| Ruff、格式、mypy、hooks 和差异 | 0 | 通过 |

显式引用专项执行 `scripts/dev.py test tests/test_execution/test_m2_t5_r1_artifact_transport.py -q -rxX --tb=short`，PostgreSQL 执行额外设置 `HECATE_STEP6_POSTGRES_URL`。Managed Runner 另设置 `HECATE_TEST_MANAGED_SKILL_LEDGER_DATABASE` 和已构建隔离镜像的 ID。受影响回归执行 `test_entry_service.py`、`test_entry_contract_closure.py`、`test_unified_entry_cross_surface.py`、`test_task_authorization_enforcement.py` 和 `tests/test_layering_domain.py`，共用 `scripts/dev.py test ... -q -rs --tb=short`。


## 复核后二次实现与验证

Chat 同步及 SSE、Agent Chat、REST Worker 和父子委派复用三个字段的 Artifact 引用。宿主以平台成功 Run 和同工作区有效 Evidence 为依据，冻结引用及生产 Run、来源集合、允许字段的绑定摘要。持久任务按原输入重放。父子回流的补件只持久化现有回调标识和交付标记，模型重入时重新读取父子双方的冻结上限及实时授权。

主动写段使用同一合成 Evidence 的字段投影、独立任务上下文和实际注册表工具。来源权限和字段权限分别解析。quantity 的授权依据由测试宿主在可信 Evidence 元数据登记，业务版本独立约束 HTTP 操作、对象与请求字段。证据正文、客户端声明及连接器响应释放字段均不能扩大写段权限。未配置字段授权的业务证据保持扣留。用于生产业务的字段配置仍需与具名数据所有者联验。

账户绑定的本地 HTTP 接收端记录合法写入和丢回执场景各一条 POST。请求正文只包含获准字段的投影。成功动作再次派发尝试保持零新增 HTTP 请求。接收端已写入但丢弃回执时，原动作保留 pending_reconciliation，零新增 HTTP 请求。两段之间撤权时模型、动作账本和 HTTP 接收端均观察到零新增派发。

Runner 拉取查询的编码修复为独立提交 095f77a84e30c222d62e15ee3e9ebe66f4460669。原样失败和早期 PostgreSQL 阶段结果保留在上节。修复后调用真实 ManagedChannel.pull_once()，捕获空游标和带 UTC 偏移的后续拉取参数，逐字核对指纹及游标。使用修复后的 Runner 镜像和独立 PostgreSQL 平台及 Runner 账本，执行 scripts/dev.py test tests/scenarios/test_m2_t5_r1_managed_recovery.py -q -rs --tb=short。退出 0，19 通过，零失败或跳过。测试使用真实 Docker Sandbox、参考 HTTP 服务和合成 Sponsor，保留矩阵各参数原有的业务调用、审批和账本断言。

跨入口专项使用确定性模型替身。scripts/dev.py test tests/test_execution/test_m2_t5_r1_artifact_transport.py -q -rs --tb=short 在默认 SQLite 和设置 HECATE_STEP6_POSTGRES_URL 的隔离 PostgreSQL 各退出 0，各 18 通过，零失败、跳过或 XFAIL。终态投影测试覆盖 Worker 先到、outbox 先到和重复投递。受影响的入口、委派、授权和分层回归一次执行 195 项通过。HECA-46 的 [PR #477](https://github.com/xueyufish/hecate/pull/477) 待合入 main。J01–J16 待在合入后的同一代码树通过公开备份恢复接口执行，随后由独立评审复验。


补跑 test_explicit_reference_counts_towards_rule_of_two 单节点。SQLite 和隔离 PostgreSQL 各退出 0，各通过 1 项。模型调用与已有生产调用数均无新增。最终代码再执行统一入口跨面、Agent Child Run、事件中继投影、Harness M2-T3 及 Gateway Connector 五个测试文件，共 120 通过，退出 0。该组与早前 195 项回归部分重叠。共享 Ruff、格式、mypy、Git hooks、doctor 和 Git 差异检查全部退出 0。


## 合入后的联合验收

HECA-46 通过 [PR #477](https://github.com/xueyufish/hecate/pull/477) 合入。原工作区从历史基线变基至 `2c04b2a53b290d5ada50b70678fac4ac68aa5b05`，集成基线树为 `80e59c3d21a55dafd98ba75a321377def1e8f56c`。本轮增补真实恢复、真实 checkpoint 和账户重判的回归及报告。生产代码与其余复验使用同一份合入后源码。

参考演练使用 Docker Engine 29.10.1、Compose 5.8.1、Python 3.12.16、独立 PostgreSQL 16 与 MinIO。参考镜像以仓库的 `deploy/reference/Dockerfile` 从集成树构建，摘要为 `sha256:52de4dc9b519d5c0aea946a90471f47dac8855bca91d9223c5c155705fd10de5`。业务探针镜像从该镜像用相同锁文件新增 `dev` 测试依赖，摘要为 `sha256:2bc0db5a93337ad3e1509ba8ed8fa962fd28bc6844a41a9c9fb3001cc8d82624`。探针使用确定性模型替身，HTTP 入口、Worker、账本、对象存储和外部接收端行为均实测。

- 设置 `HECATE_M3_T5A_TEST_IMAGE` 为参考镜像，运行 `scripts/dev.py test tests/scenarios/test_m3_t5a_recovery.py -q -rs --tb=short`。退出 0，12 项通过。
- 设置 `HECATE_M2_T5_R1_JOINT_IMAGE` 为带锁定测试依赖的参考镜像，运行 `scripts/dev.py test tests/scenarios/test_m2_t5_r1_recovery_integration.py -q -rs --tb=short`。退出 0，1 个端到端节点通过。节点创建备份前的业务 Evidence，再经 `scripts/m3_t5a_recovery.py` 从既有源项目恢复到新目标。恢复验证 2 个 Artifact 对象、1 对 Offload 内容与元数据及 1 个完整 Skill ZIP。备份前后账本分类计数一致。恢复后的合法业务投影产生 1 条 HTTP 请求，撤权、跨租户与重复派发均无新增请求。持久台账拒绝其他工作区的查询。独立补查私有清单只核对脱敏情况，不交付实际备份文件。
- 设 `HECATE_STEP6_POSTGRES_URL` 为一次性 PostgreSQL，执行同一 Artifact 专项。退出 0，22 项通过。SQLite 上 Artifact 专项、M2-T3 策略链、M2-T4 冻结入口和跨入口以及 M3-T2 wake 授权合计 133 项通过，退出 0。正例经审批 checkpoint 恢复后仍读取原引用，撤权反例零新增模型调用或下游请求，原动作审批未消费。
- 存储、Skill 资产、Deep Agents 恢复、Harness 策略与 Gateway 回归组 217 通过，Windows 唯一跳过的 symlink 用例在同一参考 Linux 镜像单独补跑通过。原入口跨面回归 9 项通过。以上各组退出 0，覆盖部分重叠。
- 一次性 PostgreSQL 上合跑 Artifact 原专项与 `tests/scenarios/test_m2_t5_r1_managed_recovery.py`，退出 0，共 38 通过，其中 Managed Runner 19 项。Runner 沿用本任务已核验的隔离镜像 `sha256:3f1295dff9ab197fa847153d4afc6055e799fda5ce3f98b0de078a915fc75c11`，变基前后 Runner 和 Sandbox 源码无差异。平台宿主使用合入后树。
- Ruff、格式、mypy、Git hooks、doctor 和 Git 差异检查均退出 0。

A10 已在恢复前后用同一 Evidence ID 通过 Chat、REST，Child Run 的来源交集和回流则由 SQLite 与 PostgreSQL 专项验证。A11 已确认恢复后写段真实 HTTP 只含获准字段。A13 已在合入后的账户重判节点观察超出获准账户时的零外发。A14 的权限链、发布治理、冻结和恢复回归均跑过。A16 结合真实 MinIO 备份、冻结 Skill 和真实 Docker Runner 场景验证。企业模型、生产数据所有者授权、企业 IdP 和 OBO 保留为生产联验项。独立评审及发布 CI 仍由后续步骤完成。

验收只清理本次独占的 Compose 项目。纳入 dispatch 和 maintenance profile 后，清理覆盖已停止的启动容器和临时卷。早期验收遗留的停止态容器已按项目标签和本轮私有工作目录核对归属并清理。归档和凭据文件留在测试临时目录，验收报告不附带这些文件。
