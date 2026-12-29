# M3-T5a 参考部署与恢复演练

参考部署以两个 Compose 项目分别承载源环境和隔离恢复环境。每个项目使用自己的 PostgreSQL、MinIO、网络和卷。PostgreSQL 和 MinIO 在项目网络内提供服务。Hecate 的 HTTP 端口只发布到回环地址。

## 组件与启动顺序

| 组件 | 启用条件 | 入口 |
| --- | --- | --- |
| PostgreSQL 和 MinIO | 核心启动 | Compose 健康检查先通过 |
| 迁移 | 源部署启动前 | `alembic upgrade head`。恢复部署验证原有版本后沿用已恢复的迁移状态 |
| 预检 | 迁移完成后 | `python -m hecate.ops.preflight --reference` |
| 控制面和执行 | 预检通过且恢复保护已解除时 | `uvicorn hecate.main:app`，使用 PostgreSQL Durable Worker、Outbox 和平台派发门禁 |
| 审计归档 | `REFERENCE_AUDIT_ARCHIVE=true` | MinIO 独立逻辑桶，随备份和恢复执行 |
| Qdrant、Temporal、浏览器 Sandbox | 按既有部署能力单独启用 | 开发、蓝绿及离线 Compose 保留原配置。参考环境独立运行。 |

参考形态使用单进程内置 Worker。独立软件包 Worker 需要部署者提供 dispatcher 和 DSN，参考形态使用已有平台组合根提供的 claim gate、Run 生命周期处理和调度。真实生产还需部署者配置外部凭据、TLS、最小权限角色、独立故障域、密钥托管和保留策略。参考部署的 MinIO 备份桶与业务桶逻辑分离，并与 MinIO 服务共享故障域。应将已验证备份集复制到部署者独立管理的受控存储。

## 部署、升级与回滚

从仓库根目录运行以下命令。先将 `deploy/reference/reference.env.example` 复制为私有环境文件，填入独立随机凭据和可用的私有 IPv4 子网。数据库密码采用 URL 安全字符。以 `HECATE_REFERENCE_IMAGE` 设置要部署的镜像标识。

```powershell
docker compose --project-name hecate-reference --env-file source.env -f deploy/reference/compose.yml config --quiet
docker compose --project-name hecate-reference --env-file source.env -f deploy/reference/compose.yml build maintenance
docker compose --project-name hecate-reference --env-file source.env -f deploy/reference/compose.yml up -d --wait hecate
docker compose --project-name hecate-reference --env-file source.env -f deploy/reference/compose.yml run --rm -T maintenance
```

候选镜像升级前运行当前镜像的预检，使用下节入口创建和验证独立备份，保存当前镜像摘要。停止本项目的 Hecate，变更 `HECATE_REFERENCE_IMAGE`，重新执行 `up -d --wait --no-build hecate`。确认迁移、预检和 `/health/ready` 成功。升级失败时停止候选应用。若上一镜像能验证数据库迁移版本，则切回原镜像并重做预检与健康检查。对于不兼容的迁移，在新的恢复项目使用升级前的镜像和备份集恢复。数据库向下迁移由操作者按实际迁移及兼容性审查决定。

避免输出完整内插后的 Compose 文件。预检以固定错误类别和逻辑存储名报告故障。数据库连接、权限、迁移、工具版本、存储探针和备份目的地重叠会阻断参考部署。LLM 凭据缺失为提示项。可选 Redis 仅在实际后端依赖时探测。

## 备份一致性

操作入口持有与应用生命周期互斥的卷锁。应用、迁移和预检均经过该锁，然后执行业务启动。备份要求源应用从 Compose 停止，停止结果由编排入口验证。源服务的 PostgreSQL 和 MinIO 只能由本项目受控进程使用。若独立写入者绕过 Compose 或被接入项目网络，部署者需要先从源环境移除它们。

备份事务取得 public 表的共享锁并导出可重复读快照。 `pg_dump`、迁移状态、SkillVersion 引用、Artifact 证据和动作账本共用该快照。缺失的 Skill 包、Artifact 对象指针、Offload 对象或可信元数据会阻断完整备份。对象逐个复制回读，同一物理桶只复制一次，记录全部逻辑别名。发布清单前复查源清单及逐对象内容。独立目的桶永远不进入源清单。再次尝试时分配新备份集 ID。

