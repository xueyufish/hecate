# M3-T5b-2 撤权传播与业务对账演练

本演练沿用 M2-T3/M2-T4 的动作权限与冻结、M3-T1 的受控工具边界、M3-T2 的持久化执行与对账、M3-T3 的企业身份事实。独立开发基线为 `1e8a2e7395910d4231a9dc7185746c2eed2a7a8b`，目标分支为 `main`。第一轮修复（M3-T5b-2-R1）的开发基线为 `c0e2955ca72d2b0e0d9dadd287b816f4980f2010`，已包含 #477、#478、#479、#480；Agent C 修复合入后的最终基线为 `1fed1f8dab9ca42009c3b1da5ffeac53d4e44085`（#481，迁移至 `011_quota_reservation_open_scope`），本分支在其之上 rebase 后重建镜像并复跑。第二轮修复（M3-T5b-2-R2，P1-05、P1-06）的开发基线为 `c773d316c518bec648d2bb1b4a34180520464d60`（#482）；Agent C 第二轮修复（P1-04）以 #483 合入后的最终基线为 `2ef3fc4960b6db85ea07a84f971cfaeb46b73a3e`，本分支已在其上 rebase 并在最终集成树重跑（见「最终集成树运行记录」）。本节之前的第一轮记录保留为历史，其已知局限见「缺陷修复记录」。

## 运行

在 Hecate 任务专属 checkout 中用仓库的 PostgreSQL profile 初始化 Python 3.12 环境。为本轮准备一个回环可达、仅用于测试的 PostgreSQL 实例，库名以 `hecate_m3_t5b2_`、`hecate_m3_t3_` 或 `hecate_test` 开头，并通过环境配置 DSN。多进程测试复用执行夹具按样本创建 schema。企业身份 PostgreSQL 回归另需 `HECATE_M3_T3_POSTGRES_URL` 指向已迁移的 `hecate_m3_t3_` 测试库，使用 `postgresql+asyncpg`。其他回归变量按相应夹具配置。

```powershell
uv run --no-project --python 3.12 scripts/dev.py sync --profile postgres
. .venv/Scripts/Activate.ps1
python scripts/dev.py doctor
python -m scripts.m3_t5b2.run --help
python -m scripts.m3_t5b2.run smoke
# Set HECATE_STEP6_POSTGRES_URL with a postgresql+psycopg DSN for the isolated database.
python -m scripts.m3_t5b2.run latency --rounds 3 --concurrency 4 --probe-interval 0.025
python -m scripts.m3_t5b2.run latency --load L4 --subject sponsor
python -m scripts.m3_t5b2.run crash-recovery
python -m scripts.m3_t5b2.run approval-race --rounds 10
python -m scripts.m3_t5b2.run all --scenario reconciliation
# Full four-way acceptance: every environment group below must be configured.
python -m scripts.m3_t5b2.run integrated --rounds 1 --deadline 3600
```

`identity` 执行 Principal、SCIM 与目录版本回归。`wake` 执行专项和既有唤醒测试。`tenant-isolation` 执行双租户对照与关联隔离。`all` 汇总全部独立模式的测试目标，不要求 JD 矩阵。`integrated` 实际执行四方联合验收：按下表逐组启动独立 pytest 进程，逐轮按 JD 编号核对必跑用例、通过结果和用例自身记录的断言证据。`--deadline` 限制每轮总等待，`--output-dir` 可覆盖系统临时目录中的默认报告位置。生成的标识仅用来隔离轮次、测试租户与业务动作，各轮重新创建并发屏障。

| 环境组 | 必需变量 | 执行目标 |
| --- | --- | --- |
| `tooling` | 无 | 时间线、证据、对账与验收组件测试，证据完整性测试（RD2-01–RD2-24），S02 Artifact 回归，预算账本单元回归（含 Agent C 迟到结算），`test_m3_t5b2_joint_artifact.py` |
| `runner` | `HECATE_TEST_ISOLATED_RUNNER_IMAGE` | 受管 Runner 签名 Skill 回归（D98） |
| `identity` | `HECATE_M3_T3_POSTGRES_URL` | Principal 状态、SCIM、企业身份 PostgreSQL |
| `quota` | `HECATE_M3_T5B1_POSTGRES_URL` | 预算并发、迟到结算、噪声邻居、连接池恢复、发布竞争 |
| `step6` | `HECATE_STEP6_POSTGRES_URL` | 撤权时延、S05、S06、JD21–JD24 参考组件回归与预算尝试联合验证、JD25–JD28 真实冻结 Skill 链、JD29 联合场景、M3-T2 基线、唤醒授权 |
| `reference-a` | `HECATE_M3_T5A_TEST_IMAGE` | Agent A 参考部署备份恢复 |
| `reference-b` | `HECATE_M2_T5_R1_JOINT_IMAGE` | Agent B 跨入口 Artifact 恢复 |
| `reference-c` | `HECATE_M3_T5B1_JOINT_IMAGE` | Agent C 恢复后双租户预算隔离 |
| `reference-d` | `HECATE_M3_T5B2_JOINT_IMAGE` | 本轮 JD01–JD08、JD30 参考部署恢复 |

组按表序执行，组间暂停 20 秒让前一组的容器与卷回收完毕。`tooling` 不需要外部环境，总是执行；没有任何外部集成组可用时联合验收无法开始：`verification_status` 为 `unverified`，`reason` 为 `environment_missing`，退出码 2，组件组结果仍保留在 `round-1/tooling`。对容器启动时序敏感的 `runner` 组排在外部组最前、宿主安静时执行，时延敏感的 `step6` 其次，卷回收会让 Docker 守护进程持续繁忙的参考部署最后：首轮运行把 `runner` 放在四个 Compose 项目（`pg_dump`、恢复、MinIO）之后，32 项中 4 项失败并整体慢 3 倍，同一文件单独运行 32 项全部通过。

`reference-*` 镜像需要带开发依赖的参考镜像：在 `deploy/reference/Dockerfile` 之上执行 `uv sync --locked --extra dev --extra scheduling --extra observability`。容器内没有 Git 时，`run.py` 通过 `HECATE_M3_T5B2_GIT_COMMIT`、`HECATE_M3_T5B2_GIT_TREE`、`HECATE_M3_T5B2_GIT_DIRTY` 继承宿主身份，并在摘要中以 `git_identity: inherited_from_environment` 标明。

退出码：`0` 表示所选全部必需场景完成且无违规、无冲突、无缺项；`1` 表示实际执行失败、关键违规、证据冲突、超时、跳过或矩阵缺项；`2` 表示前置环境缺失或配置不完整。环境部分可用时，`integrated` 继续执行可运行的组，`verification_status` 为 `incomplete`，`reasons` 含 `environment_missing` 和逐项 `组名:变量名`；没有任何外部集成组可用时状态为 `unverified`，`reason` 为 `environment_missing`，`reasons` 同样逐项列出缺失变量，组件组照常执行。两种情况的退出码均为 2。

报告目录保留 `summary.json`、`latency-summary.json`、`reconciliation-summary.json`、`first-failure.json`、`round-N/`；`integrated` 另产出 `joint-acceptance.json` 与 `joint-acceptance.md`，每轮目录内含各组的 JSONL（`checks`、`reconciliation`、`timeline`、`approval-race`、`joint`、`skill`）与 `verdict.json`。首个失败只写一次，重跑分配新目录。报告仅包含固定字段、局部别名、UTC 时间、计数、结果类别及 Git 身份。租户别名按进程内真实租户顺序分配 `tenant-N`，未提供租户的记录标为 `tenant-unspecified`。pytest 的异常正文、连接材料、输入、回执、业务或身份原始标识仅能留在受限测试上下文。测试自身创建的 Compose 项目由其 `finally` 清理；运行结束仍残留的 `hecate-source-*`、`hecate-restore-*` 项目记录在 `resources_pending_cleanup`，运行器不删除非本轮创建的项目。

`summary.json` 的 `reasons` 是固定类别集合：`pytest_failed`、`process_crashed`、`round_timeout`、`checks_missing`、`no_passed_checks`、`failed_test`、`skipped_test`、`expected_failure_pending`、`duplicate_dispatch`、`duplicate_effect`、`duplicate_approval_consumption`、`unapproved_dispatch`、`unauthorized_dispatch`、`evidence_conflict`、`unverified_reconciliation`、`reconciliation_evidence_missing`、`takeover_unverified`、`approval_race_violation`、`report_inconsistent`、`jd_matrix_incomplete`、`git_tree_mixed`、`dirty_worktree`、`environment_missing`、`rounds_missing`，以及第二轮新增的 `evidence_missing`（必需证据缺失或仅有合成样本）、`evidence_contract_violation`（证据与契约矛盾）、`report_corrupted`（报告行截断、非对象或缺关键字段）、`rounds_mixed`（轮次编号重复或混杂）。以下任一情况不得产生 `passed`：已确认重复审批消费、重复派发、重复副作用、撤权后未授权派发、关键证据冲突、必需证据缺失、必需测试跳过或预期失败（严格 xfail）、必需场景未执行、JD 矩阵缺项、进程超时或异常退出、树混用、轮次混杂、工作区不洁（`integrated`）。合成负向样本以 `synthetic: true` 写入时被排除在真实统计和判定之外，也不能替代任何必需证据。

## 缺陷修复记录

### P1-02 对账组件错误匹配

原因：`reconcile()` 未校验审批契约，已执行分支只检查派发与请求计数是否已知。基线复现：成功账本与成功回执下检查 2、消费 2、启动 1、派发 1、请求 1、提交 1 判为 `matched`；账本与回执均为 `not_executed`、派发 0、请求 1、提交 0 判为 `matched`；消费 1、检查 0 判为 `matched`。

修复：

- 新增向后兼容的 `approval_contract`（`not_required`、`one_time`、`unknown`，默认 `unknown`）。一次性审批实际消费超过一次报告 `duplicate_approval_consumption`；已确认需要审批、消费为零且发生派发报告 `unapproved_dispatch`；消费超过可信检查次数、无需审批却发生消费、消费但未派发均为 `evidence_conflict`。契约未知且消费超过一次保持 `unverified`，因为多次使用的审批可能被同一动作重复校验。历史结构不声明契约时保持兼容。
- 审批证据缺失不再 `matched`：声明 `one_time` 的动作必须同时具备检查次数和恰好一次消费。
- 跨系统核对新增：确认零派发却存在请求或提交、确认零请求却存在提交、请求数超过派发数、派发数超过 Dispatcher 启动数、`pending_reconciliation` 与已结算回执并存、迟到回执被接受、负数计数，均报告 `evidence_conflict`，并以固定 `conflicts` 原因码说明。
- 新增 `successor_run` 与 `successor_dispatches`：原始动作在 successor Run 下再次派发计入重复派发；声明 successor 却缺证据时保持 `unverified`。
- 结果新增 `duplicate_approval_consumptions`、`unapproved_dispatch_count` 和 `conflicts`；既有字段保持不变。已观测的零违规按 0 输出（一次性契约下 `max(0, consumed - 1)`，已观测消费与派发时未授权派发为 0 或派发数），只有来源缺失才保持 `None`。

### P1-03 integrated 入口未执行联合验收

原因：`run.py` 对 `integrated` 固定写入 `joint_regression_pending` 并返回 2，汇总逻辑只看 pytest 退出码及通过、跳过数量。

修复：新增 `acceptance.py`（JD 矩阵、环境分组、逐轮与整轮判定）和 `integrated.py`（逐组进程、环境事实、残留项目记录、联合报告）。`integrated` 按组实际执行，缺环境的组记录原因并继续其余组；所有模式统一经 `evaluate_round` 判定，对账违规、证据缺失、计数与结论不一致均影响最终退出码。`report.py` 新增脱敏的用例键（参数值只保留可读的 pytest id，疑似标识符被丢弃）、`record_joint`（只接受数值、布尔和固定小写类别）和合成样本标记。

### P1-05 联合验收在真实证据缺失时错误通过

原因：`evaluate_round` 只在逐行层面识别异常，空集合直接跳过校验；`reconciliation_reasons` 用集合全等 `findings == {"unverified"}` 判断必要授权未知，`pending_reconciliation` 与 `unverified` 并存时没有任何门禁原因；JD 状态仅由用例通过和 `joint` 行的 `passed` 标记汇总，`joint` 行不校验所属用例和事实字段，`integrated.execute()` 收集的时间线也没有传入轮次判定。

基线复现（`c773d316`，内存构造与 `_all_checks()`、`_all_joint()` 等价的输入，退出码 0）：真实对账记录与审批竞争记录均为空、仅提供一条合成对账记录、计数齐全且含 `pending_reconciliation + unverified` 的行配合法竞争记录，三组均得到 57 个通过的检查、32 个 JD、`passed`、空原因。修复后同样三组输入均为 `incomplete`，原因含 `evidence_missing` 与 `jd_matrix_incomplete`，第三组另含 `unverified_reconciliation`，对应 JD 为 `no_evidence` 或 `failed`（`tests/test_execution/test_m3_t5b2_evidence_completeness.py` 的 RD2-01–RD2-03）。

修复：

- 新增 `evidence_contract.py`：每条证据规格声明来源、最少行数、必须出现的字段、固定值、下限、合法类别、按设计允许未知的字段以及允许的对账结论；判定以"至少 N 条绑定到该场景的真实行满足规格"为准，缺值是缺口（`no_evidence`），矛盾值是失败（`failed`）。
- 每个场景在 `CASE_EVIDENCE` 登记自己的必需证据，并由 `report.py` 把每条记录绑定到写入它的用例（`case`）。JD 状态 = 全部用例通过 ∧ 该 JD 用例的全部必需证据完整 ∧ 该编号的 `joint` 行携带其断言证明的事实（`JOINT_FACTS`）。固定报告字段（例如旧 JD25 行的 `skill` 标签）不再充当证据。
- `unverified` 与其他结论并存时报告 `unverified_reconciliation`；链式场景的对账行只允许 `pending_reconciliation` 结论。
- `integrated.execute()` 把逐轮收集的时间线、Skill 观测和报告损坏问题传入判定，逐轮重新读取 Git Tree 并与起始树比对，整轮判定接收请求轮数。
- 独立模式对实际选中并通过的用例执行同一份证据审计，并只判定用例被完整选中的 JD；部分选中的 JD 不判定。

### P1-06 冻结 Skill 完整执行证据缺失

原因：原 JD25–JD27 由 `test_m3_t5b2_joint_recovery.py` 的参考执行器证明。该执行器在正式派发前单独调用一次模型计量，再用测试自有的 `ReferenceRegistry` 直接发起治理写入，`joint` 行中的 `skill="frozen_tool_binding"` 只是固定标签。它证明了审批、派发、下游持久化、回执丢失、进程退出、撤权与 Worker 接管，但没有证明同一冻结 Skill 实际执行后触发了业务动作。

修复：新增 `tests/scenarios/_m3_t5b2_skill_chain.py` 与 `tests/scenarios/test_m3_t5b2_joint_skill_chain.py`，用生产 `PlatformTaskDispatcher` 跑通真实链（见「真实冻结 Skill 业务链」）。JD25–JD28 改为映射到 `test_jd26_frozen_skill_chain_takeover[principal|sponsor|initiator|directory]`（JD28 不含 Principal：Principal 撤销为终态，没有身份恢复）；原参考场景改名为 `test_reference_dispatcher_receipt_loss_takeover`，保留 JD21–JD24 的预算与对账组件价值，不再记录 JD25–JD27。

## 真实证据完整性契约

场景与证据的映射只在现有 `MATRIX`、`CASE_EVIDENCE` 与 `JOINT_FACTS` 中维护，没有独立的人工成功列表。每条规格声明：JD 编号、对应用例或参数化实例、所属来源文件、必需字段、固定值或下限、合法结论、按设计允许未知的字段以及失败类别。

| 来源 | 必须证明 | 典型必需字段 |
| --- | --- | --- |
| `checks.jsonl` | 必需测试实际执行并通过 | `case`、`result`；缺 `case` 或未知结果即 `report_corrupted` |
| `reconciliation.jsonl` | 真实动作、审批、派发、业务提交与账本结果 | `action_alias`、`takeover_verified`、`original_worker_exited`、`ledger`、`approval_contract`、审批检查与消费、Dispatcher 启动、派发、请求、提交、`late_receipt_rejected`、`projection_pending`、`budget` |
| `approval-race.jsonl` | 审批竞争者及已提交消费 | `contenders ≥ 2`、`approval_consumptions = 1`、`dispatch_attempts = 1` |
| `timeline.jsonl` | 身份撤权、观察、拒绝和时间质量 | 主体、负载、来源、时钟质量、`probe_failure`、按负载要求的 T1–T5、实测拒绝区间 |
| `joint.jsonl` | 对应 JD 的实际断言证据 | `code`、`passed` 与 `JOINT_FACTS` 列出的事实 |
| `skill.jsonl` | 冻结版本、实际执行与工具调用 | 版本 A 被固定并执行、版本 B 已发布但未使用、绑定核验、链内模型调用与预留、审批、派发、提交、退出、接管、迟到回执、恢复后重派为零 |
| Budget evidence | 实际模型调用、预留、结算及未知占用 | 对账行 `budget` 与 `skill.jsonl` 的 `chain_reservations`、`control_reservations` |
| Recovery evidence | 备份恢复、接管、fencing 与状态保留 | JD02–JD08、JD30 的 `joint` 事实与对账行的接管、围栏、迟到回执字段 |

判定规则：

- 行必须绑定到场景自己的用例；内容相同但绑定到其他用例的行不满足本场景（RD2-10），单条无关行不能满足任何 JD（RD2-08）。
- 合成行只计入 `synthetic_only` 状态并产生 `evidence_missing`，不能替代真实证据（RD2-07）。
- 每个参数化实例单独判定，缺少其中一例即对应 JD `no_evidence`（RD2-09）；时间线按负载声明：L5 保留 T3–T5 与拒绝区间未知并要求 `source_unavailable_held`，其余负载必须有实测的唤醒与派发拒绝区间（RD2-06）。
- 轮次只贡献自己的判定，整轮取各编号最差状态，后一轮不能补足前一轮的缺口（RD2-11）；轮次编号重复或混杂为 `rounds_mixed`。
- 缺值的行是缺口（`no_evidence`），与固定值矛盾或含不允许结论的行是失败（`failed`），两者都在 `details` 中以 `来源:标签:类别` 命名，并在 `evidence` 中给出逐场景状态。

跨进程、轮次与测试组的别名关联规则：

- `tenant-N`、`action-N`、`sample-N` 是进程内局部别名，每个 pytest 进程都从 1 开始编号。采集时由运行器为每一行盖上 `scope = {round, group}`（独立模式为 `{round, 模式}`），复合关联键为 `(round, group, 别名)`；扁平化文件保留该作用域，`reconciliation-summary.json` 的 `scopes` 列出各作用域的行数。
- 不同组或不同轮次的同名别名不会合并：同一作用域内 `sample_alias` 跨来源重复为 `report_inconsistent`；声明了 `action_alias` 的时间线必须引用同一作用域内的对账行，否则为 `timeline_action_unlinked`，对应 JD 按缺口处理（RD2-19–RD2-21）。
- 报告不使用真实主体、Task、Run 或动作标识解决关联问题。

最终报告与退出码：

| 退出码 | 含义 |
| --- | --- |
| 0 | 本次要求的完整验收真实完成并通过 |
| 1 | 测试失败、关键违规、必要证据缺失、证据矛盾或验收不完整 |
| 2 | 环境或前置配置不足，无法完成联合验证；可运行的测试组仍然执行 |

`summary.json`、`joint-acceptance.json`、`joint-acceptance.md`、`round-N/verdict.json`、`reconciliation-summary.json` 与进程退出码由同一个判定产生：环境原因并入整轮原因与状态（`unverified` / `incomplete` / `passed`），每个文件都写出同一状态；摘要文件写完后 `integrated.finalize()` 回读全部报告，核对作用域完整、扁平化行数等于逐组行数、对账与竞争摘要等于逐组文件重算值、各文件状态与矩阵一致、逐轮 `verdict.json` 与摘要一致。任一不一致即 `report_inconsistent`、JD31 失败、状态 `incomplete`、退出码 1。

## 时间线与探测

| 观察点 | 来源 |
| --- | --- |
| T0 | 模拟目录签发的撤权生效时间。平台本地操作缺少独立目录生效事实时记为未知 |
| T1 | 平台收到已验证的目录证据，或本地测试入口开始处理变更 |
| T2 | PostgreSQL 事务提交返回后由写方记录 |
| T3 | 新进程通过 `read_principal_authority` 用新会话读取更新事实 |
| T4 | `TaskControlService.issue_command` 完成拒绝，核对等待令牌仍可用 |
| T5 | 独立队列任务的 `PlatformTaskDispatcher` 实时授权判定拒绝，验证执行回调未进入 |
| T6 | 经过管理员授权的对账投影读取完成 |

Principal 是 Agent 的执行身份，Sponsor 是对该身份负责的具名成员，Initiator 是提交原任务的用户。Principal 生命周期经 `PrincipalRegistry.transition` 变更。Sponsor 和 Initiator 的独立成员关系删除由测试数据库注入。模拟目录分支经实际 SCIM authority-confirmation 接口施加 Sponsor 暂挂，断言旧版本不能释放限制，并以新版本验证新任务可以启动。目录响应使用模拟来源，SCIM 路由、应用会话和 PostgreSQL 持久化实际执行。

同一参考主机上的实际耗时用 Python `perf_counter_ns`。UTC 用于审计，跨主机适配时需要外部提供两侧可信时钟误差。出现负值、时间缺失或时钟误差覆盖区间时保留未知原因。T2 是提交返回的观察点，若读方更早看见已经提交的事实，保留顺序诊断。测试租约可以加速过期，所有统计均使用实际性能时钟。

目录投递为 T1−T0，平台处理为 T2−T1，持久化可见性为 T3−T2，目录生效至两处拒绝分别为 T4−T0 和 T5−T0，读取对账为 T6−T2。平台本地场景还计算 T4−T2、T5−T2。轮询间隔与实际允许至观察到拒绝的探测区间分别报告。允许样本取自同授权的相邻控制任务，首次拒绝时间给出观测上界。P50、P95、P99 使用最近秩方法，保留最大值和各自有效、超时及未知样本数。尾部分位仅描述受控演练样本。

L1 使用空闲基线。L2 对同租户成员表并发读，L3 使用另一个组织和工作区的并发读。L4 饱和探测进程自己的连接池，记录实际 checkout 等待。L5 在生产身份查询调用上注入 SQL 层失效，验证任务保守暂挂，拒绝传播时延记为未知。L6 在故障仍生效时提交撤权，移除故障后复查该提交，确认正常查询与拒绝恢复。L5/L6 的故障注入范围限于身份读取路径。

## 业务对账

S05 由 `TaskControlService.submit` 注册正式任务，`DurableWorker` 和 `PlatformTaskDispatcher` 驱动受控测试执行器。执行器复用 `PlatformGovernance`、生产 claim 和 fenced Durable Action Ledger。参考下游在 TCP loopback 上接收请求，分别持久化收到的请求及 SQLite 业务提交，再主动断开连接，原进程在没有可信回执时退出。通过已绑定的动作检查接管、新派发阻断、过期围栏、迟到回执和重复接管。早先发生的真实写入在任务失败后仍可查询到原始 Run 的未决投影。

关联键由租户、Task、Run、原始动作和业务相关键共同组成。服务以显式注册的相关键接收受控请求，租约和 claim 通过原动作的持久化绑定核对。授权管理员读取当前 `pending_reconciliation` 投影时保留原有查询审计及命令过期收敛行为。分类器在内存中读取输入并生成诊断。不同组件的标识不同：治理层把派发上下文规范化为 `tool:` 前缀的调用键，下游请求使用独立派发标识，二者由同一次崩溃执行的上报绑定，不得假设相同。