对象存储中的路径前缀为 `reference/v1/<set-id>/`。便携副本保存在私有 `bundles/<set-id>/` 目录。两个副本均包含：

| 条目 | 用途 |
| --- | --- |
| `manifest.json` | 集 ID、版本、快照范围、摘要、逻辑别名、计数、大小和验证状态 |
| `database.dump` | PostgreSQL 自定义格式备份 |
| `catalog.json` | 恢复所需的私有对象键、映射、类型、大小及摘要 |
| `objects/<sha256>` | 按内容寻址的对象正文 |

便携副本、清单对象键和数据库归档均需按业务数据保管。演练输出的报告仅含集 ID、项目名、验证状态和聚合计数。引用校验使用现有 SkillVersion 摘要和原始 Offload 元数据。Artifact 的 EvidenceModel 归属和 provenance 保存在数据库中。已有证据包含 `provenance.artifact_object` 指针时，备份还会核对其对象键和摘要。整个主桶镜像纳入其它外部对象。

完整清单最后发布。命令失败带回 `failed`、`partial` 或 `unverified` 状态。只有完整清单和逐个校验通过的包才能进入恢复。旧备份 API 和 CLI 仍读取旧格式。新的恢复入口能识别旧的 scopes 清单并报告缺少一致性证据。

## 演练及联合回归

在此命令之前创建过的目录须换新名字。默认创建带合成数据的源项目，使用独立凭据、随机项目名和未占用的私有 Docker 子网。成功或故障后，`--cleanup` 只清理本次创建的 Compose 项目和卷。便携文件归操作者保管。

```powershell
python scripts/m3_t5a_recovery.py --work-dir ./rehearsal-private --build --audit --cleanup
```

HECA-47 可用同一入口传入已经造数的源项目。源环境需由参考 Compose 启动并采用相同镜像、逻辑桶拓扑和审计配置。命令检测运行中的源应用，验证互斥，然后暂时停止它。备份结束后按原运行状态恢复源应用。命令只使用新建目标项目。

```powershell
python scripts/m3_t5a_recovery.py --work-dir ./joint-private --source-project hecate-joint --source-env source.env --image hecate-reference:local
```

返回 JSON 中 `backup`、`verification` 和 `restore` 记录各阶段状态。 `restore.reference_counts` 给出 Skill 包、Artifact 对象、Offload 对的核验计数。 `restore.database_counts` 给出审批、动作、冻结及任务分类计数。 `restore.operator_review_records` 提供按类别排列的待处理记录，标识以 SHA-256 表示，最多展示百条。完整记录通过本项目数据库或后续受控治理入口核对。 `target_project` 与工作目录下私有 `target.env` 可用于连接隔离目标。目标默认保持暂停。凭据、归档和对象正文均由该目录独立保管。

## 恢复及派发保护

恢复在新建空库和新桶上执行。脚本核对 Compose 项目、数据库实例、未使用的保护卷和存储拓扑。先持久化尝试标记，再执行 `pg_restore --single-transaction --exit-on-error` 和对象恢复。随后的验证比较迁移版本、账本和证据指纹、引用闭包及对象内容。失败或中断时查报告并使用新目标重试。

恢复应用检查保护卷中的显式放行记录，并核对数据库和 MinIO 的目标标识。恢复期间，即使重启应用服务，ASGI、Worker、Outbox 和调度器仍被启动入口拦截。保护卷与业务数据库分离。恢复工具只读核对原动作、审批、冻结、运行中及等待任务，未决事项留给有权限的操作者。

仅在确认演练环境和核验结果后执行恢复授权。运行独立演练时可显式加 `--release`。发现未决任务或待对账动作时，操作者确认后额外传 `--accept-unresolved`。已保留的冻结和撤权继续由现有平台授权路径执行。该步骤面向合成数据演练。真实生产重新开放派发由后续 M3-T5 正式恢复验收负责。

已有目标可用以下方式执行同样的显式放行。替换目标项目、备份集 ID 和绝对工作目录。该命令会重新验证目标证据。

```powershell
docker compose --project-name <target_project> --env-file <work-dir>/target.env -f deploy/reference/compose.yml run --rm --no-deps -T --volume "<absolute-work-dir>/bundles:/exchange:ro" maintenance python -m hecate.ops.backup.reference release <set-id>
docker compose --project-name <target_project> --env-file <work-dir>/target.env -f deploy/reference/compose.yml up -d --wait hecate
```

## 验收记录

本轮在 Windows 工作区和 Docker Desktop Linux 容器运行。实际版本为 Docker Engine 29.10.1、Compose v5.8.1、Python 3.12.16、PostgreSQL 16.16、MinIO `RELEASE.2026-12-14T00-10-59Z`。本机镜像注册的 MinIO 标签与运行时报告的构建版本不同，记录以上运行时结果。

`tests/scenarios/test_m3_t5a_recovery.py` 包含备份故障用例和真实容器联合节点 `test_reference_rehearsal_in_docker`。真实节点使用私有卷、私有网络及合成数据。预检、备份、恢复和放行的机器可读证据来自 `scripts/m3_t5a_recovery.py` 的标准输出。实际测试命令和退出码在下表之后。

| 验收 | 状态 | 证据 |
| --- | --- | --- |
| A01 | 通过 | 源和目标的 `docker compose config --quiet` 成功。 |
| A02 | 通过 | Docker 演练启动 PostgreSQL、MinIO、迁移、预检和 Hecate。来源及授权后目标均健康。 |
| A03 | 通过 | 同一次演练的核心服务健康，应用在独立项目运行。 |
| A04 | 通过 | 原有 Compose 的 PostgreSQL、Qdrant、Temporal 和 Temporal UI 在独立项目内按依赖启动。浏览器 profile 解析通过。 |
| A05 | 通过 | 实测 PostgreSQL、MinIO 健康检查先于迁移。预检退出 1 时 Compose 阻止应用启动。 |
| A06 | 通过 | 实测新库迁移、预迁移拒绝和相同数据库卷上的重复启动。 |
| A07 | 通过 | 真实启动 `hecate.main:app` 和内置 PostgreSQL Worker。恢复后运行独立合成下游探针。 |
| A08 | 通过 | 实测两版镜像的同版本迁移升级及回切，三个阶段均通过健康检查。 |
| A09 | 通过 | 参考预检实际连接 PostgreSQL 并检查库、表和序列权限。 |
| A10 | 通过 | 新库未迁移时 `alembic_head` 失败，预检退出 1。 |
| A11 | 通过 | 主桶探针实际写入、列表、回读和删除。 |
| A12 | 通过 | Skill 使用单独的逻辑桶和探针。 |
| A13 | 通过 | 目的桶独立验证，且对备份集写入执行实际回读。 |
| A14 | 通过 | 缺少 JWT 配置时 Compose 退出 1。预检验证 PostgreSQL 工具与服务端主版本匹配。 |
| A15 | 通过 | 核心 Docker 启动及预检在 Redis、Qdrant、Temporal 和浏览器 Sandbox 关闭时通过。 |
| A16 | 通过 | 实际报告仅含逻辑名称、状态、固定错误类别和聚合计数。 |
| A17 | 通过 | 真实 `pg_dump` 备份后以 `pg_restore` 恢复新库。 |
| A18 | 通过 | 真实 MinIO 归档和验证主数据对象。 |
| A19 | 通过 | 真实 Skill ZIP 独立桶归档并恢复。 |
| A20 | 通过 | Artifact 的归属、provenance 和合成外部对象指针共同校验。 |
| A21 | 通过 | Offload 内容与可信元数据成对归档和校验。 |
| A22 | 通过 | 核对原版本的 Skill 包 SHA-256。 |
| A23 | 通过 | 恢复入口独立解析且验证版本化清单和对象目录。 |
| A24 | 通过 | `test_backup_payload_integrity[missing]` 拒绝缺失对象。 |
| A25 | 通过 | `test_backup_payload_integrity[changed]` 拒绝同大小的摘要漂移。 |
| A26 | 通过 | `test_copy_failure_does_not_publish_a_complete_set[destination_failure]` 验证故障时无完整清单。 |
| A27 | 通过 | 真实应用运行时互斥拒绝备份。变更对象清单故障用例覆盖绕过窗口后的防御性核验。 |
| A28 | 通过 | 重复恢复目标被拒绝。备份分配新集 ID，保留已发布归档。 |
| A29 | 通过 | `test_aliases_preserve_shared_bucket_and_refuse_recursion` 验证别名归并和递归拒绝。 |
| A30 | 通过 | `test_legacy_manifest_reports_unverifiable` 确认旧格式无跨存储一致性证据。 |
| A31 | 通过 | 实际恢复到另一 Compose 项目的全新 PostgreSQL。 |
| A32 | 通过 | 实际恢复到另一 Compose 项目的全新 MinIO。 |
| A33 | 通过 | 恢复后再次验证 SkillVersion 及对应包摘要。 |
| A34 | 通过 | Evidence 归属、provenance 和 Artifact 对象验证通过。业务读取联验由 HECA-47 完成。 |
| A35 | 通过 | 恢复后 Offload 对象、可信元数据和内容摘要完整。 |
| A36 | 通过 | 恢复要求匹配数据库指纹、对象清单和引用。缺失及损坏包场景被拒绝。 |
| A37 | 通过 | 实际恢复进程在写入尝试标记后中断。同一目标重试失败，应用保持暂停。 |
| A38 | 通过 | 没有放行记录时，无论完整性检查是否完成，启动门禁都拒绝 ASGI。 |
| A39 | 通过 | 使用不同项目、卷和子网，代码同时检查源和目标 PostgreSQL 实例身份。 |
| A40 | 通过 | 源对象只读打开和核验。真实恢复写入单独项目。 |
| A41 | 通过 | 真实恢复项目前后应用均退出于 ASGI 启动之前。合成派发探针在显式放行之后才进入账本。 |
| A42 | 通过 | Compose 重启后的应用仍以 `recovery_dispatch_paused` 退出。 |
| A43 | 通过 | 恢复源和目标活动冻结均为 1。放行后真实冻结读取仍拒绝该作用域。 |
| A44 | 通过 | 真实 PostgreSQL 已成功动作拒绝重新 claim，合成下游重复写入 0 次。 |
| A45 | 通过 | 恢复前后未知写入各 1 条，真实 ledger 仍报告 `pending_reconciliation`，合成下游重复写入 0 次。 |
| A46 | 通过 | 已消费且已撤权审批的原 invocation 绑定保留，新的消费请求被拒绝。 |
| A47 | 通过 | 真实场景的四类 Run 各一条。报告分别核对 Run 投影、持久任务和脱敏待处理记录。 |
| A48 | 通过 | 完整性检查失败和缺证时均无可放行标记。 |
| A49 | 通过 | 显式放行后应用健康，合成下游记录合法新动作 1 次。 |
| A50 | 通过 | 放行后原冻结、已撤权审批继续生效。未冻结控制 workspace 的合成动作成功。 |
| A51 | 通过 | 多次从新 Docker 环境执行真实备份、恢复和清理。 |
| A52 | 实现并验入口 | 公开入口支持指定既有源项目和新目标。HECA-47 的业务造数联验在合入后执行。 |
| A53 | 通过 | 备份、预检、API、CLI、对象适配和分层回归，另有真实 MinIO 用例。 |
| A54 | 通过 | 真实演练记录 PostgreSQL、MinIO、Docker 及 Compose 版本和返回状态。 |
| A55 | 通过 | 失败报告使用固定错误类别。演练清理依据唯一项目名和 Compose 标签。 |
| A56 | 通过 | Ruff、格式、mypy、Git hooks 和差异检查退出 0。 |
| A57 | 通过 | 治理、唤醒及真实 PostgreSQL Kill Switch 和对账回归通过。 |
| A58 | 待评审和发布 | Gemini-Neon 审查最终提交树。发布后在 GitHub PR 验证 CI。 |