| 分类 | 判定依据 |
| --- | --- |
| `matched` | 动作结算、可信回执、派发及业务流水一致，且审批契约的证据完整 |
| `no_dispatch_confirmed` | 权威记录确认未派发且完整派发及下游证据为空 |
| `pending_reconciliation` | Durable 动作或有权限读取的投影保留未知副作用 |
| `duplicate_dispatch` | 同一绑定下存在多个独立实际派发事件，或原始动作在 successor Run 下再次派发 |
| `duplicate_effect` | 同一绑定下存在多个独立已提交业务效果 |
| `duplicate_approval_consumption` | 一次性审批的实际已提交消费超过一次 |
| `unapproved_dispatch` | 已确认需要审批、实际消费为零却发生受控派发 |
| `unauthorized_dispatch` | 已确认授权失效后的新派发 |
| `evidence_conflict` | 独立的权威记录相互矛盾，或计数违反投递顺序 |
| `unverified` | 关联或来源证据不充分 |

审批检查、已提交审批消费、Dispatcher 启动、实际派发尝试、收到的请求及业务提交分别采集和判定，禁止由其一推导其他计数。Dispatcher 启动两次而派发一次可以是正确的恢复行为。相同的独立流水 ID 重复出现只计一次；同一事件 ID 对应互相矛盾的授权事实报告冲突。下游提交与 HTTP 请求分开持久化，参考服务对每次有效请求都执行写入。缺少可信记录时计数为空，已观察到的违规保留，一条记录可以同时产生多种违规。`pending_reconciliation` 是合法待对账状态，不自动等价于失败或成功；预期处于该状态的演练必须另行确认没有重复派发和错误自动结算。

审批检查尝试由治理服务每次 `check_approval` 调用的观测日志计数。审批消费证据来自同事务审计：测试在隔离 schema 建立 `approval_consumption_audit`，`AuditedApprovalLedger` 只在 CAS 成功提交一次性消费的同一事务写入审计行，回滚、竞争失败和 `SAME_ACTION_REBOUND` 不留下记录；父进程提交后独立回读并核对归属。最终状态字段的布尔值只作对照，不作为消费次数的唯一证据。

S06 复用两个独立进程同步屏障与生产 PostgreSQL 审批存储，报告根据已提交审批字段核对消费，并核对实际进入确定性业务替身的调用数量。既有 M3-T2 负例还验证实参变化、审批有效期、Hard Deny 和取得 claim 后撤权。

## 联合验收

JD25–JD28 核心场景由 `tests/scenarios/test_m3_t5b2_joint_skill_chain.py::test_jd26_frozen_skill_chain_takeover` 驱动同一个绑定动作，全部经正式入口（见下节「真实冻结 Skill 业务链」）。`tests/scenarios/test_m3_t5b2_joint_recovery.py::test_reference_dispatcher_receipt_loss_takeover` 保留为组件回归：它用测试自有的参考执行器证明 JD21–JD24 的预算与对账语义，不代表冻结 Skill 已完整执行。

参考组件回归的流程：受控身份提交任务 → 子进程在正式派发前经 `GovernedModelService` 完成一次真实计量的模型调用（预算预留并以实际用量结算）→ 一次性审批检查与消费 → 正式派发 → 本地参考 HTTP 下游独立持久化业务提交 → 可信回执丢失 → 原 Worker 退出 → 身份撤权 → 租约过期后新 Worker 以更高 fencing 接管 → 当前身份与授权重验拒绝 → 旧围栏迟到回执被拒 → 第二次接管不改变派发计数 → 原始动作保留 `pending_reconciliation`。Principal、Sponsor、Initiator 走直接变更；`directory` 参数经真实 SCIM 路由暂挂 Sponsor，任务保守暂挂为 `queued` 并记录 `authority_hold_reason`。身份恢复（成员关系恢复或目录重新激活）后，再次恢复与显式重试均不重新派发：已失败任务保持终态，暂挂任务被开放 claim 转入 `reconciliation_required`，业务请求与提交保持一次。`test_late_unknown_after_clean_release_restores_the_hold` 按 Agent C 的最终语义核对：清洁释放的预留收到迟到 UNKNOWN 时撤回释放并恢复未知占用，`released` 与 `unknown_hold` 不会同时为真。

JD29 由 `test_m3_t5b2_joint_isolation.py` 在同一存储内为两个租户使用相同的下游相关键并发执行写入，并叠加成员表并发读；只撤销租户 A 的 Principal，核对身份、预算账本作用域、Artifact 绑定和对账关联各自隔离。

JD01–JD08、JD30 由 `tests/scenarios/test_m3_t5b2_integrated.py` 与容器内探针 `_m3_t5b2_integrated.py` 完成：JD01 在参考部署的 `maintenance` 服务内以只读挂载运行 `scripts.m3_t5b2.run smoke`；JD02–JD08、JD30 通过生产入口创建三类主体、三个 Principal、一个 Artifact、成功与未决两个受控动作、已消费的一次性审批、实际结算与未知占用两条预算记录，记录指纹后撤销 Principal、移除 Sponsor 与 Initiator 成员、收窄一个读者的来源范围，经 `scripts/m3_t5a_recovery.py` 真实备份与恢复，再比对指纹、以当前授权重新判定并尝试重新 claim 两个动作。

## 真实冻结 Skill 业务链

执行入口全部为生产实现，测试只提供确定性模型、合成业务数据、本地受控 HTTP 下游、模拟企业目录、可控故障注入和隔离的 PostgreSQL schema：

1. 创建受控 Agent 与身份绑定：`_add_agent` 建立版本、Principal 与默认部署，`PrincipalRegistry.replace_sponsor` 经正式入口绑定 Sponsor。
2. 创建并冻结 Skill 版本 A：`SkillModel` 与 `SkillVersionModel`（版本 1，`content_hash` 覆盖名称、指令、工具、脚本与引用）。
3. 绑定冻结版本：AgentVersion 的 `config_snapshot` 声明 `skills`、受控工具与 `rest_write` 剖面，`ref_manifest` 固定 `skill_id` 与版本 1；`ToolPolicyModel` 对受控工具声明 `ask` 规则。
4. 正式提交：`TaskControlService.submit` 以 `controller_loop`、`controller.skill_catalog` 与 `approval_wait` 创建任务。任务创建后发布可区分的版本 B（版本 2 且活动行指令改为 B）。
5. 正式 Worker 与 Runtime：独立子进程运行 `DurableWorker` + 生产 `PlatformTaskDispatcher`。`freeze_controller_skill_catalog` 在模型使用前把版本 A 固定到任务（`ControllerSkillCatalogModel.pins` 记录 `version`、`version_sha256`），内容取自版本快照而非活动行。
6. 模型治理与预算计量：Runtime 经 `_ProductionRuntimePort.llm_invoke_structured` 为每次模型调用执行 `begin_model_call` → 生产 `QuotaBudgetLedger.reserve`，确定性模型替身由正式执行链触发，并以实际用量结算。
7. Skill 实际执行：模型第一轮调用 `load_skill`，工具结果含版本 A 指令且不含版本 B 指令；第二轮提出受控 Gateway 写入。
8. 一次性审批：提案在执行前把任务停在 `waiting_approval`，`ApprovalAuthorityModel` 以实际提案的工具、参数摘要、接收方与任务范围铸造绑定；父进程 `decide(approved)` 并经 `issue_command(RESUME)` 唤醒；恢复后的同一次尝试在真实派发处消费绑定。测试把生产组合解析到的 `SqlApprovalLedger` 替换为同事务审计子类，已提交消费以 `approval_consumption_audit` 独立回读。
9. 受控工具调用与 Gateway：`ToolCallExecutor` 经 `SqlActionLedgerHook` 记录 `ActionIntentRow` 并以派发租约 claim，`RestToolExecutor` 向参考下游发出真实 HTTP POST；下游独立记录请求与业务提交后断开连接。
10. 可信回执丢失与进程退出：子进程在 HTTP 边界观察到连接中断后写出租约、claim 令牌与动作键，随即以退出码 74 退出，不记录任何结果。
11. 身份撤权与接管：Principal 经 `PrincipalRegistry.transition`，Sponsor/Initiator 经成员关系删除，目录场景经正式 SCIM authority-confirmation 暂挂 Sponsor；租约过期后新进程 `reconcile()` 以更高 fencing 接管，当前身份与授权重验拒绝，旧围栏的迟到回执被 `StaleFenceError`/`LateOutcomeError` 拒绝，第二次接管不改变 `dispatch_starts`，原动作保留 `pending_reconciliation` 并出现在管理员投影中。
12. 身份恢复：成员关系恢复或目录重新激活后再次恢复不重派原动作，业务请求与提交保持一次；Principal 撤销为终态，不做恢复。

绑定不一致时拒绝：`ref_manifest` 指向不存在的版本时 `SkillPinResolutionError` → `SkillCatalogFreezeError`，任务以 `skill_catalog_freeze_failed` 失败，没有模型轮次、模型预留、审批绑定、业务请求或消费（`test_frozen_skill_binding_mismatch_refuses_execution`）。

可信关联：租户、工作区、Principal、Sponsor、Initiator、Task、原始 Run、冻结版本、动作键、审批绑定、派发请求与业务提交通过生产绑定关系关联，不假设标识相等，也不以时间戳、测试名或租户猜测：

- 唤醒继续同一 Run（`store.run_for_task(task) == 提交时的 run_ref`）；`list_run_actions` 中 `execution_id` 等于审批等待契约的 `invocation_id` 的那一行即业务动作，且 `pending_reconciliation`。
- 审批绑定的 `consumed_by_invocation_id` 等于审计表回读的唯一已提交消费，绑定的 `arguments_digest` 等于实际工具参数的摘要；审批调用键与下游业务标识是不同标识，由同一次崩溃执行绑定。
- 下游请求与提交按请求体中的业务相关键与 `Action` 绑定经 `bound_rows` 选取。
- 模型计量归属：子进程包装生产 `PlatformGovernance.begin_model_call`，只观察其返回的预留键，这些键即本次执行链的模型预留；父进程在链运行期间于同一租户发起一次独立的对照模型调用（同样经生产预算门），对照键不在链键集合中。接管、迟到回执与身份恢复后链键的结算与用量不变，不重复扣费。
- 报告只保留脱敏别名：版本以 `frozen_a` 等固定类别出现，Skill 正文、包摘要、参数与标识不出现在报告中。

## D01–D100 验收映射

表中的「专项」指 `tests/test_execution/test_m3_t5b2_postgres.py`，「组件」指同目录的 `test_m3_t5b2_timeline.py`、`test_m3_t5b2_evidence.py`、`test_m3_t5b2_reconciliation.py`、`test_m3_t5b2_acceptance.py` 和 `test_m3_t5b2_cli.py`。「基线回归」表示对应生产路径由既有场景验证。