### 联合验收

本轮使用独立合成数据。HECA-47 在本任务 PR 合入后负责跨业务入口和双 PR 的最终联合回归。

| 验收 | 当前证据 |
| --- | --- |
| J01 | 已验真实 MinIO Skill ZIP 备份和恢复 |
| J02 | 已验恢复前后包引用、摘要和版本 |
| J03 | 已验证据归属、来源范围及合成 Artifact 外部对象 |
| J04 | 待 HECA-47 验证跨入口授权产物流转 |
| J05 | 待 HECA-47 验证跨租户和来源范围拒绝 |
| J06 | 已验 Offload 数据与元数据。跨 Run 读取授权待 HECA-47 |
| J07 | 待 HECA-47 验证分段字段限制 |
| J08 | 待 HECA-47 验证恢复后的读取和外发撤权 |
| J09 | 已验合成动作无重复，已消费审批拒绝重新消费 |
| J10 | 已验合成未知副作用保留对账状态，重复写入零次 |
| J11 | 已验启动和重启期间 ASGI、Worker 和调度未启动。业务入口正反联验待 HECA-47 |
| J12 | 已验显式放行后合成下游写入一次，冻结和撤权仍生效 |
| J13 | 已验缺失、损坏和异常元数据被拒绝。跨入口拒绝待 HECA-47 |
| J14 | 待 HECA-47 验证多租户对象和账本隔离 |
| J15 | 已验演练报告脱敏。业务链路联合日志待 HECA-47 |
| J16 | 待 HECA-47 在两个 PR 集成后复跑联合回归 |

### 命令与观察结果

以下命令从指定 checkout 运行，Python 取该 checkout 的虚拟环境。真实回归的 PostgreSQL URL 和 MinIO 环境变量均指向本轮独立测试容器。

| 检查 | 通过 | 失败 | 跳过 | 退出码 |
| --- | ---: | ---: | ---: | ---: |
| 备份、预检、API、CLI、存储和分层 | 129 | 0 | 3 | 0 |
| Kill Switch、唤醒和任务授权 | 89 | 0 | 0 | 0 |
| 真实 PostgreSQL 和 MinIO 专项 | 15 | 0 | 0 | 0 |
| M3-T5a 场景（含真实 Docker） | 12 | 0 | 0 | 0 |
| 兼容镜像升级和回滚 | 各阶段健康 | 0 | 0 | 0 |
| 原有可选 Compose | PostgreSQL、Qdrant、Temporal、UI 就绪 | 0 | 0 | 0 |
| 中断隔离恢复再试 | 同目标拒绝，应用保持暂停 | 0 | 0 | 0 |

```powershell
python scripts/dev.py test tests/test_services/test_backup/ tests/test_services/test_preflight.py tests/test_api/test_backup_api.py tests/test_cli/test_backup_cli.py tests/test_core/test_object_storage.py tests/test_layering_domain.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_kill_switch_admission.py tests/test_execution/test_kill_switch_cross_surface.py tests/test_execution/test_kill_switch_state.py tests/test_execution/test_m3_t2_wake_authorization.py tests/test_execution/test_task_authorization_enforcement.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_kill_switch_postgres.py tests/test_execution/test_m3_t2_postgres.py tests/test_services/test_backup/test_minio_integration.py -q -rs --tb=short
$env:HECATE_M3_T5A_TEST_IMAGE = 'hecate-reference:heca46-final'
python scripts/dev.py test tests/scenarios/test_m3_t5a_recovery.py -q -rs --tb=short
python scripts/dev.py check all
python scripts/dev.py hooks check
git diff --check origin/main...HEAD
```

首组回归中的两个 MinIO 用例随后在真实容器组执行通过。Windows 主机禁止创建符号链接，对应既有文件存储用例跳过。兼容回滚测试依次在同一持久库上运行 `hecate-reference:heca46`、`hecate-reference:heca46-verified` 和前一版本，三次迁移及健康检查通过。启动前对空库运行 `docker compose run --rm --no-deps -T maintenance` 返回 1，原因包含 `alembic_head`。省略 `REFERENCE_JWT_SECRET` 的 Compose 解析同样返回 1。原有可选部署使用 `docker compose -f docker/docker-compose.yml -f <isolated-override> up -d --wait --no-build postgres qdrant temporal temporal-ui`，覆盖文件指定私有子网并清空宿主机端口映射。启动和清理返回 0。

中断演练使用验证后的备份集和独立新目标。暂停新目标的 MinIO，启动恢复容器，确认保护卷出现 `attempt.json` 后停止该恢复进程，再恢复 MinIO。用相同集 ID 对原目标重试返回 `fresh_target_required`，目标应用启动返回 `recovery_dispatch_paused`。测试完成后删除本轮隔离项目和卷。

真实场景核对源与目标均为五个对象（一份 Artifact、一份 Skill ZIP、Offload 数据与元数据各一份、一份审计归档）。已消费审批、已成功动作、未知写入及活动冻结均各一条。合成 Run 涵盖在途、等待、终态、对账各一条。记录明细使用 SHA-256 标识。显式放行后，真实账本和合成 MinIO 下游记录新派发一次，已完成动作与未知写入重复派发零次，已消费审批重新消费零次。

参考演练覆盖可用性和恢复保护。真实多租户业务入口联验、具名下游对账和生产重新开放派发各有独立的验证条件。

M3-T5 后续阶段保留具名租户和下游对账、生产级重新开放派发、连接池和多租户配额、Worker drain 压测以及评测发布共享锁的跨租户性能实测。