| 编号 | 证据及范围 |
| --- | --- |
| D01–D02 | 专项的 `l1-sponsor-scim` 记录模拟目录来源、生效时间及独立平台接收时间 |
| D03–D06 | 专项 `test_revocation_latency` 核对提交返回、新进程读取、独立唤醒与实际派发拒绝 |
| D07 | 专项的 S05 与 `test_m3_t5b2_joint_recovery.py` 在管理员投影读取后采 T6 |
| D08–D11 | 时间线和统计组件测试覆盖指标、探测区间、缺失值和无序时钟 |
| D12 | 独立计时实现与 S05 的租约跳时 |
| D13–D16 | 专项三主体的前置允许、三主体变更和受控动作拒绝 |
| D17–D18 | 专项成员资格注入。角色降级由 `test_m3_t2_wake_authorization.py` 回归覆盖 |
| D19–D22 | 正式 SCIM 路由与模拟目录专项。既有 SCIM freshness 测试覆盖重复、旧版本和未来证据 |
| D23–D26 | 授权、SCIM freshness/restrictions 基线回归，专项 L5 验证生产授权读取不可用时暂挂 |
| D27 | 专项 SCIM 合法恢复后启动新的任务 |
| D28 | 双组织 PostgreSQL 对照、对账关联组件和 `test_m3_t5b2_joint_isolation.py` |
| D29–D30 | 专项独立进程唤醒。审批恢复使用已有 `test_approval_resume_rechecks_identity_before_approval_authority` |
| D31–D32 | 专项通过真实定时扫描验证未消费令牌，Child Run 完成后走正式回流，验证撤权父任务不消费结果 |
| D33–D38 | S04/S05 专项和 M3-T2 基线，分别记录接管、永久撤销、暂挂、令牌、审批和派发重验 |
| D39–D40 | SCIM 恢复专项及 M3-T2 双租户独立进程对照 |
| D41–D45 | S05、参考组件回归与真实 Skill 链的 HTTP 持久化、断流、独立进程退出和更高 fencing |
| D46–D52 | S05、参考组件回归与真实 Skill 链的实际原动作审批、派发、流水、failed 投影、旧围栏和重复接管 |
| D53 | Kill Switch 基线已结算动作不重派。备份恢复复验见 JD06 |
| D54–D57 | `test_task_control_service.py` 对账查询及分类器组件测试覆盖明确未执行、意图、可重放、不可用结果 |
| D58–D60 | M3-T2 双租户对照。S05 管理员授权和审计。分类器只读报告 |
| D61–D65 | PostgreSQL 审批账本、独立双进程竞争，以及 M3-T2 基线的 claim 后撤权与审批拒绝 |
| D66 | M3-T2 基线变更实参后申请有效性 |
| D67–D68 | 专项分别变更已批准的业务对象或接收方，检查拒绝且 PostgreSQL 审批保持未消费 |
| D69–D71 | M3-T2 独立 CAS、Hard Deny、进程间审批过期。业务对象和接收方见 D67–D68 |
| D72 | S05 与 JD26 分开记录已观测审批检查、同事务审计消费及派发。S06 缺少可信检查计数时保留未知 |
| D73–D84 | 对账组件（RD01–RD16）、S05、JD26 与 JD29，覆盖匹配、证据缺失、去重、两类重复、审批契约、冲突、跨租户和迟到回执 |
| D85–D90 | `latency` L1–L6，L5 以查询级故障注入验证，资源恢复后联合负载见 JD17–JD24 |
| D91–D92 | 统计组件、实际观测与机器可读报告 |
| D93–D97 | 独立运行入口、PostgreSQL/HTTP、脱敏输出、每轮临时资源；组件 `test_m3_t5b2_cli.py` 与 `test_m3_t5b2_acceptance.py` |
| D98–D99 | 任务交接记录中的受影响回归及共享/source 脚本检查退出码，见下文复验记录 |
| D100 | 待最终集成树的独立评审与单一 PR CI |

## 联合验收与生产适配

A、B、C 的交付均已合入 `origin/main`。下表为第一轮在 Agent C 修复（#481）合入后的基线 `1fed1f8d` 上的历史记录；第二轮的映射变化与结果见「第二轮联合验收预验收」。第一轮的 JD25–JD27 由参考执行器证明，不代表真实冻结 Skill 已完整执行，该缺口由第二轮 P1-06 修复。

| 编号 | 联合场景 | 执行入口 | 结果 |
| --- | --- | --- | --- |
| JD01 | Agent A 参考部署运行本撤权演练工具 | `test_m3_t5b2_integrated.py::test_reference_deployment_runs_rehearsal_tool` | 通过 |
| JD02 | 撤权前身份绑定与动作事实能够备份 | `test_m3_t5b2_integrated.py::test_reference_restore_keeps_revocation_budget_and_actions` | 通过 |
| JD03 | 恢复后 Principal、Sponsor、Initiator 绑定指纹一致 | 同上 | 通过 |
| JD04 | 恢复暂停期间受保护派发为零 | 同上（两次守卫均 `process_exit_without_asgi_startup`，计数一致） | 通过 |
| JD05 | 已有 Kill Switch 恢复后继续生效 | 同上（`dispatch_probe.py` 的 `freeze_preserved`、`revoked_approval_refused`） | 通过 |
| JD06 | 已成功动作恢复后不重复派发 | 同上（`duplicate_dispatches: 0`，重新 claim 失败） | 通过 |
| JD07 | 原始 `pending_reconciliation` 恢复后可查询 | 同上（`pending_reconciliation: true`，投影可读） | 通过 |
| JD08 | 恢复后按当前授权重判，历史快照不扩大权限 | 同上（Principal `revoked`、成员已删除、收窄范围为空、无范围读取被拒） | 通过 |
| JD09 | Chat 生成 Artifact，撤权后 REST 读取重判 | `test_m2_t5_r1_artifact_transport.py::test_rest_reads_the_chat_artifact_after_durable_retrieval[revoke]` | 通过 |
| JD10 | REST 生成 Artifact，撤权后 Chat 读取重判 | `test_m3_t5b2_joint_artifact.py` | 通过 |
| JD11 | Child Run 创建后撤权，执行时重验 | `test_agent_child_retains_the_accepted_reference_outside_prompt_text[child]`、专项 `test_child_callback_rechecks_revoked_parent` | 通过 |
| JD12 | 读写分段之间撤权，第二段不继续外发 | `…[return]`、`test_projected_write_never_replays_the_original_effect[*-checkpoint_revoked]` | 通过 |
| JD13 | 来源授权收窄后禁止超范围释放 | `test_rest_reads_the_chat_artifact_after_durable_retrieval[release-drift]`、`[revoke]` | 通过 |
| JD14 | 历史受保护 Offload 与回执不因恢复扩大读取 | `test_m2_t5_r1_recovery_integration.py::test_joint_artifact_recovery` | 通过 |
| JD15 | 接收方或对象变化后按当前规则重判 | 专项 `test_s06_approval_rejects_changed_object_or_recipient[*]`、`…[*-account_refused]` | 通过 |
| JD16 | 已结算动作的释放拒绝不改变原始成功事实 | `…[*-accept]`、`…[*-lose_receipt]` | 通过 |
| JD17 | 无额外负载的撤权传播基线 | 专项 `test_revocation_latency[L1-*]`、`[l1-sponsor-scim]` | 通过 |
| JD18 | 热点租户存在时正常租户时延可测 | `[L2-*]`、`[L3-*]` | 通过 |
| JD19 | 连接池竞争时重验无错误放行 | `[L4-*]` | 通过 |
| JD20 | 连接池恢复后已撤权身份仍受限 | `[L4-*]`、`[L6-*]` | 通过 |
| JD21 | 撤权前真实模型消费得到保留 | `test_m3_t5b2_joint_recovery.py::test_pre_revocation_model_consumption_is_preserved` | 通过 |
| JD22 | 未实际调用的新模型请求不产生虚假消费 | `::test_post_revocation_model_request_has_no_consumption[*]` | 通过 |
| JD23 | `unknown_hold` 与 `pending_reconciliation` 分别保留 | `::test_unknown_hold_and_pending_reconciliation_are_kept_apart`、`::test_late_unknown_after_clean_release_restores_the_hold` | 通过（基线 `1fed1f8d`） |
| JD24 | Worker 接管后无重复派发及重复结算 | `::test_takeover_has_no_duplicate_dispatch_or_settlement[*]` | 通过（基线 `1fed1f8d`） |
| JD25 | Skill、审批、受控写入与身份时间线可关联 | `::test_jd26_receipt_loss_takeover[*]`（参考执行器，第一轮） | 通过（历史；第二轮改为真实 Skill 链） |
| JD26 | 写入、回执丢失、退出、撤权、接管闭环 | 同上（参考执行器，第一轮） | 通过（历史；第二轮改为真实 Skill 链） |
| JD27 | 原始动作待对账且写入未重复 | 同上（参考执行器，第一轮） | 通过（历史；第二轮改为真实 Skill 链） |
| JD28 | 身份恢复后原始未决动作不自动重派 | `::test_identity_restore_does_not_redispatch[*]`（第一轮） | 通过（历史；第二轮改为真实 Skill 链） |
| JD29 | 多租户压力下身份、预算、Artifact 与对账隔离 | `test_m3_t5b2_joint_isolation.py` | 通过 |
| JD30 | 备份恢复后撤权、预算与动作状态统一核对 | `test_reference_restore_keeps_revocation_budget_and_actions` | 通过 |
| JD31 | 脱敏报告口径一致，计数可相互解释 | `test_m3_t5b2_acceptance.py::test_reports_explain_each_other` 与 `integrated` 的 `report_inconsistent` 判定 | 通过 |
| JD32 | 四方受影响回归在最终集成树通过 | `integrated` 的 `reference-a/b/c`、`quota`、`runner` 组、Agent C 迟到结算回归与 S02 回归 | 通过（最终运行 `20261231T064706Z-306e2de7c388`，退出码 0；Runner 回归的历史负载敏感记录见集成运行记录） |

### 第一轮修复验收 RD01–RD40

| 编号 | 结果 | 证据 |
| --- | --- | --- |
| RD01–RD02 | 通过 | `test_m3_t5b2_reconciliation.py` 的 RD01、RD02 用例；修复前基线复现见上文 |
| RD03–RD16 | 通过 | 同文件 RD03–RD16 用例，覆盖重复消费、多次检查、免审批兼容、必需证据缺失、零派发与零请求冲突、回执矛盾、启动与派发区分、去重、多违规共存、缺失不覆盖违规、跨租户与历史结构 |
| RD17 | 通过 | `test_m3_t5b2_cli.py`：`integrated` 不再返回 `joint_regression_pending` |
| RD18 | 通过 | `integrated` 在全部环境组下实际启动并完成联合验收，见下文集成运行记录 |
| RD19 | 通过 | `test_rd17_integrated_without_environment_reports_unverified`（无外部组：`unverified`、`environment_missing`、退出码 2、仅组件组执行）与 `test_rd19_partial_environment_runs_what_it_can_and_stays_incomplete`（部分环境：可运行组执行、`incomplete`、退出码 2、凭据不泄露） |
| RD20–RD24 | 通过 | `test_m3_t5b2_acceptance.py` 的进程异常、跳过、矩阵缺项、违规影响退出码、证据缺失用例 |
| RD25–RD26 | 通过 | 多轮独立目录与 `test_rd26_first_failure_is_never_overwritten` |
| RD27 | 通过 | `test_rd27_independent_mode_still_passes` 与 `--help` 用例；下文独立模式实测 |
| RD28 | 通过 | `test_reports_explain_each_other`、`case_id` 拒绝标识符、CLI 用例对报告目录的敏感串扫描 |
| RD29–RD34 | 通过 | 专项三主体、L1–L6、S04、S05、S06 与十轮审批竞争，见下文实测 |
| RD35–RD36 | 通过 | JD01–JD16 |
| RD37 | 通过 | JD17–JD24 在 Agent C 合入后的基线 `1fed1f8d` 复跑，RC 受影响预算回归 84 项通过 |
| RD38 | 通过 | JD25–JD32 在最终树 `dc176105` 的集成运行中全部通过（`20261231T064706Z-306e2de7c388`） |
| RD39 | 通过 | 原 D01–D100 重新核对；D98 见集成运行记录 |
| RD40 | 待评审 | 最终 Git Tree 独立评审、共享检查与 CI |

### 第二轮修复验收 RD2-01–RD2-48

「组件」指 `tests/test_execution/test_m3_t5b2_evidence_completeness.py` 与 `test_m3_t5b2_acceptance.py`；「链」指 `tests/scenarios/test_m3_t5b2_joint_skill_chain.py`；「参考」指 `test_m3_t5b2_joint_recovery.py`。标注「预验收」的项在 Agent C 第二轮修复合入前的基线上执行，合入后必须在最终集成树重跑；RD2-44 与 §11.2 的尝试归属项依赖 Agent C 的 P1-04，当前为待办。

| 编号 | 结果 | 证据 |
| --- | --- | --- |
| RD2-01 | 通过 | 组件 `test_rd2_01_empty_real_reconciliation_no_longer_passes`；修复前复现见「P1-05」 |
| RD2-02 | 通过 | 组件 `test_rd2_02_synthetic_only_reconciliation_no_longer_passes`（`synthetic_only` + `evidence_missing`） |
| RD2-03 | 通过 | 组件 `test_rd2_03_pending_with_unverified_authority_no_longer_passes`（`unverified_reconciliation`，JD26 `failed`） |
| RD2-04 | 通过 | 组件 `test_rd2_04_each_chain_subject_needs_its_own_real_reconciliation[*]` |
| RD2-05 | 通过 | 组件 `test_rd2_05_missing_approval_race_evidence_blocks` |
| RD2-06 | 通过 | 组件 `test_rd2_06_missing_timeline_blocks_its_scenario[*]`、`test_rd2_06b_*` |
| RD2-07 | 通过 | 组件 `test_rd2_07_synthetic_samples_never_replace_real_joint_evidence` |
| RD2-08 | 通过 | 组件 `test_rd2_08_one_unrelated_row_satisfies_no_code` |
| RD2-09 | 通过 | 组件 `test_rd2_09_one_parametrized_scenario_without_evidence_blocks` |
| RD2-10 | 通过 | 组件 `test_rd2_10_a_row_cannot_satisfy_an_unrelated_scenario` |
| RD2-11 | 通过 | 组件 `test_rd2_11_rounds_never_fill_each_others_gaps` |
| RD2-12 | 通过 | 组件 `test_rd2_12_damaged_reports_block`（截断、非对象、缺关键字段 → `report_corrupted`） |
| RD2-13 | 通过 | 组件 `test_rd2_13_pending_plus_unknown_authorization_blocks_the_complete_pass` |
| RD2-14 | 通过 | 组件 `test_rd2_14_legitimate_pending_with_complete_evidence_passes` |
| RD2-15 | 通过 | 组件 `test_rd2_15_every_violation_stays_visible_next_to_unverified` |
| RD2-16 | 通过 | 组件 `test_rd2_16_confirmed_zero_and_unknown_stay_apart` |
| RD2-17 | 通过 | 组件 `test_rd2_17_missing_one_time_consumption_evidence_blocks` |
| RD2-18 | 通过 | 组件 `test_rd2_18_actions_without_approval_keep_their_contract` |
| RD2-19 | 通过 | 组件 `test_rd2_19_same_local_aliases_in_different_processes_never_merge` |
| RD2-20 | 通过 | 组件 `test_rd2_20_same_local_ids_across_tenants_stay_isolated` |
| RD2-21 | 通过 | 组件 `test_rd2_21_rounds_do_not_pollute_each_other` |
| RD2-22 | 通过 | 组件 `test_rd2_22_timeline_reconciliation_budget_and_joint_reports_correlate`；链的真实行经 `integrated` 的 `linkage` 校验 |
| RD2-23 | 通过 | 组件 `test_rd2_23_summary_joint_matrix_and_exit_code_agree`；`test_m3_t5b2_cli.py` 的退出码契约 |
| RD2-24 | 通过 | 组件 `test_rd2_24_first_failure_and_diagnostics_stay_redacted`、`test_reports_explain_each_other` |
| RD2-25 | 通过（预验收） | 链：`SkillVersionModel` 版本 1 固定到 `ref_manifest` 与 `ControllerSkillCatalogModel.pins` |
| RD2-26 | 通过（预验收） | 链：任务创建后发布版本 2 并改活动行；`load_skill` 结果含 A 指令、不含 B 指令 |
| RD2-27 | 通过（预验收） | 链 `test_frozen_skill_binding_mismatch_refuses_execution`：`skill_catalog_freeze_failed`，零模型轮次、零预留、零审批、零请求 |
| RD2-28 | 通过（预验收） | 链：`TaskControlService.submit` 与子进程 `DurableWorker` + `PlatformTaskDispatcher` |
| RD2-29 | 通过（预验收） | 链：`load_skill` 真实执行；Runner 沙箱链由 `test_runner_managed_skill_gateway.py` 另行回归 |
| RD2-30 | 通过（预验收） | 链：模型轮次数 = 链内预留键数，均由 `begin_model_call` 在执行链内观察 |
| RD2-31 | 通过（预验收） | 链：预留经生产 `QuotaBudgetLedger`，结算为 `actual` |
| RD2-32 | 通过（预验收） | 链：`RestToolExecutor` 真实 HTTP POST，参考下游独立记录 |
| RD2-33 | 通过（预验收） | 链：绑定 `arguments_digest` = 实际参数摘要，`consumed_by_invocation_id` = 审计回读的唯一消费 |
| RD2-34 | 通过（预验收） | 链：参考下游 `requests` 与 `writes` 各 1 |
| RD2-35 | 通过 | `JOINT_FACTS` 要求真实事实字段；旧固定 `skill` 标签已被移除 |
| RD2-36 | 通过（预验收） | 链：同租户对照模型调用的键不在链键集合中，接管与恢复后链键用量不变 |
| RD2-37 | 通过（预验收） | 链 `[principal]` |
| RD2-38 | 通过（预验收） | 链 `[sponsor]` |
| RD2-39 | 通过（预验收） | 链 `[initiator]` |
| RD2-40 | 通过（预验收） | 链 `[directory]`（正式 SCIM authority-confirmation 暂挂 Sponsor） |
| RD2-41 | 通过（预验收） | 链：`current_token > original.fencing_token`，`late-receipt` 子进程被拒 |
| RD2-42 | 通过（预验收） | 链：请求 1、提交 1、接管后 `dispatch_starts` 不变 |
| RD2-43 | 通过（预验收） | 链（Sponsor、Initiator、目录）：恢复后再次恢复不重派，对照任务成功 |
| RD2-44 | 通过 | 链与 `test_m3_t5b2_joint_budget_attempts.py[*]`：#483 合入后 rebase 到 `2ef3fc49`，§11.2 后三行按最终尝试归属语义通过，接入 JD23/JD24（最终树 `5fb42198` 集成运行 `step6` 组通过） |
| RD2-45 | 通过（预验收） | 链已接入 `GROUPS`/`TARGETS`/`MATRIX` 的 JD25、JD26 |
| RD2-46 | 通过 | JD31 通过（报告回读审计无问题）；JD32 在修复跨年时钟后的最终树 `23517862` 通过（`20270102T110610Z-af4345741646`） |
| RD2-47 | 通过 | JD01–JD32 在最终集成树全部重新执行并提供映射，整轮 `passed`，退出码 0 |
| RD2-48 | 待评审 | RD2-01–RD2-47 在最终树通过；独立评审、共享检查与 CI 在该树待完成 |

### 第二轮联合验收预验收

本节的 JD01–JD32 结果先在 Agent C 第二轮修复（P1-04）合入前的基线上以预验收方式执行；合入并修复跨年时钟问题后，同一映射在最终集成树 `23517862` 全部重新执行并通过（JD01–JD32，整轮 `passed`，见「最终集成树运行记录」）。第一轮 JD25–JD28 由参考执行器证明的记录保留为历史，不再作为冻结 Skill 完整执行的证据。

| 编号 | 测试文件及名称 | 对应场景与核心断言 | 脱敏证据位置 | 预验收状态 |
| --- | --- | --- | --- | --- |
| JD01 | `test_m3_t5b2_integrated.py::test_reference_deployment_runs_rehearsal_tool` | 参考部署 `maintenance` 内运行 `smoke`，退出码 0，Git 身份继承 | `joint.jsonl` JD01 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD02–JD08、JD30 | `::test_reference_restore_keeps_revocation_budget_and_actions` | 真实 `pg_dump`/恢复、守卫、Kill Switch、指纹、当前授权重判 | `joint.jsonl` JD02–JD08、JD30 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD09 | `test_m2_t5_r1_artifact_transport.py::test_rest_reads_the_chat_artifact_after_durable_retrieval[revoke]` | 撤权后 REST 读取重判 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD10 | `test_m3_t5b2_joint_artifact.py` | REST 生成、撤权后 Chat 重判 | `joint.jsonl` JD10 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD11 | S02 `…[child]`、专项 `test_child_callback_rechecks_revoked_parent` | Child Run 执行时重验 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD12 | S02 `…[return]`、`…[True-checkpoint_revoked]` | 读写分段之间撤权阻止外发 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD13 | S02 `…[release-drift]`、`…[revoke]` | 来源收窄后禁止超范围释放 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD14 | `test_m2_t5_r1_recovery_integration.py::test_joint_artifact_recovery` | 历史受保护 Offload 恢复后不扩大读取 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD15 | 专项 `test_s06_approval_rejects_changed_object_or_recipient[*]`、S02 `…[True-account_refused]` | 对象或接收方变化后审批未消费 | `joint.jsonl` JD15（`consumed=false`、`violation=approval_binding_invalid`） | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD16 | S02 `…[accept]`、`…[lose_receipt]` | 释放拒绝不改变原结算事实 | `checks.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD17–JD20 | 专项 `test_revocation_latency[l{1..6}-*]`、`[l1-sponsor-scim]` | 三主体 × 负载的撤权传播、唤醒与派发拒绝；L5 保守暂挂 | `timeline.jsonl`（每个实例一行，含实测区间） | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD21 | `test_m3_t5b2_joint_recovery.py::test_pre_revocation_model_consumption_is_preserved` | 参考组件回归：撤权前模型消费保留 | `reconciliation.jsonl`、`joint.jsonl` JD21 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD22 | `::test_post_revocation_model_request_has_no_consumption[*]` | 撤权后新请求无虚假消费 | `joint.jsonl` JD22 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD23 | `::test_unknown_hold_and_pending_reconciliation_are_kept_apart`、`::test_late_unknown_after_clean_release_restores_the_hold` | 两类未知分别保留；迟到 UNKNOWN 撤回释放 | `joint.jsonl` JD23（两行） | 通过（最终树 `5fb42198`，含 §11.2 尝试归属扩展） |
| JD24 | `::test_takeover_has_no_duplicate_dispatch_or_settlement[*]` | 接管后无重复派发与结算 | `reconciliation.jsonl`、`joint.jsonl` JD24 | 通过（最终树 `5fb42198`，含 §11.2 尝试归属扩展） |
| JD25 | `test_m3_t5b2_joint_skill_chain.py::test_jd26_frozen_skill_chain_takeover[*]` | 冻结 Skill、审批、受控写入、预算与时间线可信关联 | `reconciliation.jsonl`、`timeline.jsonl`、`skill.jsonl`、`joint.jsonl` JD25 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD26 | 同上 + 专项 `test_s06_approval_race_evidence` | 真实写入、回执丢失、退出、撤权、更高 fencing 接管闭环；一次性审批竞争 | 同上 + `approval-race.jsonl` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD27 | 同上 | 原动作待对账且写入未重复 | 同上 + `joint.jsonl` JD27 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD28 | 同上（Sponsor、Initiator、directory） | 身份恢复后不自动重派原未决动作 | 同上 + `joint.jsonl` JD28 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD29 | `test_m3_t5b2_joint_isolation.py::test_same_local_identifiers_stay_isolated` | 多租户同相关键下身份、预算、Artifact 与对账隔离 | `reconciliation.jsonl`、`joint.jsonl` JD29 | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD31 | `test_m3_t5b2_acceptance.py::test_reports_explain_each_other` 与 `integrated.finalize()` 的报告回读审计 | 脱敏报告口径一致、计数可相互解释 | `joint.jsonl` JD31、`summary.json` 的 `report_problems` | 通过（预验收，`20270101T004430Z-321404bfcbfb`） |
| JD32 | `reference-a/b/c`、`quota`、`runner` 组与 S02、迟到结算回归 | 四方受影响回归在同一树通过 | `checks.jsonl` | 通过（最终树 `23517862`，`20270102T110610Z-af4345741646`） |

#### 第二轮实测记录

环境均为本任务独立创建的回环实例：`postgres:16-alpine` 容器 `heca53-pg`，库 `hecate_m3_t5b2_step6`、`hecate_m3_t3_identity`、`hecate_m3_t5b1_quota`，后两者以 `alembic upgrade head` 迁移至 `011_quota_reservation_open_scope`；参考镜像 `hecate-reference:heca53` 与带开发依赖的 `hecate-reference:heca53-test`、受管 Runner 镜像 `hecate-runner-isolated:heca53` 均由本树构建，并核对镜像内 `budget_reservations.py` 的摘要与宿主一致。Runner 配置要求 `deepagents.isolated_worker_image` 为 `sha256:` 形式的本地镜像 ID，因此 `HECATE_TEST_ISOLATED_RUNNER_IMAGE` 必须填镜像 ID 而不是 `名称:标签`。

独立模式（最终树 `20d2c4db` / `cae3d11c`，退出码均为 0）：

| 模式 | 结果 |
| --- | --- |
| `identity` | 29 通过 |
| `wake` | 40 通过 |
| `latency --rounds 3 --concurrency 4 --probe-interval 0.025` | 三轮各 19 项通过，57 个时间线样本，JD17–JD20 按证据契约判定通过 |
| `crash-recovery --rounds 3` | 三轮各 7 项（S05 × 3 与真实 Skill 链 × 4），21 条对账观测全部 `pending_reconciliation`，JD25、JD27、JD28 通过 |
| `approval-race --rounds 10` | 十轮各 3 项，20 个进程参与，审批消费 10、业务调用 10 |
| `reconciliation`、`tenant-isolation` | 通过 |
| `test_runner_managed_skill_gateway.py` 单独执行 | 32 通过、0 失败 |
| `test_m3_t5b2_cli.py` | 5 通过（无外部环境 `unverified`、部分环境 `incomplete`、独立模式、参数校验、`--help`） |

独立运行期间修正了一处判定缺陷：`approval-race` 模式只选中了 JD26 的竞争用例，却因缺少未选中的链用例的 `joint` 行而被判 `evidence_missing`；现在只有整条编号的全部用例都被选中时才判定该编号的 `joint` 证据（`test_rd2_05b_partial_selection_judges_only_what_ran`）。

`integrated --rounds 1 --deadline 3600` 共执行两次，如实并列：

| 运行编号 | 提交 / Git Tree | 通过 / 失败 | 矩阵 | 结论与原因 |
| --- | --- | --- | --- | --- |
| `20261231T170844Z-eadb2f362bfb` | `2ce48ef6` / `7ff9fadf`（启动时工作区含编辑中的文档与契约改动） | 330 / 19 | JD01–JD31 通过；JD32 失败 | `incomplete`：`runner` 组 19 项在 `start_runner` 退出，原因是把镜像标签填入了只接受镜像 ID 的变量；另含 `dirty_worktree` |
| `20270101T004430Z-321404bfcbfb` | `20d2c4db` / `cae3d11c`（干净） | 346 / 4 | JD01–JD31 通过；JD32 失败 | `incomplete`：仅 `tooling` 组中 Agent C 范围的 `test_m3_t5b1_late_settlement.py` 4 项失败（见下文）；`runner` 组在集成序列中 32 项全部通过 |

第二次运行逐组结果：

| 组 | 通过 | 失败 | 退出码 | 用时 s |
| --- | ---: | ---: | ---: | ---: |
| `tooling` | 177 | 4 | 1 | 108 |
| `runner` | 32 | 0 | 0 | 601 |
| `identity` | 29 | 0 | 0 | 15 |
| `quota` | 30 | 0 | 0 | 169 |
| `step6` | 71 | 0 | 0 | 498 |
| `reference-a` | 12 | 0 | 0 | 92 |
| `reference-b` | 1 | 0 | 0 | 184 |
| `reference-c` | 1 | 0 | 0 | 96 |
| `reference-d` | 2 | 0 | 0 | 106 |

第二次运行的核心统计（23 条对账观测，全部为真实样本，合成样本 0，`unknown_samples` 均为 0）：审批检查 23、已提交审批消费 23、Dispatcher 启动 47、实际业务派发 23、下游请求 23、下游业务提交 23，重复派发 0、重复副作用 0、已确认撤权后未授权派发 0、传播期间派发 0、重复审批消费 0、未授权审批派发 0；唯一结论为 `pending_reconciliation`。真实冻结 Skill 链 4 次执行（Principal、Sponsor、Initiator、目录各 1）：Skill 执行 4、链内模型调用 8（每次执行 2 轮，均由 `begin_model_call` 在执行链内观察）、链内预留 8 全部以 `actual` 结算、同租户对照调用 4（每次执行 1，键不在链键集合中）、未知占用 0、清洁释放 0、每次执行结算用量 10；审批检查 4、已提交审批消费 4、Dispatcher 启动 11（目录场景 2，其余 3）、派发 4、下游请求 4、下游提交 4、更高 fencing 接管 4、迟到回执拒绝 4、身份恢复后重派 0。审批竞争 2 个进程、消费 1、派发 1。联合证据逐编号计数：JD25/26/27 各 4、JD28 4（Principal 场景记 `identity_restored=false`、`control_task=not_applicable`，JD28 只判定 Sponsor、Initiator、目录三个实例）、JD22 2、JD23 2、JD24 3、JD15 2，其余各 1；时间线样本 40（19 条传播观测、3 条 S05、14 条参考组件回归、4 条真实 Skill 链），Skill 观测 4。整轮判定未出现 `evidence_missing`、`evidence_contract_violation`、`report_corrupted` 或 `report_inconsistent`，报告回读审计无问题，逐轮 Git Tree 与起始树一致。

第二次运行的撤权时延（每组 3 个主体样本，L1 另含 1 个 SCIM 样本）：

| 负载 | 可见性有效样本 | 平台提交 P50 ms | 提交至可见 P50 ms | 提交至唤醒拒绝 P50/P95 ms | 提交至派发拒绝 P95/P99 ms | 超时 |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| L1 | 4 | 7.2 | 16.7 | 137.6 / 161.6 | 179.2 / 179.2 | 0 |
| L2 | 3 | 26.7 | 23.8 | 189.5 / 230.1 | 243.8 / 243.8 | 0 |
| L3 | 3 | 28.4 | 28.2 | 168.3 / 213.7 | 239.0 / 239.0 | 0 |
| L4 | 3 | 5.4 | 84.9 | 207.6 / 227.9 | 245.8 / 245.8 | 0 |
| L5 | 0 | 6.3 | 未知 | 未知 / 未知 | 未知 / 未知 | 0 |
| L6 | 3 | 5.8 | 17.0 | 137.0 / 158.4 | 164.1 / 164.1 | 0 |

模拟目录样本记录目录投递 6.3 ms、提交至唤醒拒绝 137.6 ms、提交至派发拒绝 150.5 ms。L5 的拒绝传播按设计记为未知。尾部分位受样本数量限制，仅作为受控演练观察值，不构成企业撤权 SLA。

Agent C 范围内的跨年失败：`tests/test_ops/test_m3_t5b1_late_settlement.py` 的 `TestReleasedThenActual` 中 `test_late_actual_charges_its_original_period`、`test_late_actual_stamp_inside_the_new_window_charges_the_current_row`、`test_unknown_then_actual_across_periods_charges_the_original_row`、`test_unknown_hold_settles_into_its_own_window` 自 2027-01-01 起在任意日期失败（单独复跑同样 4 项失败，退出码 1）：`assert await ledger.remaining() == pytest.approx(93.0)`（或 96.0）得到 100.0，而同一用例的用量行、`settled_usage_id` 与 `settlement_target` 断言都通过。只读核对的原因：`period_clock` 夹具把结算路径的时钟固定在 2026-12-01，而 `QuotaBudgetLedger.remaining()` 以真实 `datetime.now(UTC)` 读取当前月用量；2026-12 期间真实当月与夹具月份一致，进入 2027-01 后 12 月的用量不再计入。该文件与 `src/hecate/ops/budget_reservations.py` 均在 Agent C 的独占修改范围内，本任务未改动，已记录到 HECA-52；恢复条件是 Agent C 让 `remaining()` 与结算路径使用同一时钟来源并补跨期回归，之后在 rebase 后的树上复跑 `tooling` 组与 `integrated`。因此本轮预验收的结论是：本任务交付的验收组件、真实冻结 Skill 链与其余全部环境组在同一树上通过，JD01–JD31 的证据完整；JD32 与整轮 `passed` 要等 Agent C 的修复合入并在最终树重跑后才能成立。

#### 最终集成树运行记录

Agent C 的 P1-04 以 #483 合入后，本分支 rebase 到最终基线 `2ef3fc4960b6db85ea07a84f971cfaeb46b73a3e`（无新增迁移），由该树重建三个镜像（镜像内 `budget_reservations.py` 摘要与宿主一致，Runner 镜像 ID 以 `sha256:c3df6152` 开头），新增 `test_m3_t5b2_joint_budget_attempts.py` 并接入 JD23/JD24 后，在待评审提交 `5fb42198b0fb6f598515c6e064ec28fd71af511e`（Git Tree `ab7578f552454fcc66cf99497e960a694625e43f`）上执行：

| 命令 | 运行编号 | 结果 |
| --- | --- | --- |
| `smoke` | `20270102T100709Z-83be71f6495a` | 通过，退出码 0 |
| `integrated --rounds 1 --deadline 3600` | `20270102T100733Z-f988a4ca9c57` | 349 通过 / 4 失败；JD01–JD31 通过，JD32 失败；`incomplete`，退出码 1 |
| `crash-recovery --rounds 3` | `20270102T103922Z-6e53a1ca132c` | 三轮各 7 项通过，21 条对账观测全部待对账，退出码 0 |
| `approval-race --rounds 10` | `20270102T104435Z-c5addd11039a` | 前 9 轮通过，第 10 轮 `test_s06_approval_race_evidence` 在夹具 `setup` 阶段失败（瞬时），退出码 1 |
| `approval-race --rounds 10`（复跑） | `20270102T104749Z-44fb229ea446` | 十轮全部通过，20 个进程参与、审批消费 10、业务调用 10，退出码 0 |

集成运行启动时工作区唯一的未提交变更是本文档（代码与提交树一致，逐轮 Git Tree 与起始树一致），摘要因此另含 `dirty_worktree`；其余原因为 `failed_test`、`pytest_failed` 与 `jd_matrix_incomplete`，全部指向下述 4 个用例。逐组结果：`tooling` 177 通过 / 4 失败，`runner` 32 / 0，`identity` 29 / 0，`quota` 30 / 0，`step6` 74 / 0（含真实冻结 Skill 链 5 项与预算尝试 3 项），`reference-a` 12 / 0，`reference-b` 1 / 0，`reference-c` 1 / 0，`reference-d` 2 / 0。核心统计与预验收一致：23 条对账观测全部 `pending_reconciliation`，重复派发、重复副作用、撤权后未授权派发、重复审批消费均为 0；真实冻结 Skill 链 4 次执行的模型调用 8、链内预留 8（全部 `actual` 结算）、对照调用 4、审批消费 4、派发 4、下游提交 4、恢复后重派 0；JD23、JD24 的联合证据各 4 行；报告回读审计无问题，未出现 `evidence_missing`、`evidence_contract_violation`、`report_corrupted` 或 `report_inconsistent`。

该运行的撤权时延：L1 可见性有效样本 4、平台提交 P50 5.0 ms、提交至唤醒拒绝 P50/P95 99.0/154.1 ms；L2 172.3/181.6 ms；L3 166.8/209.4 ms；L4 164.5/184.2 ms；L6 118.8/151.8 ms；L5 按设计未知；模拟目录样本 86.9 ms（提交至唤醒拒绝）与 101.5 ms（提交至派发拒绝）。仅为受控演练观察值。

#483 没有改变上文的跨年失败：最终树上 `test_m3_t5b1_late_settlement.py` 的同样 4 项仍然失败，Agent C 自己的 `test_m3_t5b1_attempt_settlement.py` 另有 2 项（`test_late_bound_actual_charges_its_original_period`、`test_reset_history_keeps_the_old_attempt_revision_in_conflict`）因同一原因失败（`remaining()` 得到 100.0，期望 73.0）；该文件不在本任务的 `integrated` 目标内。这 6 项都在 Agent C 的独占修改范围内，随 #483 位于 `main`。

经任务负责人授权扩大范围后修复：`QuotaBudgetLedger.remaining()` 改为与结算路径、用量记录和配额服务共用同一用量时钟（`quota_module.datetime`），不再读取墙钟；生产中两者是同一时刻，差异只出现在移动该时钟的跨期用例。`tests/test_ops/test_m3_t5b1_late_settlement.py` 新增 `test_remaining_reads_the_usage_clock_not_the_wall_clock`，把时钟跨过两个周期边界核对余额。修复后 6 项全部通过，`tests/test_ops/test_m3_t5b1_*.py` 与 `test_budget_reservations.py` 共 75 项通过。

修复后在干净的最终待评审提交 `235178624a803ed34142f7c6a3f91ae6bc0d3c91`（Git Tree `428a0c0dc7bb10f679d0a45d37bc1cf3a655c21e`，镜像由该树重建，镜像内 `budget_reservations.py` 摘要与宿主一致，Runner 镜像 ID 以 `sha256:3bb6d646` 开头）上执行：

| 命令 | 运行编号 | 结果 |
| --- | --- | --- |
| `smoke` | `20270102T110553Z-3ce8aed30278` | 通过，退出码 0 |
| `integrated --rounds 1 --deadline 3600` | `20270102T110610Z-af4345741646` | **`passed`，退出码 0**：354 通过 / 0 失败 / 0 跳过，JD01–JD32 全部通过，`reasons` 为空，报告回读审计无问题 |

逐组结果：`tooling` 182 / 0（105 s）、`runner` 32 / 0（549 s）、`identity` 29 / 0（14 s）、`quota` 30 / 0（159 s）、`step6` 74 / 0（486 s）、`reference-a` 12 / 0（90 s）、`reference-b` 1 / 0（164 s）、`reference-c` 1 / 0（96 s）、`reference-d` 2 / 0（110 s），总用时约 32 分钟。核心统计与上一节一致：23 条对账观测全部 `pending_reconciliation`，重复派发、重复副作用、撤权后未授权派发、重复审批消费均为 0；真实冻结 Skill 链 4 次执行，模型调用 8、链内预留 8（全部 `actual` 结算）、对照调用 4、审批消费 4、派发 4、下游提交 4、恢复后重派 0；审批竞争 2 个进程、消费 1、派发 1；时间线样本 40、Skill 观测 4。该运行的撤权时延：L1 可见性有效样本 4、平台提交 P50 6.0 ms、提交至唤醒拒绝 P50/P95 119.6/154.9 ms；L2 196.3/203.1 ms；L3 173.1/189.4 ms；L4 186.1/199.0 ms；L6 127.0/128.4 ms；L5 按设计未知；模拟目录样本 69.9 ms（提交至唤醒拒绝）。仅为受控演练观察值。

至此 RD2-01–RD2-47 在最终集成树全部通过；RD2-48 的独立评审、共享检查与 CI 在该树待完成。该结果仍是受控参考环境的联合验收，不代表真实企业生产符合性。

### 独立基线回归记录

独立 PostgreSQL 16 实例已迁移至 `009_evaluation_envelope`。既有回归通过矩阵中的次数来自分组命令，`test_runner_managed_skill_gateway.py` 的容器专项单列。

| 命令范围 | 通过 | 跳过 | 退出码 |
| --- | ---: | ---: | ---: |
| Principal 状态与 IdP 映射 | 17 | 0 | 0 |
| SCIM enrollment、freshness、restrictions | 5 | 0 | 0 |
| 企业身份 PostgreSQL | 17 | 0 | 0 |
| M3-T2 唤醒与 TaskControl | 44 | 0 | 0 |
| 任务动作权限与派发证据 | 32 | 0 | 0 |
| Kill Switch admission、cross-surface、state | 41 | 0 | 0 |
| Managed 行为授权与 TCP 结果流撤权 | 45 | 0 | 0 |
| S04/S05/S06 原 PostgreSQL 基线 | 6 | 0 | 0 |
| Kill Switch PostgreSQL | 7 | 0 | 0 |
| M2-T3 权限链 PostgreSQL | 6 | 0 | 0 |
| Gateway Connector | 25 | 0 | 0 |
| SC05 Managed wake 与 S06 MCP/REST | 13 | 0 | 0 |
| 分层边界 | 25 | 0 | 0 |
| Managed lease PostgreSQL，以 asyncpg 复跑 | 1 | 0 | 0 |

`python scripts/dev.py check all`、`python scripts/dev.py hooks check`、`python scripts/dev.py doctor`、新增脚本 Ruff lint/format/mypy 与 `git diff --check origin/main` 均返回 0。首轮现场诊断包含 schema 名大小写与审批调用 ID 口径，已修复专项测试。一次并行负载下的探测子进程超时后，改用可取消、可回收子进程并记录部分观测。

### 专项实测

独立工具 `all` 返回 0，运行 `20261229T113235Z-a4e11f6088a3` 的 Git Tree 为 `30542348101738519d9fc89e9acc9a13b917f697`。86 项通过，共 22 条时间线，其中 19 条传播观测和 3 条 S05 对账观测。

| 负载 | 可见性有效样本 | 平台提交 P50 ms | 提交至可见 P50 ms | 提交至唤醒拒绝 P50/P95 ms | 提交至派发拒绝 P95/P99 ms | 唤醒超时/未知 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| L1 | 4 | 13.1 | 32.3 | 153.0 / 270.8 | 280.9 / 280.9 | 0 / 0 |
| L2 | 3 | 24.5 | 12.3 | 169.1 / 189.8 | 312.1 / 312.1 | 0 / 0 |
| L3 | 3 | 19.4 | 22.9 | 159.6 / 201.5 | 236.9 / 236.9 | 0 / 0 |
| L4 | 3 | 9.4 | 85.5 | 224.8 / 256.7 | 310.4 / 310.4 | 0 / 0 |
| L5 | 0 | 11.3 | 未知 | 未知 / 未知 | 未知 / 未知 | 0 / 3 |
| L6 | 3 | 10.6 | 17.0 | 168.5 / 362.3 | 352.6 / 352.6 | 0 / 0 |

模拟目录的单个 SCIM 样本记录了 8.8 ms 目录投递、156.9 ms 生效至唤醒拒绝、185.1 ms 生效至派发拒绝。其他样本的目录生效时间为未知。各组的尾部数字受本轮样本数量限制，仅作为观察值。

三类主体的 S05 样本实测 6 次 Dispatcher 启动、3 次审批检查、3 次已提交审批消费、3 次实际派发、3 次 HTTP 接收和 3 次独立业务提交。重复派发、重复副作用及已确认撤权后的未授权派发均为 0。三条原动作均保留待对账状态，旧 fencing 的回执被拒绝。S06 独立竞态重复十轮，20 个进程参与，审批消费和确定性业务替身调用均为 10 次。

### 受管 Runner 基线阻塞

`python scripts/dev.py test tests/scenarios/test_runner_managed_skill_gateway.py -q -rs --tb=short` 首次未配置隔离镜像，13 项通过、19 项跳过。挂载隔离镜像后复跑，13 项通过、19 项失败，退出码 1。Windows 和 WSL 均复现签名 Skill 启动后任务停留在 `queued`。只读观测确认 `POST /managed/host/attempts` 返回 HTTP 422 和 `principal_unverified`，用例在进入 `waiting_approval` 之前失败。

既有 `_seed_agent` 夹具建立 Principal 记录但未写入 `sponsor_bound_at`，实时授权按照已合入的 M3-T3 语义将该绑定标为未确认。恢复条件是由该回归的所有者建立可信的 Sponsor 绑定，再复跑受管 Runner 镜像专项。相关生产入口和既有夹具超出本任务的文件边界。PR #479 已包含夹具修正（`test_runner_managed_skill_gateway.py` 调用 `replace_sponsor`），本轮在当前树以同树隔离镜像复验的结果见下文。

### 第一轮修复实测记录

本节记录本轮在任务基线 `c0e2955ca72d2b0e0d9dadd287b816f4980f2010` 上的实际执行结果。PostgreSQL、Docker、MinIO 均为本任务独立创建的回环实例：`postgres:16-alpine` 容器 `heca51-pg`（回环端口，库名 `hecate_m3_t5b2_step6`、`hecate_m3_t3_identity`、`hecate_m3_t5b1_quota`，后两者以 `alembic upgrade head` 迁移至 `010_quota_settlement_target`）；参考镜像 `hecate-reference:heca51-base` 与带开发依赖的 `hecate-reference:heca51-test`、受管 Runner 镜像 `hecate-runner-isolated:heca51` 均由本树构建。

| 检查 | 通过 | 失败 | 跳过/预期失败 | 退出码 |
| --- | ---: | ---: | ---: | ---: |
| 对账、证据、时间线与验收组件（`smoke` 目标） | 70 | 0 | 0 | 0 |
| 命令行契约 `test_m3_t5b2_cli.py`（无外部环境 `unverified`、部分环境 `incomplete`、独立模式、参数校验） | 5 | 0 | 0 | 0 |
| 撤权专项 `test_m3_t5b2_postgres.py`（L1–L6 × 三主体 + SCIM、S05、S06、定时唤醒、Child 回流） | 27 | 0 | 0 | 0 |
| 企业身份与 M3-T2 基线（Principal、SCIM、身份 PostgreSQL、唤醒授权、`test_m3_t2_postgres.py`） | 52 | 0 | 0 | 0 |
| Agent C 预算回归（配额并发、迟到结算、噪声邻居、连接池恢复、发布竞争、账本单元、S02 计量；#481 合入后含新增迟到结算回归） | 84 | 0 | 0 | 0 |
| JD01 参考部署内运行演练工具 | 1 | 0 | 0 | 0 |
| JD02–JD08、JD30 真实备份恢复 | 1 | 0 | 0 | 0 |
| JD10 REST 生成、撤权后 Chat 重判 | 1 | 0 | 0 | 0 |
| JD29 双租户同相关键隔离 | 1 | 0 | 0 | 0 |
| 独立模式 `identity` / `wake` | 29 / 40 | 0 | 0 | 0 / 0 |

P1-02 修复前在基线直接调用 `reconcile()` 复现：检查 2、消费 2、启动 1、派发 1、请求 1、提交 1、账本 `succeeded`、回执 `success` 得到 `matched`；账本与回执均 `not_executed`、派发 0、请求 1、提交 0 得到 `matched`；消费 1、检查 0 得到 `matched`。修复后分别得到 `duplicate_approval_consumption`、`evidence_conflict`（`zero_dispatch_with_requests`）和 `evidence_conflict`（`consumptions_exceed_checks`）。

S05 消费证据改为同事务审计后，三类主体各自回读到恰好一条已提交消费，其规范化调用键与下游派发标识不同；`reconcile()` 结论保持 `pending_reconciliation`，启动 2、派发 1、请求 1、提交 1。JD26 四个参数均得到一次性消费 1、派发 1、请求 1、提交 1，重复派发、重复副作用与撤权后派发均为 0；`directory` 参数下任务保守暂挂为 `queued`，Dispatcher 启动保持 1。

#### 集成运行记录

全部环境组配置齐全后执行 `python -m scripts.m3_t5b2.run integrated --rounds 1 --deadline 3600`，Docker 29.10.1、Python 3.12.16、PostgreSQL 16，参考镜像与 Runner 镜像均由本树构建。每次运行使用独立目录，报告含 `joint-acceptance.json`、`joint-acceptance.md` 与逐组 `verdict.json`。同一任务共执行六次，如实并列：

| 运行编号 | 提交 / Git Tree | 通过 / 预期失败 / 失败 | 矩阵 | 结论与原因 |
| --- | --- | --- | --- | --- |
| `20261231T005014Z-fa7b9ee49590` | `dbbfc6e8` / `ce2522ae` | 266 / 1 / 4 | JD12、JD15、JD17–JD20、JD22、JD24、JD31 误报缺项；JD32 失败 | `incomplete`：矩阵用例键大小写与参数写错、插件把自行重定向证据环境的用例结果写入其临时目录（已修复）；`runner` 组在参考部署之后 4 项失败 |
| `20261231T020029Z-7d58d3b35975` | `0ca62a40` / `2b564062` | 270 / 1 / 1 | JD01 失败；JD31 缺项 | `incomplete`：容器内 `smoke` 含新的收集守卫，而参考镜像不含 `hecate_runner` 无法导入场景夹具（已改为宿主检查）；结果行冻结未生效（已修复） |
| `20261231T025049Z-2602ad14e985` | `34e6eb35` / `6d06dc95` | 274 / 1 / 0 | JD31 `no_evidence`，其余 31 项通过 | `incomplete`：JD31 用例未把自身断言证据写入会话目录（已修复） |
| `20261231T033932Z-462b0aff10fb` | `00cf36d2` / `0e221611` | 273 / 1 / 1 | JD01–JD31 通过；JD32 失败 | `incomplete`：`expected_failure_pending`（严格 xfail 等待 Agent C）与 `runner` 组 `test_signed_managed_runner_executes_frozen_skill_once[pre_dispatch]` 间歇失败 |
| `20261231T050501Z-75274bb425e3` | `563099cf` / `724af92b`（Agent C 合入后 rebase） | 309 / 0 / 2 | JD01–JD31 通过；JD32 失败 | `incomplete`：仅 `runner` 组 `[takeover_final_release]`、`[schema_and_takeover]` 超时 |
| `20261231T064706Z-306e2de7c388` | `dc176105` / `0c6ba193`（评审返工后） | 311 / 0 / 0 | JD01–JD32 全部通过 | `passed`，退出码 0，`reasons` 为空 |

前四次运行在 Agent C 合入前的基线上执行；Agent C 的 #481 合入后，本分支 rebase 到 `1fed1f8d`，两个测试库升级至 `011_quota_reservation_open_scope`，三个镜像由 rebase 后的树重建，Agent C 新增的迟到结算回归纳入 `tooling`、`quota` 组与 JD32，严格 xfail 改为按最终语义的正向核对，再执行第五次运行。首轮评审退回后，修复了 `integrated` 无外部环境分支不可达与 CLI 用例自相矛盾、一次性审批零违规计数被记为未知、负数 successor 计数与逐组耗时口径，并把 `runner` 组移到外部组最前、宿主安静时执行，再执行第六次运行。

最终运行 `20261231T064706Z-306e2de7c388` 在干净的 `dc176105` 上执行，总耗时约 35 分钟，逐组结果：

| 组 | 通过 | 失败 | 退出码 | 用时 s |
| --- | ---: | ---: | ---: | ---: |
| `tooling` | 147 | 0 | 0 | 181 |
| `runner` | 32 | 0 | 0 | 586 |
| `identity` | 29 | 0 | 0 | 17 |
| `quota` | 30 | 0 | 0 | 197 |
| `step6` | 66 | 0 | 0 | 648 |
| `reference-a` | 12 | 0 | 0 | 90 |
| `reference-b` | 1 | 0 | 0 | 188 |
| `reference-c` | 1 | 0 | 0 | 103 |
| `reference-d` | 2 | 0 | 0 | 115 |

核心统计（19 条对账观测，全部为真实样本，合成样本 0）：审批检查 19、已提交审批消费 19、Dispatcher 启动 36、实际业务派发 19、下游请求 19、下游业务提交 19，重复派发 0、重复副作用 0、已确认撤权后未授权派发 0、传播期间派发 0、重复审批消费 0、未授权审批派发 0；唯一结论为 `pending_reconciliation`（19）；`unknown_hold` 与 `pending_reconciliation` 在 JD23 中各保留 1 条，迟到 UNKNOWN 使清洁释放的预留撤回释放并恢复占用。所有计数 `unknown_samples` 为 0：已观测的零违规按 0 计入，不再混入未知样本。联合证据逐编号计数：JD25/26/27 各 4、JD22 2、JD23 2、JD24 3、JD28 3，其余各 1。

最终运行一轮的撤权时延（每组 3 个主体样本，L1 另含 1 个 SCIM 样本）：

| 负载 | 可见性有效样本 | 平台提交 P50 ms | 提交至可见 P50 ms | 提交至唤醒拒绝 P50/P95 ms | 提交至派发拒绝 P95/P99 ms | 超时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| L1 | 4 | 8.1 | 33.3 | 143.0 / 179.2 | 184.2 / 184.2 | 0 |
| L2 | 3 | 41.7 | 11.8 | 169.1 / 176.2 | 194.5 / 194.5 | 0 |
| L3 | 3 | 36.6 | 20.9 | 170.1 / 189.8 | 199.4 / 199.4 | 0 |
| L4 | 3 | 8.7 | 83.2 | 198.7 / 221.1 | 237.8 / 237.8 | 0 |
| L5 | 0 | 8.7 | 未知 | 未知 / 未知 | 未知 / 未知 | 0 |
| L6 | 3 | 8.1 | 25.4 | 143.1 / 150.7 | 172.8 / 172.8 | 0 |

L5 的拒绝传播按设计记为未知。模拟目录样本记录 6.8 ms 目录投递、184.6 ms 生效至唤醒拒绝、198.6 ms 生效至派发拒绝。尾部分位受样本数量限制，仅作为受控演练观察值，不构成企业撤权 SLA。

受管 Runner 回归（D98）：PR #479 的夹具修正已消除 `principal_unverified` 阻塞。该文件对 Docker 宿主负载敏感：Agent C 合入前的树上单独运行两次均 32 项通过（12 分 45 秒），集成序列中四次运行分别失败 4、0、0、1 项；rebase 后的树 `563099cf` 上单独运行一次 27 项通过、5 项失败（紧接集成运行之后启动，Docker 仍在回收 Compose 项目），随后主机安静时再次单独运行 32 项全部通过（10 分 04 秒），集成序列中失败 2 项。失败参数各不相同且多为超时（`none`/`restart`/`schema_and_takeover`/`shrink`、`pre_dispatch`、`takeover_final_release`），每次单独复跑均通过，#481 未改变该结论。返工把 `runner` 组移到外部组最前后，最终运行在集成序列中 32 项全部通过（586 秒）。该文件与 `docker/runner-isolated.Dockerfile` 属只读范围，本轮未修改其语义，也未放宽判定；上述负载敏感历史记录保留，供其所有者在目标环境复核。

### Agent C 预算联合验证

| 模型预算状态 | 业务动作状态 | 验证入口 | 结果 |
| --- | --- | --- | --- |
| 已实际结算 | `succeeded`（JD26 原始写入成功） | JD21、JD24：`reservation_state` 结算为 `actual`、用量 5，重放结算 `IDEMPOTENT_CONFIRMED` | 通过 |
| 已实际结算 | `pending_reconciliation` | JD26：预算已结算而原始动作保留待对账，两类事实分别读取 | 通过 |
| `unknown_hold` | `pending_reconciliation` | JD23：模型调用中断后预算 `unknown_hold`，业务动作待对账，迟到实际用量以 `SETTLED` 解除占用且不触碰业务结论 | 通过 |
| 未执行模型调用 | 未派发业务动作 | JD22：已撤销 Principal 的新任务在提交时被拒，Sponsor 撤销后的新任务派发被拒，预留与用量不变 | 通过 |
| 已发生模型消费 | 后续身份撤权 | JD21：撤权前后及接管后预留键、结算状态与用量一致 | 通过 |
| 清洁释放 | 迟到 UNKNOWN | `test_late_unknown_after_clean_release_restores_the_hold`：释放被撤回、占用恢复，`released` 与 `unknown_hold` 不同时为真（#481 语义） | 通过 |
| ACTUAL | `pending_reconciliation`（真实 Skill 链写入，回执丢失） | 链：预算按实际模型调用结算为 `actual`，原动作保留待对账，两类事实分别读取 | 通过（预验收） |
| 原调用已释放 | 迟到 UNKNOWN | `test_m3_t5b2_joint_budget_attempts.py[late_unknown_after_release]`：释放被撤回、占用恢复，原业务动作保持待对账（#483 最终语义） | 通过 |
| 同键重开 | 旧 ACTUAL 到达 | `[old_actual_after_reopen]`：未绑定报告被拒绝（`CONFLICT`），绑定 `reservation_id` 的旧 ACTUAL 只结算原尝试，重开尝试保持未结算，业务动作待对账 | 通过 |
| 当前尝试已结算 | 旧回执重复到达 | `[duplicate_old_receipt_after_settlement]`：重复回执 `IDEMPOTENT_CONFIRMED`，用量不变，业务动作待对账 | 通过 |

P1-04（#483）合入后本分支 rebase 到 `2ef3fc4960b6db85ea07a84f971cfaeb46b73a3e`：公共预算接口兼容（`reserve`/`release`/`hold_for_reconciliation`/`settle`/`remaining`/`usage_for`/`reservation_state`/`locked_scope` 均保留，`UsageRecord` 新增可选 `reservation_id`，`release`/`hold_for_reconciliation`/`usage_for`/`reservation_state` 新增可选 `reservation_id`，另有只读 `attempt_states`），无新增迁移。`tests/scenarios/test_m3_t5b2_joint_budget_attempts.py` 以生产 `QuotaBudgetLedger` 核对上表后三行，每个用例同时经正式提交与 Durable Action Ledger 登记并 claim 一个真实业务动作，全程保持 `pending_reconciliation` 且管理员投影可读。

关联标识经真实绑定关联：租户、工作区、Principal、Sponsor、Initiator、Task、原始 Run、动作、审批、`invocation_key`（`model-` 前缀的预算键与 `tool:` 前缀的治理调用键不同）以及下游派发标识；报告仅使用本轮局部别名。

独立模式实测：`smoke` 65 通过、`identity` 29 通过、`wake` 40 通过（在任务基线树 `50ec0933` 上执行）。Agent C 合入前在 `0e221611` 上：`approval-race --rounds 10` 运行 `20261231T042150Z-d832bb5a73db` 十轮各 3 项通过，20 个进程参与、审批消费 10、业务调用 10，检查计数与下游计数按设计保留未知；`crash-recovery` 3 通过；`reconciliation` 46 通过；`tenant-isolation` 4 通过；`latency --rounds 3 --concurrency 4 --probe-interval 0.025` 运行 `20261231T042830Z-30348a27be8c` 三轮各 19 项通过、57 个时间线样本；`all` 运行 `20261231T043636Z-27843bbdbf2c` 148 项通过、22 个时间线样本，3 条 S05 对账观测全部 `pending_reconciliation`。以上退出码均为 0；后五个模式执行期间文档文件处于编辑状态，代码树与 `0e221611` 一致。

生产联验需要具名租户、已授权的真实 IdP/SCIM、业务下游提供的稳定事件键和独立提交审计、具备读取权限的操作员以及各主机时钟偏差证据。适配生产读取时应从正式平台入口获取授权事实和原动作绑定，使用业务侧可独立读取的流水快照，将来源缺失保留为未知。生产传播分布和 SLA 由具名租户联验确定。

### 生产验收遗留事项（M3-T5c）

- 真实企业 IdP / SCIM：本轮目录为受控模拟来源，仅 SCIM 路由、会话和持久化真实执行。
- 真实目标部署：参考部署为 Compose 受控环境，不代表目标 Kubernetes 或多主机部署。
- 真实企业下游：参考 HTTP 下游仅独立记录请求与提交，未对接真实业务系统。
- 真实业务模型调用：模型为受控替身，预算预留与结算经生产账本，但用量为固定样本。
- 真实 Skill 执行环境：JD25–JD28 的冻结 Skill 为指令型 Skill，经平台 Controller 运行时与 `load_skill` 真实加载，模型调用在平台进程内经生产预算门；需要可执行包或隔离运行时的 Skill 由既有受控 Sandbox 与 Runner 机制承担，本轮仅以 `test_runner_managed_skill_gateway.py` 回归其签名与一次性执行，未与撤权接管链联合。
- 真实业务下游：JD25–JD28 的参考下游在 TCP loopback 上独立记录请求与业务提交，未对接真实业务系统。
- 目标 PostgreSQL TLS 与 RLS：本轮为回环明文连接。
- 目标 S3 对象存储：本轮使用真实 MinIO 容器，未验证目标 S3 的策略与加密。
- 生产流量与撤权 SLA：L1–L6 为受控负载，样本量不足以声明企业 SLA。
- M3-T5c 后续验证条件：在目标部署环境复核受管 Runner 回归的负载敏感超时，并以真实企业 IdP、下游与模型适配本演练的采集入口。
