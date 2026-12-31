# M3-T5b-1 多租户配额与并发治理

## 实施范围和调用链

仓库 `xueyufish/hecate`，目标分支 `main`，首轮实现提交
`c1c98537f23aaf8124b03f76428a3775f22ea3d8`，任务分支
`feat/heca-48-m3-t5b1-quota-concurrency`。初始基线
`1e8a2e7395910d4231a9dc7185746c2eed2a7a8b`，Git Tree
`510ca11e42648947b46aa73b0eab50f92cc2cc43`。当前集成基线为
`origin/main` 的 `6e4f878b8d3aec805e5e39a9efaee87f09070c64`，C42 实现提交为
`463ab961ddaa85effd7b3c12a0f9922ae390ca80`。环境为 Windows、
Python 3.12 和本机隔离 PostgreSQL 16.16。数据来自合成租户和模型替身。

| 入口 | 权威数据和计量 | 事务与锁 | 失败语义及验证范围 |
| --- | --- | --- | --- |
| `/api/quotas`、`QuotaService`、企业预算利用率 | `quotas`、`quota_usage`。服务接受 requests、tokens 和 cost，以及 workspace、api_key、org 和 agent | 服务复用调用方会话。配额配置、计量、会建行的读取和重置先取工作区锁 | HTTP、配置回滚、Agent 作用域、软告警、三种窗口和并发写入实测 |
| `PlatformGovernance → BudgetGate → QuotaBudgetLedger` | `quota_reservations` 和同一 `quota_usage`。默认生产入口按 workspace/monthly/cost 限制，模型 token 通过 `MODEL_TOKEN_UNIT_SCALE` 转换 | 有 session factory 时独立事务。先取工作区 advisory lock，再取原作用域 advisory lock，最后按 ID 锁匹配的定义行 | 受保护模型调用在存储不可确认时拒绝。实测独立进程抢额、失败回滚、未知占用、重复结算和生产装配 |
| `RuntimePort → QuotaService.record_usage` | 配额兼容工厂注册后记录 workspace 和 agent 月度 cost | 沿用调用方事务。预算门禁接管时跳过兼容记录 | 显式注册真实工厂时，实测关闭门禁的兼容写入及开启门禁后的单次计费。当前启动装配未注册该工厂 |
| Child Run / Workflow | 父任务切片使用持久化执行事实，工作区预留和用量由账本维护 | 现有事务、收据和恢复边界 | 验证额度竞争、父子限额、恢复及既有授权回归 |
| 发布证据 | PostgreSQL 上的 `evaluation_items` 表和持久化发布收据 | 实时快照、命名版本漂移检查持有表级 SHARE 锁，直到事务结束 | `AgentVersionService.publish_version` 实测读写等待与恢复。无漂移检查的冻结版本对照通过 |

HTTP 模型声明的四种作用域和三种资源类型适用于管理。已有生产装配主要执行
workspace 月度模型预算。依赖兼容工厂的路径以实际注册为前提。独立预算事实、
动作账本、授权、审批与业务副作用对账各自沿用其持久化来源。

## 确认修复的问题

| 严重度 | 修复前证据 | 修复后 |
| --- | --- | --- |
| P2 | `GET /api/quotas/usage` 返回 422 `uuid_parsing` | 静态用量路由优先匹配。用量、余额、过滤、UUID 详情和租户查询通过真实 HTTP 路由 |
| P1 | 配额定义按 ID 读取时缺少所属工作区条件 | 按工作区限定读取、更新、删除与重置的定义 |
| P2 | 配额更新成功提交后，序列化 `updated_at` 触发 `MissingGreenlet` | 显式读取数据库更新后的时间戳 |
| P1 | PostgreSQL 并发首写得到 `[1, 1]`，已有用量行三次消费只累计 `[2]` | 两个进程分别得到 `[2]` 和 `[3]`。软阈值首次跨越产生一条活动告警 |
| P1 | 账本读余额与兼容写入并发得到 `[1, 0]`，账本读取余额 100 | 串行读取后只有 `[1]`，余额 99。纯余额读取不创建用量行 |
| P2 | 精确申请最后 0.1 时，Float 减法余额为 `0.09999999999999998`，导致合法申请被拒 | 两个申请值 ULP 内视为舍入差，余额归零后仍拒绝正数；重复申请无定义额度时返回无限余额 |
| P2 | 进程缓存持有会话绑定的可变 ORM 对象，回滚或其他进程更新后仍有旧定义引用 | 读数据库事务中的定义；回滚后重新读取。取消原进程级 TTL 查询优化 |
| P2 | 兼容服务滚动分钟首行的结束时间就是创建时刻，下一次读写立即错过 | 与现有账本统一为 UTC 分钟窗口；日度、月度和历史记录测试覆盖边界 |

配额与账本读取使用同一活跃用量查询。有效周期先按锁序确定，再读提交状态。
在 SQLite 上保留写事务串行化，用于仓库现有单元夹具。同一周期已存在多个有效
用量行时，读取会报冲突。历史数据可能包含重复计量或并发丢失，清理需要先对账。

## 运行方法

在独立 PostgreSQL 数据库完成 `python -m alembic upgrade head`。使用
`HECATE_M3_T5B1_POSTGRES_URL` 传入该库的连接参数。CLI 接受环回地址，
拒绝默认系统库。发布压测创建仅本轮使用的临时 schema，使用平台 ORM
生成测试表。既有发布证据回归另走已迁移的数据库。

```powershell
python -m scripts.m3_t5b1 all --processes 2 --concurrency 2 --seconds 2 --warmup 0.2 --tenants 2 --quota-units 20 --window monthly --seed 48 --prefix heca48 --budget-rounds 10 --pool-rounds 3 --json acceptance.json --markdown acceptance.md
python -m scripts.m3_t5b1 quota-contention --processes 2 --concurrency 1 --seconds 2
```

可单独运行 `smoke`、`quota-contention`、`budget-contention`、
`noisy-neighbor`、`pool-recovery` 和 `publication-contention`。
预热只使用连接探针。负载报告聚合已完成请求，连接等待在获取可用连接时计时，
数据库锁采样来自 `pg_stat_activity`。正确性用例通过 `pg_blocking_pids`
等待指定阻塞边，事务提交后用独立会话读取。所有耗时使用单调时钟。结果文件
只含合成租户聚合量、执行配置、提交身份及第一类失败。性能样本对应本地数据库
和短运行窗口，仅用于相同配置下比较。

## C42 跨期修正和迁移

集成基线为 `6e4f878b8d3aec805e5e39a9efaee87f09070c64`，包含 HECA-46
参考部署、HECA-47 S02 隔离及撤权演练。迁移前的实现基点为
`2687a5cc0fa5c1efe475aeed5b8a768c47c3e1e0`。

修复前，月末估计量 4、次月已有用量 7 时，次月修正为 2 后实得
`[4, 5]`。同一周期管理重置后新增 7，再修正重置前的调用也返回
`revised`。修复后，独立事务读到 `[2, 7]`，再次跨期上调只更新
原已入账行。重置对应的变更返回 `conflict`，新增 7 保留。真实
PostgreSQL 进程用例观察到了等待边，再验证两种重置顺序、回滚及精确重放。

- `010_quota_settlement_target` 以 `009_evaluation_envelope` 为父版本。
  两个字段均可空。首次入账在工作区及作用域锁内写用量、原行 ID 和结算事实。
  精确金额及状态重放保留原凭证。变更通过原用量行及配额定义验证归属、窗口和
  可修正余额，更新差额和账本时共用同一事务。
- 明确无配额的结算只变更账本事实。已知零用量在有效配额上也会绑定实际目标。
  未知占用保持开放，直到收到可结算用量。重置保留原关联并标记已失效的结算，
  使后续变更进入待对账。
- 升级将既有结算保留为空关联。使用已授权的 PostgreSQL 连接和工作区 ID
  生成只读 JSON Lines 清单，输出随机行 ID 的 SHA-256 指纹及原因。
  只有经核验的原始凭证能证明调用、租户、目标行、已计金额和重置边界时才可
  按单独审批的流程补关联。历史错账需要独立对账，补关系本身只校准归属。
  目前无可用于自动回填该关联的可信历史来源。

```powershell
python -m scripts.m3_t5b1.settlement_reconciliation --workspace-id $workspaceId
python -m alembic heads
python -m alembic upgrade head
python scripts/dev.py test tests/test_migrations/test_upgrade_drift.py -q -rs --tb=short
python scripts/dev.py test tests/test_ops/test_m3_t5b1_settlement_target.py tests/scenarios/test_m3_t5b1_settlement_postgres.py -q -rs --tb=short
```

### 参考部署升级与恢复

用 009 镜像启动独立源项目，用真实配额服务造两租户样本，包含已结算、
开放及未知占用。以公开 `scripts/m3_t5a_recovery.py --work-dir $freshDir
--source-project $sourceProject --source-env $sourceEnv --image $matchingImage --release`
做同版本隔离恢复。先备份 009，再停止源派发并将受控源库升级至 010。
在 010 新增带原行关联的跨期结算，另做 010 同版本备份与恢复。
两轮校验均在应用保护和放行入口完成。真实生产执行前还要隔离旧 Worker，
保管升级前备份并记录源镜像。回退通过旧镜像和升级前备份恢复至新的隔离目标。
升级后已有新结算时先保全并对账增量，优先前向修复。降级往返只在无新增
结算的隔离样本运行。

两轮都比对了配额定义、用量和预留。009 恢复记录为 2 个定义、2 条用量、
3 条预留，010 为 2 个定义、4 条用量、4 条预留。恢复后两租户归属一致，
未知占用不可普通释放，已结算调用可精确重放。010 恢复后跨期修正提交读到
`[2, 7]`。在恢复库进行两轮独立进程预算竞争及三轮小连接池耗尽恢复，
观察到 3 次预期池超时，19 次 checkout 与 19 次 checkin 配对。

| 参考部署短时对照 | 请求 | 合法额度拒绝 | 聚合 P95（毫秒） |
| --- | ---: | ---: | ---: |
| 独跑 | 58 | 0 | 31.866 |
| 竞争 | 196 | 93 | 33.672 |
| 恢复 | 67 | 0 | 22.094 |

负载采用生产镜像中的预算与配额服务和恢复后的 PostgreSQL。竞争进程经同库
独立连接，结果按各租户提交用量核对。表格仅描述本地短样本。

## 后续验证和已知边界

- **原始调用键。** 开放预留的唯一索引自 `011_quota_reservation_open_scope` 起按
  `(scope_id, invocation_key)` 限定：两个工作区可以同时持有同一个原始键，各自读回、
  释放和结算互不影响；同一工作区内跨窗口、跨资源类型的同键开放预留仍被拒绝。
  生产调用键仍由模型调用 UUID 或包含任务 ID 的 Child 和 Workflow 键生成，键的格式
  和解析方式没有变化。降级到 010 前必须先释放或结算跨租户同键的开放行，否则迁移
  明确拒绝，不会在重建全局索引时以 `23505` 失败。
- **生产兼容计量。** 当前生产装配没有调用 `set_quota_service_factory`。
  兼容路径的数据库测试覆盖显式注册场景。若关闭门禁后仍须默认计量，需要由
  装配负责人认可注册位置、重复计费约束和受影响入口回归。
- **真实生产。** 参考镜像的备份恢复及连接池实测使用合成数据。真实业务消费、
  上游接口及生产恢复后的对账在 M3-T5c 核验。
- **性能后续。** 负载期间按工作区串行化反映正确性成本。后续可测量不同作用域
  并行的收益并检验锁顺序。发布事务跨租户等待的优化需要单独保留证据一致性。

## 首轮本地 PostgreSQL 实测

负载的单进程单并发为 `smoke`（60 请求）。
同租户写入另跑两进程总并发 2 和 4，分别提交 142 和
167 次，每个活动周期均为单行，实际用量与提交次数相同。
四并发的混合预算负载完成 10 轮最后一份额度竞争和重复结算，
每轮观察到拒绝竞争请求、保留未知占用、重复结算只计 1、邻居仍为 0。

| 指标 | 正常租户独跑 | 多租户竞争 | 池耗尽的直接请求 | 高负载结束后 |
| --- | ---: | ---: | ---: | ---: |
| 实际并发度 | 1 | 4 | 1 个持有连接 + 1 个等待 | 1 |
| 正常租户请求数 | 72 | 72 | 3 | 55 |
| 正常租户成功率 | 100% | 100% | 0%（故障探针） | 100% |
| 正常租户额度拒绝 | 0 | 0 | 0 | 0 |
| 正常租户非预期错误率 | 0% | 0% | 0%（预期连接超时） | 0% |
| 正常租户吞吐（请求/秒） | 30.79 | 29.70 | — | 23.49 |
| 正常租户 P50 / P95 / P99（毫秒） | 28.54 / 39.07 / 87.33 | 27.86 / 41.75 / 126.17 | 161.75 / 163.59 / 163.59 | 34.02 / 58.35 / 96.51 |
| 连接获取等待 P95（毫秒） | 0.23 | 0.24 | 163.59 | 0.29 |
| 进程连接峰值 | 1 | 4 | 1 | 1 |
| 数据库锁等待采样次数 | 0 | 109 | 见独立锁探针 | 0 |
| 已提交用量偏差 | 0 | 0 | 0 | 0 |
| 重复结算造成的额外消费 | 0 | 0 | 0 | 0 |

竞争阶段总请求 199，正常租户保留
96.5% 的独跑吞吐，高负载租户有
87 次合法额度拒绝。本地负载的异常、超时和
死锁均为 0。锁采样统计每次查询观察到的等待连接数量，采样间隔目标为 20 毫秒；
该值不等于独立锁等待次数。正常租户的恢复对照使用同一数据库和一条正常负载，
进程及本地连接池重新建立。

单连接池在 3 轮耗尽后，直接等待为 152.29–163.59
毫秒。取消持有者并回滚后，合法预留在 19.14–
22.10 毫秒内恢复。本轮 19 次
checkout 和 19 次 checkin 平衡。独立 PostgreSQL 行锁探针
在 103.44 毫秒后返回 SQLSTATE
`55P03`，与连接池超时和额度不足分开记录。
结束后使用独立连接核对，测试配额、用量、预留、告警、临时 schema 和其余
数据库连接均为 0。

### 发布共享锁 L1–L6

每组运行一次生产发布路径及四个样本写入。L1 为无发布对照。L2 为实时快照，
L3 为命名版本启用漂移检查，L4 为仅使用冻结版本，L5 为发布等待评分事务后提交，
L6 为等待评分事务后验证失败并回滚。不同租户和同租户的写入使用独立数据集。
表内时间单位为毫秒。

| 场景 | 发布服务 | 同租户新增 / 更新 | 跨租户新增 / 更新 | 跨租户观测等待下界 | 正常预算 | 释放后等待写入完成 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| L1 | — | 224.14 / 218.87 | 210.32 / 216.29 | 0.00–0.00 | 124.94 | 0.01 |
| L2 | 186.04 | 238.02 / 243.79 | 243.72 / 243.47 | 178.79–183.54 | 178.30 | 16.96 |
| L3 | 117.12 | 193.81 / 196.53 | 208.44 / 196.25 | 112.28–114.28 | 112.14 | 27.72 |
| L4 | 232.39 | 53.65 / 82.52 | 75.50 / 52.41 | 0.00–0.00 | 319.04 | 0.01 |
| L5 | 794.32 | 559.48 / 564.25 | 562.95 / 563.07 | 342.99–345.28 | 264.64 | 11.57 |
| L6 | 272.16 | 210.02 / 209.25 | 208.60 / 201.04 | 162.01–165.32 | 106.24 | 13.59 |

L2、L3、L5 和 L6 的四个写入都观察到发布为 PostgreSQL 阻塞者，L4 无表锁等待。
L5 提交后发布指针为 V2 且收据为一条，L6 回滚后指针仍为 V1 且无收据。
各组预算操作在发布事务结束前完成，提交用量 1。L1 包含冷连接建立，
比较样本数有限。测量区间反映受控锁和等待关系，不能推导生产吞吐门槛。

## 独立验收矩阵

单元和 HTTP 用例沿用仓库 SQLite 夹具。并发、生产装配存储、连接池和发布用例使用各自隔离的 PostgreSQL 会话。完整命令与退出码见下节。

| 编号 | 结果 | 测试节点或证据 |
| --- | --- | --- |
| C01 | 通过 | test_current_usage_route 创建并查询工作区定义。 |
| C02 | 通过 | test_current_usage_route 两个工作区的同名定义隔离。 |
| C03 | 通过 | test_current_usage_route 按资源和作用域过滤。 |
| C04 | 通过 | test_current_usage_route 更新、删除和重置。 |
| C05 | 通过 | 真实 HTTP 路由拒绝另一工作区的读取、更新、删除和重置。并发账本及恢复验证工作区用量隔离。 |
| C06 | 通过 | test_quota_service.py、HTTP 成本和 Agent token 用例覆盖既有模型及服务。 |
| C07 | 通过 | test_period_boundaries_use_separate_usage_rows 保持 Agent 的 scope_id 匹配。 |
| C08 | 通过 | test_quota_service.py 验证 hard_reject 与 soft_allow 服务契约。 |
| C09 | 通过 | test_quota_service.py 的停用和 test_current_usage_route 的删除。 |
| C10 | 通过 | test_rolled_back_definition_is_never_used、test_unlimited_retry_reports_unlimited_headroom。 |
| C11 | 通过 | test_current_usage_route 从 422 修复到 HTTP 200 并核对余额。 |
| C12 | 通过 | test_rolled_back_definition_is_never_used 与 HTTP 更新用例。 |
| C13 | 通过 | test_quota_transactions[first-write] 独立读到一个用量行。 |
| C14 | 通过 | test_quota_transactions[first-write] 两个进程实际阻塞并提交。 |
| C15 | 通过 | test_quota_transactions[increment] 三次累计等于 3。 |
| C16 | 通过 | quota-contention 核对两个进程提交的用量。 |
| C17 | 通过 | test_period_boundaries_use_separate_usage_rows[daily]。 |
| C18 | 通过 | test_period_boundaries_use_separate_usage_rows[monthly]。 |
| C19 | 通过 | test_period_boundaries_use_separate_usage_rows[rolling_minute]，按 UTC 分钟记账。 |
| C20 | 通过 | test_period_boundaries_use_separate_usage_rows 独立核对历史行。 |
| C21 | 通过 | test_quota_transactions[first-write] 首次跨软阈值。 |
| C22 | 通过 | test_quota_transactions[increment] 并发后仅一条活动告警。 |
| C23 | 通过 | test_quota_transactions[reset] 确定重置晚于提交写入。 |
| C24 | 通过 | test_quota_transactions[rollback] 独立会话只读到已提交的一次消费。 |
| C25 | 通过 | test_budget_reservations.py 和 test_last_reservation_and_repeated_settlement。 |
| C26 | 通过 | test_scaled_request_fits_exact_headroom；PG 争抢最后一份额度。 |
| C27 | 通过 | test_scaled_request_fits_exact_headroom 与 pool-recovery 的额度拒绝。 |
| C28 | 通过 | budget-contention 十轮跨进程争抢。 |
| C29 | 通过 | test_budget_reservations.py 的相同申请幂等用例。 |
| C30 | 通过 | test_scaled_request_fits_exact_headroom 的金额冲突。 |
| C31 | 通过 | test_open_reservation_counts_against_headroom。 |
| C32 | 通过 | test_last_reservation_and_repeated_settlement 两个工作区独立预留。 |
| C33 | 通过 | 双进程竞争无限额度定义并重放同一预留，既有无限余额语义保持一致。 |
| C34 | 通过 | test_scaled_request_fits_exact_headroom 明确验证已结算键不能重新预留。 |
| C35 | 通过 | test_scaled_request_fits_exact_headroom 和真实生产装配差额。 |
| C36 | 通过 | pool-recovery 在连接无法取得时验证 BudgetGate 拒绝，记录无预留。 |
| C37 | 通过 | test_settle_refunds_unused_reservation。 |
| C38 | 通过 | budget-contention 每轮按照预留金额结算一次。 |
| C39 | 通过 | test_scaled_request_fits_exact_headroom 保存超过预留的真实用量。 |
| C40 | 通过 | test_duplicate_settle_idempotent。 |
| C41 | 通过 | budget-contention 跨进程的重复结算返回 idempotent_confirmed。 |
| C42 | 通过 | 真实 PostgreSQL 跨月修正写回原用量行。010 恢复后读到旧月 2、独立新月用量 7。 |
| C43 | 通过 | test_runtime_counts_each_provider_call_once[production-budget] 产生未知占用。 |
| C44 | 通过 | budget-contention 十轮拒绝普通释放未知占用。 |
| C45 | 通过 | test_last_reservation_and_repeated_settlement 对未知状态补记实际用量。 |
| C46 | 通过 | test_clean_cancel_releases 和邻居清洁释放。 |
| C47 | 通过 | PostgreSQL 同键恢复事务、独立进程释放及结算按锁序提交，未知占用仅在实际结算后关闭。 |
| C48 | 通过 | test_failed_quota_settlement_does_not_consume_the_wait 及 PG 独立回滚验证。 |
| C49 | 通过 | test_runtime_counts_each_provider_call_once[production-budget] 使用生产装配与 PostgreSQL。 |
| C50 | 通过 | 真实 PostgreSQL 装配测试覆盖开门禁和显式注册兼容工厂的单次计费。默认启动仍以启用门禁为生产路径。 |
| C51 | 通过 | test_runtime_counts_each_provider_call_once[production-budget] 的 GovernedModelService 调用。 |
| C52 | 通过 | 两种 test_runtime_counts_each_provider_call_once 配置与真实流式用量。 |
| C53 | 通过 | test_runtime_port_finish_reason.py 覆盖提前关闭及取消；PostgreSQL 覆盖流中故障。 |
| C54 | 通过 | 流中故障持久化 unknown_hold，实际用量只含成功的调用。 |
| C55 | 通过 | PostgreSQL 测试通过真实 RuntimePort 执行初次推理和自动修正，各形成一条结算，重放不加量。 |
| C56 | 通过 | test_budget_slice_bounds_the_child_and_accumulates_on_the_parent 和实际双进程 Child Run 回归。 |
| C57 | 通过 | 父任务预算切片测试和 PostgreSQL Child Run 最终用量。 |
| C58 | 通过 | Child Run 恢复、重复回调和先提交后恢复的用量回归通过。SQL 重放只确认原结算。 |
| C59 | 通过 | Child Run 进程退出、PostgreSQL 独立进程重放及参考部署恢复均验证预算事实。 |
| C60 | 通过 | Kill Switch 与撤权回归通过。S02 撤权后实际模型调用数和 SQL 用量均无增量。 |
| C61 | 通过 | noisy-neighbor 的 baseline 可独立执行。 |
| C62 | 通过 | noisy-neighbor 的两个进程四并发实际竞争。 |
| C63 | 通过 | 竞争期间坏邻居出现额度拒绝，正常租户的用量独立匹配。 |
| C64 | 通过 | budget-contention 与竞争场景逐租户独立对账。 |
| C65 | 通过 | budget-contention 的十轮最后额度竞争。 |
| C66 | 通过 | noisy-neighbor 竞争期间正常租户继续取得进展。 |
| C67 | 通过 | noisy-neighbor 恢复组可继续服务；为新负载进程，验证数据库恢复。 |
| C68 | 通过 | test_quota_transactions[mixed-settlement]、账本读取及混合负载均对账一致。 |
| C69 | 通过 | 报告将配额拒绝、连接超时、锁超时和其他异常分别计数。 |
| C70 | 通过 | noisy-neighbor 的三阶段吞吐、延迟与数据库锁采样。 |
| C71 | 通过 | pool-recovery 池内请求成功。 |
| C72 | 通过 | 耗尽探针记录连接等待和实际 checkout。 |
| C73 | 通过 | 三轮连接获取超时有界终止。 |
| C74 | 通过 | 取消持有连接的协程后 checkout 归零。 |
| C75 | 通过 | 事务异常回滚与 55P03 锁超时后释放资源。 |
| C76 | 通过 | 耗尽轮次的 checkin 和 checkout 数一致。 |
| C77 | 通过 | 每轮恢复后重新预留，独立会话验证。 |
| C78 | 通过 | 区分 PoolTimeout、55P03 和正常额度不足。 |
| C79 | 通过 | L1 同、异租户新增和更新。 |
| C80 | 通过 | L2 实时快照发布，四个写入观察到发布阻塞。 |
| C81 | 通过 | L3 命名版本漂移检查，四个写入观察到发布阻塞。 |
| C82 | 通过 | L4 冻结命名版本关闭漂移检查，独立数据集写入继续。 |
| C83 | 通过 | L2、L3、L5、L6 的跨租户等待按实际阻塞边计时。 |
| C84 | 通过 | L5 等待解除后提交，写入继续，收据有一条。 |
| C85 | 通过 | L6 校验失败并回滚，写入继续，收据为零。 |
| C86 | 通过 | 每个 L 场景记录同库预算操作和连接获取时间。 |
| C87 | 通过 | 原 test_publish_evidence_postgres.py 全组回归。 |
| C88 | 通过 | 通过原生产发布服务并观察实际锁等待、提交和回滚。 |
| C89 | 通过 | 七种 CLI 模式复用，all 与独立 quota-contention 在隔离库执行。 |
| C90 | 通过 | tests/scenarios/test_m3_t5b1_* 的真实 PostgreSQL 验证。 |
| C91 | 通过 | 工程验证、短时压测、已确认缺项及生产待验分别记录。 |
| C92 | 通过 | 附报告使用合成/聚合数据，无连接串或原始业务内容。 |
| C93 | 通过 | 受控进程等待结束，临时资源回收，池 checkouts 等于 checkins。 |
| C94 | 通过 | 配额、预算、Child Run、发布、授权和治理回归记录见验证命令。 |
| C95 | 通过 | Ruff、格式、mypy、Git hooks 和差异检查。 |
| C96 | 待验 | 最终 Git Tree 的独立评审和 PR CI 属于后续工作流。 |

## 联合验收矩阵

| 编号 | 验收项目 | 复测结果 |
| --- | --- | --- |
| JC01 | 参考部署运行配额专项 | 通过 · 010 参考部署运行配额读写、跨月修正和负载探针。 |
| JC02 | 多租户配额备份 | 通过 · 009 和 010 分别通过公开备份恢复入口比对双租户配额三表。 |
| JC03 | 恢复预留、结算、未知占用 | 通过 · 恢复核对开放、已结算和未知占用。 |
| JC04 | 恢复后核对工作区归属 | 通过 · 恢复后比对工作区归属和原用量行，异租户不可读取开放预留。 |
| JC05 | 恢复后结算重放 | 通过 · 009 与 010 恢复后精确重放保持原用量。 |
| JC06 | 恢复后未知占用保留 | 通过 · 恢复后未知占用拒绝普通释放。 |
| JC07 | 保护期拒绝新模型调用 | 通过 · 参考恢复保护在放行前和重启后阻止 ASGI 启动。 |
| JC08 | 解除保护后重新预留 | 通过 · 放行后通过合法预算预留及独立连接核对。 |
| JC09 | 恢复后独立 Kill Switch | 通过 · 010 S02 恢复节点验证冻结保留、派发保护及副作用核验。 |
| JC10 | 恢复后的并发配额回归 | 通过 · 010 恢复库两轮进程预算竞争和多租户负载核对。 |
| JC11 | 参考部署连接池恢复 | 通过 · 010 恢复库三轮池耗尽和连接归还。 |
| JC12 | 参考部署性能对照 | 通过 · 参考部署三阶段聚合对照记录在本节上方。 |
| JC13 | Skill 模型调用计量 | 通过 · REST Worker 加载固定版本 Skill，两个 provider 调用各自关联开放预留、结算及同一已提交用量行；实际用量为 7 和 8 token。 |
| JC14 | 父子预算切片 | 通过 · 双进程 Child Run 配额竞争和父子切片回归。 |
| JC15 | 收窄 Child Run 授权 | 通过 · 收窄 Child Run 授权与父子预算上限在同一集成提交复验。 |
| JC16 | 跨入口共享产物不重复计费 | 通过 · PostgreSQL S02 跨 Chat 与 REST 复用同一产物，提交重放无增量，仅按实际模型调用形成账本行。 |
| JC17 | 分段调用独立计量 | 通过 · 同一产物经独立发布、授权读和受控写运行，分别增加 11、15 和 19 token。写入接收端仅收到获准字段。 |
| JC18 | 工具拒绝时保持真实计量 | 通过 · REST Worker 在 7 token 的真实调用后拒绝越权账户。读取拒绝结果的真实后续调用计 8 token；两次调用各入账一次，接收端和重派零新增。 |
| JC19 | Child Run 恢复及重复回调 | 通过 · Child Run 恢复、回调、结算回归及跨进程幂等通过。 |
| JC20 | 撤权前后的用量归属 | 通过 · PostgreSQL S02 撤权后 Chat 被拒，模型次数、使用量和既有结算保持一致。 |
| JC21 | 共同树核对多种持久化事实 | 通过 · 010 同一实现通过恢复账本和 S02 产物、Skill、Offload 核验。 |
| JC22 | 恢复接管后的动作及预算幂等 | 通过 · S02 恢复后实测动作及审批未重复消费，010 结算重放幂等。 |
| JC23 | 并发下授权、来源及预算隔离 | 通过 · 010 参考备份恢复后，两租户各持有一笔开放预留，同时验证预算竞争拒绝、同租户来源权限和跨租户隔离。恢复用量行分别只新增 5 和 7 token。 |
| JC24 | 最终集成树的共享回归 | 通过 · 当前集成代码运行预算、配额、Child Run、S02、恢复、PG、迁移和共享静态检查。 |

## 首轮验证命令和结果

```powershell
python scripts/dev.py test tests/test_services/test_quota_service.py tests/test_ops/test_budget_reservations.py tests/test_ops/test_m3_t5b1_quota_concurrency.py tests/test_ops/test_m3_t5b1_budget_concurrency.py tests/test_api/test_m3_t5b1_quota_api.py tests/test_core/test_model_budget.py tests/test_core/test_runtime_port_cost.py tests/test_api/test_budget_api.py tests/test_enterprise/test_budget_service.py tests/test_api/test_tenant_isolation.py tests/test_core/test_governance_repairs.py tests/test_core/test_runtime_port_finish_reason.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_agent_child_run.py tests/test_execution/test_task_control_service.py tests/test_execution/test_unified_entry_cross_surface.py tests/test_execution/test_task_authorization_enforcement.py tests/test_execution/test_kill_switch_cross_surface.py tests/test_execution/test_m3_t2_wake_authorization.py tests/test_layering_domain.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_quota_postgres.py tests/scenarios/test_m3_t5b1_noisy_neighbor.py tests/scenarios/test_m3_t5b1_pool_recovery.py tests/scenarios/test_m3_t5b1_publication_contention.py tests/test_execution/test_agent_child_postgres_matrix.py::test_concurrent_calls_cannot_overdraw_the_workspace_quota tests/test_execution/test_m3_t2_postgres.py tests/test_services/test_evaluation/test_publish_evidence_postgres.py -q -rs --tb=short
python scripts/dev.py check all
python -m ruff check scripts/m3_t5b1
python -m ruff format --check scripts/m3_t5b1
python -m mypy --follow-imports=silent scripts/m3_t5b1
python scripts/dev.py hooks check
git diff --check origin/main...HEAD
```

| 命令组 | 结果 |
| --- | --- |
| 配额、预算、API、RuntimePort 和治理 | 77 通过，退出 0 |
| Child Run、任务恢复、授权、Kill Switch 和分层 | 187 通过，退出 0。TaskControl 夹具产生 3 个未等待协程的既有警告 |
| PostgreSQL 专项与既有回归 | 31 通过，退出 0。包含 12 个新专项、双进程 Child Run 配额竞争、M3-T2 和既有发布回归 |
| 静态检查及 hooks | 共享 Ruff、格式、mypy 和 hooks 退出 0。专项脚本 Ruff、格式和 mypy 退出 0 |
| 性能场景 | all 及两进程总并发 2 对照均退出 0。10 轮预算竞争与 3 轮连接池恢复通过 |

M3-T2 的 schema 隔离夹具通过 URL `options` 传入 `search_path`，
使用独立库的 `postgresql+psycopg` URL。发布证据回归使用已迁移独立库的
`postgresql+asyncpg` URL。初次把 asyncpg URL 用于 M3-T2 得到六个
`options` 参数错误，切换驱动后复验。专项脚本 mypy 检查新增文件，复用的
发布测试帮助模块由现有测试套件验证。CLI 报告的 Git 元数据区分运行时 HEAD
与工作树。独立评审及最终 CI 以提交后的完整 Git Tree 为准。


## C42 集成树验证记录

| 检查 | 本轮结果 |
| --- | --- |
| 配额、鉴权、预算、API 与治理 | 90 通过。补充 HTTP 用例确认异租户的读取、更新、重置和删除均拒绝 |
| 隔离 PostgreSQL | 34 通过。补充组确认跨进程无配额预留及恢复、释放与结算竞争，库内修正、重放和回滚通过 |
| S02 产物计量和自动修正 | 2 个 PostgreSQL 集成用例通过。S02 共 4 次模型调用，对应 4 条结算，提交重放和撤权无额外用量；自动修正前后 2 次调用、22 token 对应 2 条结算 |
| 迁移 | 6 通过。唯一 head 为 010，空库升级、009 旧行升级、重复升级及隔离降级往返通过 |
| Child Run、恢复、S02、授权、Kill Switch、Skill、分层 | 241 通过，退出 0。记录 3 个协程和 11 个弃用警告 |
| 真实容器 | 009 与 010 参考部署同版恢复，010 S02 产物恢复场景通过 |
| 压测 | all 与两进程总并发 2 的对照均退出 0。兼容计量总并发 2/4 各提交 178/223 次，未见用量差 |
| 静态及差异检查 | Ruff、格式、mypy、专项脚本检查和 hooks 退出 0 |

010 独立短时负载的独跑、竞争和恢复阶段依次完成 52、146、65 次请求，
聚合 P95 分别为 60.913、128.387、57.637 毫秒。竞争有 60 次合法额度
拒绝；各租户实际用量与提交对账一致。上述本地结果与参考环境结果分别采集，
两组的用量、负载阶段、池等待和锁观察均来自实际请求。

本轮追加入口为 `tests/test_ops/test_m3_t5b1_settlement_target.py`、
`tests/scenarios/test_m3_t5b1_settlement_postgres.py`、
`tests/test_execution/test_m3_t5b1_s02_metering.py`、
`test_automatic_model_repair_uses_the_same_sql_quota`、
`tests/test_migrations/test_upgrade_drift.py` 及
`tests/scenarios/test_m2_t5_r1_recovery_integration.py::test_joint_artifact_recovery`。
S02 容器节点使用与候选参考镜像同源的锁定开发依赖镜像。

## 联合验收返工复验（JC13、JC17、JC18、JC23）

| 检查 | 结果 |
| --- | --- |
| 入口、配额、模型门禁、S02 和冻结 Skill 回归 | 71 通过，退出 0。已有 REST 422 常量弃用警告 2 条。 |
| PostgreSQL 16 专项 | 40 通过，退出 0。包括三条 S02 入口计量用例、配额与池压力、结算、发布、Child Run 和 M3-T2 回归。 |
| 迁移 | 空库升级到 010 退出 0，迁移与漂移回归 6 通过，退出 0。 |
| JC23 真实参考恢复 | 1 通过，退出 0。两个租户各保留两个历史结算，并发通过的读各结算一次，实际用量为 5 和 7 token。两个同租户竞争请求、两个无来源授权请求和两个跨租户引用请求均在模型前拒绝。 |
| 共享检查 | `check all`、`hooks check`、专项脚本 Ruff、格式和 mypy、`git diff --check origin/main...HEAD` 均退出 0。 |

JC23 通过公开参考脚本备份和恢复 PostgreSQL 与 MinIO。目标启动前及重启后均验证恢复保护，
放行后通过真实 Chat 入口执行。两个租户的首个模型调用停留在 provider 边界并同时持有真实预留，
再提交预算竞争、来源授权和跨租户请求。每个成功调用的 invocation key、归属、实际用量和原计量行
从独立 SQL 会话核对。只使用合成主体、合成产物和可重复的模型响应。生产环境真实租户与流量验证留给
M3-T5c，最终树的独立评审和 PR CI 仍按 C96 执行。

在与实现同源的参考镜像上安装锁定的开发依赖后，设置
`HECATE_M3_T5B1_JOINT_IMAGE` 并执行恢复联验。入口计量测试支持仓库默认 SQLite 夹具，
也可用独立 PostgreSQL 的 `HECATE_STEP6_POSTGRES_URL` 复验。

```powershell
python scripts/dev.py test tests/test_execution/test_m3_t5b1_s02_metering.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_s02_recovery.py -q -rs --tb=short
```

## 迟到结算与预算状态一致性（M3-T5b-1-R1）

任务 HECA-50，分支 `fix/heca-50-m3-t5b1-late-settlement`，基线
`c0e2955ca72d2b0e0d9dadd287b816f4980f2010`（PR #480 合入后主线）。环境为 Windows、
Python 3.12、本任务独立启动的 PostgreSQL 16 容器（仅环回地址、独立库名、已迁移到
`011_quota_reservation_open_scope`）和 Docker 29。数据全部来自合成租户和模型替身。

### P1-01 原因与影响

独立复评在 SQLite 和 PostgreSQL 上复现：上限 100，`reserve("r", 80)` 后 `release("r")`，
随后迟到的 `settle(UNKNOWN)` 返回 `settled`，但账本行同时是 `released=true`、
`unknown_hold=true`、`settled=false`。余额查询只排除 `released=false AND settled=false`
之外的行，于是剩余回到 100，`reserve("other", 100)` 成功；原调用的未知用量没有任何
预算占用。修复前的回归（`tests/test_ops/test_m3_t5b1_late_settlement.py`）在原实现上
得到 14 个失败，PostgreSQL 分事务复现（`test_late_unknown_across_committed_transactions`）
同样读到余额 100 并接受再次预留 100。

根因在 `src/hecate/ops/budget_reservations.py`：`settle()` 只取最新行，UNKNOWN 分支
无条件写 `unknown_hold=true` 并返回成功，不检查该行是否已释放；`_open_reservations_total()`
又排除了已释放行。`hold_for_reconciliation()` 与 `release()` 对已释放行直接返回
`false` / `no_reservation`，使调用方在冲突后无法补记占用。同类问题还影响已释放后
迟到的可信 ACTUAL：首次结算一律记到当前账期的用量行，跨月的迟到消费被错误归入当月。

### 状态转换规则

账本的每次写入都在工作区 advisory lock → 作用域 advisory lock → 定义行锁之后进行，
并先把同一租户、窗口和键的全部行读出，按状态而不是按时间归属。读取路径
（`reserve` 的幂等与跨窗口检查、`usage_for`、`reservation_state`）按同一规则选取
开放行 → 已结算行 → 最新的已释放行：`created_at` 在 SQLite 上只有整秒、在 PostgreSQL
一个事务内是同一个 `now()`，释放后同秒重开同键时按时间排序会取回旧的已释放行，
导致幂等重入触发唯一索引冲突、读到陈旧状态。

| 证据 | 唯一的开放行 | 唯一的已结算行 | 唯一的已释放未结算行 | 多行且无法归属 |
| --- | --- | --- | --- | --- |
| UNKNOWN | 写 `unknown_hold`，预算不变 | `conflict`，已入账不回退 | 撤回释放，恢复原占用 | `conflict`，不改任何行 |
| ACTUAL / ESTIMATED | 首次结算到当前用量行；占用由迟到 UNKNOWN 恢复时按原账期归入 | 幂等确认或按 010 修正原行 | 首次结算到预留所在账期的原用量行 | 开放行按自身结算；否则 `conflict` |
| `release` | 持有未知占用返回 `held_for_reconciliation`，否则释放 | `no_reservation` | 无占用返回 `no_reservation`；遗留的已释放占用恢复并返回 `held_for_reconciliation` | 不改任何行 |
| `hold_for_reconciliation` | 置位并返回 `true` | `false` | 撤回释放并返回 `true` | `false` |

由此保持的约束：`released` 与 `unknown_hold` 不同时成立；可信结算后不再回到 UNKNOWN；
未知用量要么占用预算，要么以明确冲突交给调用方；重复 ACTUAL 只记一次；清洁取消
仍可释放；`reserve` 在释放后允许同键重开（Workflow 步骤重试依赖这一点），重开后的
迟到证据不会写到新行上。

### 迟到用量的处理语义

- **释放后迟到 UNKNOWN（唯一已释放行）。** 同一事务内把 `released` 置回 `false`，
  `unknown_hold=true`、`usage_status=unknown`。余额按原预留金额重新减少；普通
  `release` 返回 `held_for_reconciliation`；可信 ACTUAL 到达后只扣一次并清除占用。
  释放后额度已被他人使用时，恢复占用会让余额归零并拒绝新预留，这是对未知消费的
  保守表达。
- **释放或报告未知后的 ACTUAL。** 预留行曾被释放，或由迟到 UNKNOWN 恢复占用
  （`unknown_hold=true`）时，按预留行 `created_at` 推算原账期：与当前账期相同（或数据库
  时钟领先应用时钟）时记到当前用量行；原账期已关闭时记到原账期的用量行，并写入
  `settled_usage_id` 和 `APPLIED`，后续修正仍落在该行；原账期用量行缺失时返回
  `conflict`，不转扣当期。随后的重置仍按 010 把该行标为 `RESET`，再修正返回 `conflict`。
  比较前把数据库读出的无时区时间戳和刚在内存中创建的当前账期行统一规范为 UTC，
  当前账期的用量行只在确实记入时才创建。直接从开放状态结算的预留沿用既有行为，
  记到当前账期。
- **同键重开后的迟到证据。** `UsageRecord` 没有调用代次，键被释放后重开时迟到证据无法
  区分属于哪次尝试。此时 UNKNOWN 返回 `conflict`，`hold_for_reconciliation` 返回
  `false`，新行保持原状；可信 ACTUAL 仍按开放行结算，避免丢弃已确认消费。生产调用键
  由 UUID、Child `call_id` 或 `workflow-step` 索引生成，重开只发生在已证明未提交的
  Workflow 步骤重试上，因此该组合在现有调用方中不会出现。
- **遗留矛盾行。** 修复前写入的 `released=true AND unknown_hold=true` 行仍计入余额，
  唯一时在 `release` 或迟到 UNKNOWN 到达时恢复为正常占用；无法归属的行由
  `scripts.m3_t5b1.settlement_reconciliation` 以 `released_unknown_hold` 原因列出。
- **与业务状态独立。** `unknown_hold` 只表示模型消费未知；业务动作的
  `pending_reconciliation`、审批消费和撤权状态由各自组件维护，互不等价。

调用方识别冲突的方式没有变化：`PlatformGovernance.settle_model_call` 在 `conflict`
后调用 `hold_model_call_unknown` 并抛出 `BudgetRefusedError`；子任务和 Workflow 步骤
结算抛出 `TaskControlValidationError`。`tests/test_execution/test_agent_child_run.py`、
`test_workflow_controller_steps.py` 和 `tests/test_core/test_governance_repairs.py` 在
修复后重新通过。

### 迁移 011 与租户隔离

`uq_quota_reservations_open` 原先只含 `invocation_key`，两个租户同时开放同一键时第二个
`reserve` 以 `23505` 失败（SQLite 回归同样复现 `UNIQUE constraint failed`）。
`011_quota_reservation_open_scope` 以 010 为父版本，删除并按 `(scope_id, invocation_key)`
重建同名索引，谓词不变，因此同租户内跨窗口、跨资源的同键开放预留仍被拒绝。ORM
定义同步。降级先检查跨租户同键开放行，存在时抛出明确错误而不是在重建全局索引时
失败。`tests/test_migrations/test_upgrade_drift.py` 新增
`test_open_reservation_scope_upgrade_shares_keys_across_tenants_only`：010 旧行升级、
第二租户开放成功、同租户重复键与跨窗口键仍 `23505`、降级先拒绝再在释放后成功。
迁移在 `lock_timeout` 内取表级锁，长事务持锁时以 `55P03` 快速失败并可重试；旧 Worker
不受影响，索引只是放宽了跨租户约束。没有新增字段、公共枚举或公共接口。

### 验证矩阵 RC01–RC36

| 编号 | 结果 | 测试与证据 |
| --- | --- | --- |
| RC01 | 通过 | SQLite `test_released_reservation_receiving_unknown_holds_budget_again`，修复前失败（矛盾状态、余额 100） |
| RC02 | 通过 | PostgreSQL `test_late_unknown_across_committed_transactions`，独立会话读回 |
| RC03 | 通过 | 每个迟到用例断言表内无 `released AND unknown_hold` 行；PG 各竞争逐轮读回 |
| RC04 | 通过 | `test_clean_cancel_still_releases`，`test_budget_reservations.py::test_clean_cancel_releases` |
| RC05 | 通过 | `test_restored_hold_closes_only_on_trusted_usage`；PG `unknown-then-release`、`release-committed-unknown-then-release` 各十轮返回 `held_for_reconciliation` |
| RC06 | 通过 | `test_released_reservation_receiving_unknown_holds_budget_again`、`test_restored_hold_survives_headroom_already_respent` |
| RC07 | 通过 | `test_late_actual_charges_once_and_keeps_revisions`、`test_late_actual_charges_its_original_period`、`test_late_actual_in_a_fresh_window_charges_the_original_row`、`test_unknown_then_actual_across_periods_charges_the_original_row`；PG `test_release_races_actual_settlement` |
| RC08 | 通过 | `test_actual_then_unknown_never_regresses`，`test_m3_t5b1_settlement_target.py` 既有用例 |
| RC09 | 通过 | `test_repeated_unknown_does_not_stack_holds`；PG `duplicate-unknown` 只保留一个占用 |
| RC10 | 通过 | `test_restored_hold_closes_only_on_trusted_usage`、`test_unknown_usage_hold_blocks_release` |
| RC11 | 通过 | `test_late_actual_charges_once_and_keeps_revisions`；PG `duplicate-actual` 返回 `idempotent_confirmed` |
| RC12 | 通过 | `test_unknown_without_any_reservation_is_a_conflict`、`test_late_unknown_refuses_several_released_attempts` |
| RC13 | 通过 | 100 上限、80 预留：修复后余额 20，再预留 100 被拒 |
| RC14 | 通过 | `test_released_hold_still_counts_and_normalizes_on_release`、`test_unattributable_legacy_hold_is_listed_for_reconciliation` |
| RC15 | 通过 | `test_late_actual_charges_once_and_keeps_revisions`、`test_zero_actual_after_release_is_distinct_from_unknown` |
| RC16 | 通过 | `test_restored_hold_closes_only_on_trusted_usage`（预留 80 实际 100 记为 100）、`test_scaled_request_fits_exact_headroom` |
| RC17 | 通过 | `test_zero_actual_after_release_is_distinct_from_unknown` |
| RC18 | 通过 | `test_reopened_key_is_read_by_state_not_timestamp`（同秒重开，不回填时间戳）、`test_late_unknown_does_not_touch_reopened_reservation` |
| RC19 | 通过 | `test_late_actual_charges_its_original_period`（`[4, 7]` 且绑定原行）、`test_late_actual_in_a_fresh_window_charges_the_original_row`、`test_late_actual_stamp_inside_the_new_window_charges_the_current_row`、`test_unknown_hold_settles_into_its_own_window`、`test_other_budget_window_cannot_take_over_key` |
| RC20 | 通过 | `test_late_actual_then_reset_then_revision_conflicts`、`test_reset_invalidates_only_original_charges` |
| RC21 | 通过 | `test_unmetered_late_actual_stays_unmetered`、`test_zero_settlement_records_its_target` |
| RC22 | 通过 | `test_late_actual_without_original_usage_row_conflicts`、`test_invalid_attribution_preserves_settled_facts` |
| RC23 | 通过 | PG `test_release_and_unknown_commit_in_lock_order[release-then-unknown]` 十轮，观察到等待边 |
| RC24 | 通过 | PG `test_release_and_unknown_commit_in_lock_order[unknown-then-release]` 十轮 |
| RC25 | 通过 | PG `test_release_races_actual_settlement` 两种顺序各十轮 |
| RC26 | 通过 | PG `test_recovery_orders_late_unknown_and_release`，既有 C47 `test_recovery_lock_orders_unknown_release_and_settlement` |
| RC27 | 通过 | PG `test_duplicate_workers_settle_the_same_late_record`，`test_cross_period_revision_and_duplicate_serialize` |
| RC28 | 通过 | `test_rolled_back_restore_leaves_no_hold`，PG `test_rolled_back_late_settlement_leaves_the_release` |
| RC29 | 通过 | PG `test_lock_timeout_keeps_state_and_retry_restores_the_hold`（`55P03` 后状态不变、重试成功），`test_m3_t5b1_pool_recovery.py` |
| RC30 | 通过 | `test_same_invocation_key_in_two_tenants_is_isolated`，PG `test_same_key_across_tenants_stays_isolated_under_contention` 十轮，迁移 011 |
| RC31 | 通过 | `test_m3_t5b1_noisy_neighbor.py`，`test_m3_t5b1_pool_recovery.py` |
| RC32 | 通过 | 真实 PostgreSQL + MinIO 恢复：已释放占用在恢复后接受迟到 UNKNOWN 并重新占用，见下节 |
| RC33 | 通过 | `tests/test_ops/test_budget_reservations.py`、C47 及既有 PG 结算、配额用例全部重新通过 |
| RC34 | 通过 | JC05/06 由恢复场景重放与未知占用拒绝释放覆盖；JC24 见本节命令结果 |
| RC35 | 通过 | `reserve`、`release`、`hold_for_reconciliation`、`settle`、`remaining`、`usage_for`、`reservation_state`、`locked_scope` 签名与六字段不变；`tests/test_execution/test_m3_t5b2_evidence.py`、`test_m3_t5b2_timeline.py` 通过 |
| RC36 | 待验 | 最终 Git Tree 的独立评审与 PR CI 由后续工作流执行 |

### 评审返工（第二轮）

独立评审在复跑通过既有套件后指出三处缺陷，均先以失败回归固定再修复：

| 问题 | 原因 | 修复与回归 |
| --- | --- | --- |
| 同秒释放后重开同键，`reservation_state()` 读到旧的已释放行，幂等 `reserve()` 触发 `23505` | `_reservation()` 仍按 `created_at DESC LIMIT 1` 取行 | 读取路径改为与写入路径相同的状态优先选择（`_attempts` + `_by_state`）；`test_reopened_key_is_read_by_state_not_timestamp`，并去掉重开用例里只为避开同秒而回填的时间戳 |
| 新账期尚无用量行时，跨账期迟到 ACTUAL 在 SQLite 抛出 `TypeError` | 内存中新建的用量行带时区，数据库读出的 `created_at` 无时区 | 比较前统一规范为 UTC（`_utc`）；`test_late_actual_stamp_inside_the_new_window_charges_the_current_row`、`test_late_actual_in_a_fresh_window_charges_the_original_row` |
| 已释放预留跨账期先收迟到 UNKNOWN 再收 ACTUAL，消费被记入当前账期 | 原账期归因只看 `released`，占用恢复后走了开放行分支 | 原账期归因同时覆盖 `unknown_hold=true` 的占用；`test_unknown_then_actual_across_periods_charges_the_original_row`、`test_unknown_hold_settles_into_its_own_window` |

### 运行结果

| 检查 | 本轮结果 |
| --- | --- |
| SQLite 迟到结算、预算、结算目标与配额并发 | 55 通过，退出 0（新增 24） |
| 配额 API、服务、入口计量、撤权证据与时间线、子任务、Workflow 步骤、治理、RuntimePort 与任务控制回归（含上表用例） | 273 通过，退出 0 |
| PostgreSQL 16 迟到结算、结算目标与配额专项 | 26 通过，退出 0（新增 12，关键竞争各十轮） |
| 连接池恢复、噪声邻居、发布争用 | 4 通过，退出 0 |
| 迁移漂移门禁（含 011 升级降级） | 7 通过，退出 0 |
| 子任务 PostgreSQL 矩阵、M3-T2 与 Workflow 控制器矩阵 | 27 通过，退出 0，含双进程工作区额度竞争 |
| 真实容器恢复 | 1 通过，退出 0。与实现同源并安装锁定开发依赖的参考镜像：两租户的已释放占用随备份与恢复仍为已释放；恢复后迟到 UNKNOWN 重新占用 2000 token 且余额相应减少，普通释放返回 `held_for_reconciliation`，可信 ACTUAL 3 token 只扣一次，重放返回 `idempotent_confirmed`，两租户账本互不影响 |
| CLI `all` 验收 | 通过，退出 0。两进程十轮预算竞争均为 `insufficient` 等待者、`idempotent_confirmed` 重放、用量 1、邻居 0；三轮连接池恢复均为 `55P03`，19 次 checkout 与 checkin 配对 |
| 共享检查 | `check all`（Ruff、格式、mypy）、`hooks check`、专项脚本 Ruff/格式/mypy、`git diff --check origin/main` 均退出 0 |

```powershell
python scripts/dev.py test tests/test_ops/test_m3_t5b1_late_settlement.py tests/test_ops/test_budget_reservations.py tests/test_ops/test_m3_t5b1_settlement_target.py tests/test_ops/test_m3_t5b1_budget_concurrency.py tests/test_ops/test_m3_t5b1_quota_concurrency.py -q -rs --tb=short
python scripts/dev.py test tests/test_api/test_m3_t5b1_quota_api.py tests/test_services/test_quota_service.py tests/test_execution/test_m3_t5b1_s02_metering.py tests/test_execution/test_m3_t5b2_evidence.py tests/test_execution/test_m3_t5b2_timeline.py tests/test_execution/test_agent_child_run.py tests/test_execution/test_workflow_controller_steps.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_late_settlement_postgres.py tests/scenarios/test_m3_t5b1_settlement_postgres.py tests/scenarios/test_m3_t5b1_quota_postgres.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_pool_recovery.py tests/scenarios/test_m3_t5b1_noisy_neighbor.py tests/scenarios/test_m3_t5b1_publication_contention.py -q -rs --tb=short
python scripts/dev.py test tests/test_migrations/test_upgrade_drift.py tests/test_execution/test_agent_child_postgres_matrix.py tests/test_execution/test_m3_t2_postgres.py tests/test_execution/test_workflow_controller_postgres.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_s02_recovery.py -q -rs --tb=short
python -m scripts.m3_t5b1 all --processes 2 --concurrency 2 --seconds 2 --warmup 0.2 --tenants 2 --quota-units 20 --window monthly --seed 50 --prefix heca50 --budget-rounds 10 --pool-rounds 3
python scripts/dev.py check all
git diff --check origin/main
```

### 给联合验收的接口说明

- `reservation_state()` 典型结果：释放后迟到 UNKNOWN 为
  `released=false, settled=false, unknown_hold=true, usage_status=unknown`；清洁释放为
  `released=true, settled=false, unknown_hold=false, usage_status=None`；迟到 ACTUAL 为
  `released=true, settled=true, unknown_hold=false, usage_status=actual`。
- 验证实际扣减：`remaining()` 在恢复占用后减少原预留金额，可信 ACTUAL 后按实际用量计入；
  重复提交返回 `idempotent_confirmed` 且 `quota_usage.used_value` 不变。
- 可直接复用的入口：`tests/test_ops/test_m3_t5b1_late_settlement.py`（仓库 SQLite 夹具）、
  `tests/scenarios/test_m3_t5b1_late_settlement_postgres.py`（`HECATE_M3_T5B1_POSTGRES_URL`，
  隔离 PG16，已迁移到 011）、`tests/scenarios/test_m3_t5b1_s02_recovery.py`
  （`HECATE_M3_T5B1_JOINT_IMAGE`，与实现同源并安装锁定开发依赖的参考镜像）。

### 尚未完成的真实生产验收

- 真实租户流量下的迟到结算与跨账期归因、生产库上的 011 升级窗口和回退演练。
- 直接从开放状态结算的预留仍记到当前账期；本任务只对曾释放或由迟到 UNKNOWN 恢复
  占用的记录引入原账期归因。若需要把同一规则扩展到所有开放记录，须单独评估历史测试
  与调用方。
- 同键重开后无法归属的迟到证据以 `conflict` 交给调用方，账本不保留该证据；引入调用代次
  需要公共接口变更，另行评估。（已由下节 M3-T5b-1-R2 解决。）

## 调用尝试归属与迟到结算一致性（M3-T5b-1-R2）

任务 HECA-52，分支 `fix/heca-52-m3-t5b1-attempt-settlement`，基线
`c773d316c518bec648d2bb1b4a34180520464d60`（PR #482 合入后主线，迁移链到
`011_quota_reservation_open_scope`）。环境为 Windows、Python 3.12、本任务独立启动的
PostgreSQL 16 容器（仅环回地址、独立库名、已迁移到 011）、Docker 与 MinIO。数据全部来自
合成租户和模型替身。没有新增数据库迁移。

### P1-04 原始复现

独立复评的序列：上限 100，`reserve("retry", 80)`、`release("retry")`、`reserve("retry", 50)`，
随后原调用迟到的 ACTUAL 80、新调用 ACTUAL 20、原调用再次迟到 ACTUAL 80。修复前在基线上：

| 存储 | 三次报告的返回 | 余额轨迹 | 持久化结果 |
| --- | --- | --- | --- |
| SQLite（仓库 `db_session` 夹具） | `settled`、`revised`、`revised` | 100 → 20 → 100 → 50 → 20 → 80 → 20 | 首行 80 仍为 `released`、未结算；新 50 行 `settled_units=80` |
| PostgreSQL 独立会话、逐事务提交 | 同上 | 同上 | `quota_usage.used_value=[80]`，新调用的 20 被旧调用的 80 覆盖 |

复现入口只使用修复前已有的按键 API：`test_reported_reproduction_is_refused` 在基线上以
`SETTLED != CONFLICT` 失败；修复后三次无绑定报告均返回 `conflict`，余额保持 50，两行均未被写入。

### 旧调用证据污染根因

- `_target()` 对"开放行 + 已释放行"已返回 `ambiguous`，但 `settle()` 只在 UNKNOWN 分支检查它；
  ACTUAL/ESTIMATED 分支继续把开放行当作目标，于是旧调用的迟到金额直接结算到新预留。
- 新尝试结算后，键上的行变为"已结算行 + 已释放行"，`_target()` 退化为返回唯一的已结算行且
  `ambiguous=false`，旧调用的重复到达被当作新调用的修正（`REVISED`）。
- `UsageRecord` 没有调用代次，Workflow 步骤结算只按逻辑键 `workflow-step:{parent}:{step}` 查行，
  而该键在"提交前失败 → 释放 → 重试"的合法流程中必然被重开；第一轮文档假设"重开只发生在已证明
  未提交的步骤"只约束了调用方，账本本身无法区分同键的两次尝试。

### 逻辑调用与执行尝试的关系

| 概念 | 载体 | 含义 |
| --- | --- | --- |
| 逻辑调用 | `invocation_id` / `invocation_key` | 业务调用或逻辑步骤标识，可因重试被多次预留 |
| 预留尝试 | `QuotaReservationModel.id`（服务端生成的 UUID） | 某次实际预算预留及其执行尝试，`reserve()` 每次 `RESERVED` 都返回 |
| 结算证据 | `UsageRecord(..., reservation_id=...)` | 对应具体执行尝试的消费证据；`reservation_id=None` 为无绑定报告 |

同一逻辑调用的多次重试对应不同预留行；同一次执行的重复回执按尝试幂等；不同尝试的回执互不覆盖。

### 执行尝试可信归属方案

- **身份来源。** `ReservationOutcome.reservation_id` 与 `UsageRecord.reservation_id` 是末尾可选字段，
  `UsageRecord(id, units, status)` 与 `UsageRecord(id, units, status, detail)` 两种位置构造、
  `reserve/release/hold_for_reconciliation/settle/remaining/usage_for/reservation_state/locked_scope`
  的签名与返回类型不变；`MemoryBudgetLedger` 不生成尝试身份，忽略该字段。
- **绑定解析。** 带绑定的操作先按租户、资源类型、scope、`scope_id`、窗口类型和调用键读出该键全部行
  （`_attempts`），再在其中寻找 `id` 等于绑定的行；不是 UUID、不属于该键或该租户的绑定解析为空并
  返回 `conflict`，绝不回落为按键查找。`release`、`hold_for_reconciliation`、`usage_for`、
  `reservation_state` 接受同样的可选关键字，只作用于该尝试；`reservation_state()` 的六字段字典不变。
- **无绑定证据。** `_select()` 只在键上恰好只有一个可能拥有该证据的尝试时才允许写入：唯一开放行且
  没有其他尝试、唯一已结算行且没有已释放行、或唯一已释放行。开放行与已释放/已结算行并存、多个已释放行
  均返回 `conflict`，并记录含键、金额和状态的告警；原始用量由调用方保留（Workflow 的
  `budget_slice` 持久在 Child 任务上，终态 outbox 重试结算）。
- **按尝试读取。** `attempt_states(key)` 返回键上每次尝试的六字段视图加 `reservation_id`；创建时间在
  SQLite 上只有整秒，调用方凭 `reservation_id` 与状态识别尝试，不凭位置。
- **Workflow 绑定。** `TaskControlService.submit()` 在受信提交路径上，为声明 `budget_units` 的
  controller 步骤读取当时开放的步骤预留，把其 `id` 写入 Child 持久输入的 `workflow_budget_reservation_id`。
  该字段不进入请求摘要（`canonical_request_digest` 只覆盖 `input`），重放仍解析到原 Child 与原绑定；
  派发租约与步骤围栏由持久提交事务继续校验，传入的 `dispatch_parent_ref`/`dispatch_step_index`
  必须与步骤印记一致。结算时 `settle_workflow_step_budget()` 核对 Child 的租户、父步骤印记、
  终态 `budget_slice`，并在 `submission_for_key` 可用时确认步骤提交关联仍指向该 Child，否则抛出
  `TaskControlValidationError`；通过后把绑定传入 `usage_for()` 与 `settle()`。
- **可信原则对照。** 归属不依据相同 `invocation_id`、最近创建时间、最大 ID、唯一开放预留、相同金额、
  同一 Worker 进程或客户端自填标识；绑定只来自服务端预留行及其持久化到 Child 输入的副本。

### UNKNOWN、ACTUAL、ESTIMATED 状态转换

| 证据 | 绑定到开放尝试 | 绑定到已释放尝试（旁有开放尝试） | 绑定到已释放尝试（无开放尝试） | 绑定到已结算尝试 | 无绑定，键上唯一尝试 | 无绑定，键上多个尝试 |
| --- | --- | --- | --- | --- | --- | --- |
| UNKNOWN | 写 `unknown_hold`，预算不变 | `conflict`（不得开出第二个开放行） | 撤回释放，恢复原占用 | `conflict`，已入账不回退 | 按第一轮规则写入 | `conflict`，不改任何行 |
| ACTUAL / ESTIMATED | 首次结算到当前账期 | 首次结算到预留所在账期的原用量行 | 同左 | 幂等确认或按 010 修正原行 | 按第一轮规则写入 | `conflict`，不改任何行 |
| `release` / `hold_for_reconciliation` | 只作用于该尝试 | `no_reservation` / `false`（旁有开放行时） | `no_reservation` / 恢复占用 | `no_reservation` / `false` | 按第一轮规则 | 按第一轮规则 |

由此保持的约束：`released` 与 `unknown_hold` 不同时成立；已可信结算的记录不因 UNKNOWN 回退；
已释放的旧尝试不关闭、不冻结新的活动预留；旧尝试的 ACTUAL 与修正不改新尝试的 `settled_units`
与 `settlement_target`；同一消费重复提交只记一次；无法确定归属时返回冲突而不伪造成功；
有效未知占用继续计入预算；超额真实消费全额入账、余额下限为零。

一个值得注意的既有规则：键上任一尝试已结算后，`reserve()` 对该键返回 `conflict`（第一轮已有）。
因此"旧尝试的迟到结算先于重试的预留提交"时，重试被拒绝——逻辑调用已被计费，不得再次执行。
PostgreSQL 用例把这一顺序作为合法结果固定下来。

### 历史数据兼容性

- 预留行结构不变，历史行无需回填；APPLIED / UNMETERED / RESET 与 `settled_usage_id` 语义不变，
  迁移 010 的原账期归因同样作用于带绑定的迟到结算与修正，迁移 011 的租户级开放唯一约束继续有效。
- 修复前提交、持久输入中没有绑定的 Child 走无绑定路径：键上只有一个尝试时照常结算；键已重开时
  返回 `conflict` 并进入既有对账路径，Child 的 `budget_slice` 保持不变，接管清扫凭提交关联保留其占用；
  操作者用账本直接以该尝试的 `reservation_id` 结算即可归位（`test_child_without_binding_conflicts_after_a_reopen_and_keeps_its_evidence`）。
- 修复前写入、缺少 `settlement_target` 的已结算行，其带绑定修正与无绑定修正都返回 `conflict`，
  精确重放返回 `idempotent_confirmed`。
- `scripts/m3_t5b1.settlement_reconciliation` 默认清单不变；新增 `superseded_attempt_rows()` 与
  `--include-superseded`，以 `superseded_attempt` 原因列出被重开的已释放尝试（不占用预算），提示
  操作者该尝试的迟到证据必须携带其 `reservation_id`。

### Workflow 合法重试机制

| 场景 | 行为 | 回归 |
| --- | --- | --- |
| 首次提交 | Child 输入携带开放预留的 `id`；重放同一提交返回同一 Child 与同一绑定；终态按绑定结算 | `test_step_child_carries_its_hold_identity_and_settles_through_it` |
| 提交前失败 → 释放 → 同一步骤重试 | 首次占用被释放；重试预留得到新 `id`，Child 绑定新尝试；旧尝试保持已释放，无绑定的迟到金额被拒 | `test_pre_submit_failure_then_retry_binds_the_new_attempt` |
| 已创建 Child 但确认丢失 / Worker 崩溃后接管 | 占用与绑定保留；下一个 dispatcher 重放原 Child，不再绑定新行 | `test_lost_confirmation_keeps_the_original_child_and_its_binding`、PG `test_takeover_worker_identifies_the_attempt_after_a_crash` |
| 终态父任务的清扫 | 有提交关联的步骤保留其占用（`kept_submitted`）；无人提交的重开占用被关闭并释放（`reclaimed`） | `test_sweep_releases_a_superseded_hold_and_keeps_a_bound_childs` |
| 提交关联不再指向该 Child | 绑定不被信任，结算拒绝 | `test_binding_that_contradicts_the_submission_association_is_refused` |
| 取消、超时与原始 Child 迟到回执 | 键未被重开时迟到回执仍按第一轮语义结算唯一尝试；已重开时需绑定 | `test_late_callback_for_a_single_released_attempt_still_settles`、`test_workflow_controller_steps.py` 既有取消/截止用例 |

以上用例同时在仓库 SQLite 夹具与 `HECATE_STEP6_POSTGRES_URL` 的 PostgreSQL 矩阵下运行。

### 数据库迁移及回退要求

没有新增迁移，Alembic 仍为单一 head `011_quota_reservation_open_scope`；`tests/test_migrations/test_upgrade_drift.py`
在隔离 PostgreSQL 上全部通过。镜像要求：应用镜像需包含本次代码，参考镜像按现有 Dockerfile 重建即可；
恢复专项使用与实现同源并安装锁定开发依赖（`--extra dev --extra postgres`）的镜像。回退时直接回退应用
代码即可：Child 输入中的 `workflow_budget_reservation_id` 是旧代码不读取的附加键，预留行结构未变；
回退后新提交的 Child 不再携带绑定，账本恢复为无绑定路径（键重开后的迟到证据将重新暴露第一轮的假设）。

### RC18 重新验收

`test_reopened_key_is_read_by_state_not_timestamp` 保留同秒重开读取与幂等预留断言，新尝试的 ACTUAL 20
改为携带预留返回的身份结算，并断言无绑定的 20 返回 `conflict`；`test_late_unknown_does_not_touch_reopened_reservation`
的迟到 UNKNOWN 断言不变，新尝试结算同样改为带绑定。

### 验证矩阵 RC2-01–RC2-40

| 编号 | 结果 | 测试与证据 |
| --- | --- | --- |
| RC2-01 | 通过 | SQLite `test_reported_reproduction_is_refused`，修复前在基线 `c773d316` 失败（`SETTLED`），余额轨迹 20 → 80 → 20 |
| RC2-02 | 通过 | PostgreSQL 独立会话逐事务提交在基线复现同样轨迹与 `used_value=[80]`；修复后 `test_late_old_settlement_races_the_reopen`、`test_old_and_new_settlements_race` |
| RC2-03 | 通过 | `test_unbound_late_actual_no_longer_pollutes_the_reopened_attempt`、`test_bound_late_actual_settles_the_original_attempt_alone` |
| RC2-04 | 通过 | 同上：无绑定 80 返回 `conflict`，新 50 行保持 50 |
| RC2-05 | 通过 | 带绑定的 20 返回 `settled`，余额 80 |
| RC2-06 | 通过 | `test_old_result_arriving_after_the_new_attempt_settled_is_refused`、`test_bound_revision_only_changes_its_own_attempt`；PG `test_old_replay_races_the_new_revision` |
| RC2-07 | 通过 | `test_equal_reservation_amounts_keep_attempts_apart` |
| RC2-08 | 通过 | `test_equal_actual_amounts_keep_attempts_apart` |
| RC2-09 | 通过 | `test_three_reopens_settle_every_attempt_independently` |
| RC2-10 | 通过 | `test_binding_that_does_not_resolve_is_refused_without_fallback`、Workflow `test_child_without_binding_conflicts_after_a_reopen_and_keeps_its_evidence` |
| RC2-11 | 通过 | `test_unknown_outcomes_stay_with_their_attempt`（无绑定与绑定到旧尝试的 UNKNOWN 均不冻结新占用） |
| RC2-12 | 通过 | `test_estimated_evidence_for_an_old_attempt_never_reaches_the_new_one` |
| RC2-13 | 通过 | `test_unknown_outcomes_stay_with_their_attempt`（当前尝试 UNKNOWN 后带绑定 ACTUAL 结算） |
| RC2-14 | 通过 | `test_bound_late_actual_settles_the_original_attempt_alone`；PG `test_replayed_old_receipt_never_charges_twice` |
| RC2-15 | 通过 | `test_bound_revision_only_changes_its_own_attempt` |
| RC2-16 | 通过 | `test_unknown_outcomes_stay_with_their_attempt`（结算后 UNKNOWN 返回 `conflict`） |
| RC2-17 | 通过 | `test_clean_cancel_still_releases_a_retried_key` |
| RC2-18 | 通过 | `test_binding_that_does_not_resolve_is_refused_without_fallback`、`test_missing_original_period_or_target_conflicts_conservatively` |
| RC2-19 | 通过 | `test_old_result_arriving_after_the_new_attempt_settled_is_refused`；PG 两种提交顺序各十轮 |
| RC2-20 | 通过 | 同上 |
| RC2-21 | 通过 | `test_late_bound_actual_charges_its_original_period`（`[80, 27]`，旧尝试修正只动旧行） |
| RC2-22 | 通过 | `test_reset_history_keeps_the_old_attempt_revision_in_conflict`（`[0, 27]`） |
| RC2-23 | 通过 | `test_unmetered_attempts_stay_unmetered` |
| RC2-24 | 通过 | `test_missing_original_period_or_target_conflicts_conservatively`（原账期缺失、遗留无目标行均 `conflict`） |
| RC2-25 | 通过 | `test_binding_cannot_cross_keys_tenants_resources_or_windows`；PG `test_same_key_across_tenants_keeps_attempts_apart_under_contention` 十轮；恢复专项跨租户 |
| RC2-26 | 通过 | 同上（跨资源、跨窗口绑定 `conflict`，跨窗口预留保持既有 `conflict`）；迁移 011 约束 |
| RC2-27 | 通过 | `test_over_consumption_is_recorded_not_dropped`（120 入账、余额 0、再预留 `insufficient`） |
| RC2-28 | 通过 | `tests/test_migrations/test_upgrade_drift.py` 在隔离 PG 上执行，无新增迁移 |
| RC2-29 | 通过 | PG `test_late_old_settlement_races_the_reopen[old-settlement-first|reopen-first]` 各十轮，观察到等待边 |
| RC2-30 | 通过 | PG `test_old_and_new_settlements_race[old-first|new-first]` 各十轮，含无绑定竞争者被拒 |
| RC2-31 | 通过 | PG `test_old_replay_races_the_new_revision[replay-first|revision-first]` 各十轮，用量 `[105]` |
| RC2-32 | 通过 | PG `test_recovery_lock_orders_release_and_the_old_attempt` 两种各十轮；SQLite `test_rolled_back_bound_settlement_leaves_both_attempts_untouched` |
| RC2-33 | 通过 | PG `test_rolled_back_bound_settlement_leaves_both_attempts`；SQLite 同名回滚用例 |
| RC2-34 | 通过 | PG `test_takeover_worker_identifies_the_attempt_after_a_crash` 十轮（身份跨进程持久）；Workflow 丢失确认用例 |
| RC2-35 | 通过 | 真实 PostgreSQL + MinIO 恢复 `test_concurrent_tenants_after_reference_restore`，见下节 |
| RC2-36 | 通过 | PG `test_replayed_old_receipt_never_charges_twice`；恢复专项三次重放均 `idempotent_confirmed` |
| RC2-37 | 通过 | Workflow `test_pre_submit_failure_then_retry_binds_the_new_attempt`（SQLite 与 PG 矩阵） |
| RC2-38 | 通过 | Workflow 绑定、关联不符、清扫、迟到回执用例；`test_workflow_controller_postgres.py` 既有恢复/取消矩阵 |
| RC2-39 | 通过 | 第一轮套件复跑，见运行结果 |
| RC2-40 | 待验 | 共享接口兼容与本地检查通过；最终 Git Tree 的独立评审与 PR CI 由后续工作流执行 |

### 运行结果

| 检查 | 本轮结果 |
| --- | --- |
| 修复前复现 | SQLite：`test_reported_reproduction_is_refused` 在基线 `c773d316` 失败（`SETTLED != CONFLICT`），整份新文件 23 失败；PostgreSQL 独立会话逐事务提交同样得到 `settled/revised/revised` 与余额 20 → 80 → 20 |
| 预算单元回归（预算、迟到结算、尝试归属、并发、结算目标、治理 usage） | 96 通过，退出 0（新增 25：SQLite 尝试归属 23、治理契约 2；RC18 两处改为带绑定） |
| Workflow 步骤、新增 Workflow 尝试用例、Agent Child、模型预算、治理修复、RuntimePort、入口计量、Agent D 证据/对账/时间线 | 201 通过，退出 0（SQLite；其中新增 Workflow 尝试用例 7） |
| Agent D 验收与配额 API/服务 | 34 通过，退出 0 |
| PostgreSQL 16 尝试归属专项（独立进程，`pg_blocking_pids` 等待边，关键竞争两种提交顺序各十轮） | 12 通过，退出 0 |
| PostgreSQL 16 迟到结算、结算目标与配额专项 | 26 通过，退出 0 |
| 连接池恢复、噪声邻居、发布争用 | 4 通过，退出 0 |
| 迁移漂移门禁（隔离 `DRIFT_ADMIN_URL`，无新增迁移） | 7 通过，退出 0 |
| Workflow 控制器 PostgreSQL 矩阵、新增 Workflow 尝试用例 PostgreSQL 矩阵 | 6 + 7 通过，退出 0，无跳过 |
| Agent D 联合恢复（`HECATE_STEP6_POSTGRES_URL`） | 15 通过，退出 0，无跳过 |
| 真实容器恢复（PostgreSQL + MinIO） | 1 通过，退出 0。镜像 `hecate-reference:heca52-r2-dev` 由当前树构建并安装锁定的开发依赖：备份前种下清洁释放、重开记录、UNKNOWN 占用、已结算与已修正记录；恢复后两租户的尝试身份逐行一致，无绑定与跨租户绑定均 `conflict`，旧尝试与新尝试的迟到金额分行入账，三次重放均 `idempotent_confirmed`，UNKNOWN 占用拒绝普通释放后按可信金额关闭，修正只增加差额，余额与用量按预期变化 |
| 共享检查 | `check all`（Ruff、格式、mypy）退出 0；专项脚本 Ruff/格式/mypy 退出 0；`git diff --check origin/main` 退出 0 |

```powershell
python scripts/dev.py test tests/test_ops/test_m3_t5b1_attempt_settlement.py tests/test_ops/test_m3_t5b1_late_settlement.py tests/test_ops/test_budget_reservations.py -q -rs --tb=short
python scripts/dev.py test tests/test_ops/test_m3_t5b1_budget_concurrency.py tests/test_ops/test_m3_t5b1_quota_concurrency.py tests/test_ops/test_m3_t5b1_settlement_target.py packages/hecate-governance/tests/test_usage.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_m3_t5b1_workflow_attempts.py tests/test_execution/test_workflow_controller_steps.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_attempt_settlement_postgres.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_late_settlement_postgres.py tests/scenarios/test_m3_t5b1_settlement_postgres.py tests/scenarios/test_m3_t5b1_quota_postgres.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_noisy_neighbor.py tests/scenarios/test_m3_t5b1_pool_recovery.py tests/scenarios/test_m3_t5b1_publication_contention.py -q -rs --tb=short
python scripts/dev.py test tests/test_migrations/test_upgrade_drift.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_workflow_controller_postgres.py tests/test_execution/test_m3_t5b1_workflow_attempts.py -q -rs --tb=short
python scripts/dev.py test tests/test_execution/test_m3_t5b1_s02_metering.py tests/test_execution/test_m3_t5b2_evidence.py tests/test_execution/test_m3_t5b2_reconciliation.py tests/test_execution/test_m3_t5b2_acceptance.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b2_joint_recovery.py -q -rs --tb=short
python scripts/dev.py test tests/scenarios/test_m3_t5b1_s02_recovery.py -q -rs --tb=short
python scripts/dev.py check all
git diff --check origin/main
```

### 给联合验收的接口说明

- **预算公共契约。** 第 8.1 节的调用方式、参数顺序、返回类型与 `UsageRecord` 两种位置构造不变；
  `reservation_state()` 仍为六字段。新增：`ReservationOutcome.reservation_id`、`UsageRecord.reservation_id`、
  `attempt_states(key)`，以及 `release/hold_for_reconciliation/usage_for/reservation_state` 的可选关键字
  `reservation_id`。
- **同键重开的正确调用方式。** 保留 `reserve()` 返回的 `reservation_id` 并随执行尝试持久化；结算时
  `settle(UsageRecord(key, units, status, reservation_id=...))`。Workflow 调用方不需要改动：绑定由
  `submit()` 写入 Child 输入、`settle_workflow_step_budget()` 读取。
- **迟到结果处理语义。** 带绑定：只写入所命名的尝试，重复返回 `idempotent_confirmed`，变更返回 `revised`；
  已释放尝试的 UNKNOWN 在旁有开放尝试时返回 `conflict`。无绑定：键上唯一尝试照常写入，多个尝试返回
  `conflict`。`conflict` 时调用方保留原始用量（Child 的 `budget_slice`），操作者可凭 `attempt_states(key)`
  的身份以绑定重放。键上任一尝试结算后再次 `reserve` 返回 `conflict`。
- **可复用回归入口。** `tests/test_ops/test_m3_t5b1_attempt_settlement.py`（SQLite）、
  `tests/test_execution/test_m3_t5b1_workflow_attempts.py`（SQLite 与 `HECATE_STEP6_POSTGRES_URL`）、
  `tests/scenarios/test_m3_t5b1_attempt_settlement_postgres.py`（`HECATE_M3_T5B1_POSTGRES_URL`）、
  `tests/scenarios/test_m3_t5b1_s02_recovery.py`（`HECATE_M3_T5B1_JOINT_IMAGE`）。命令见上节。

### 尚未完成的真实生产验收

- 真实租户流量下同键重开与迟到结算的归属、生产库上的回退窗口演练。
- Agent Child 路径（`agent-child:{parent}:{call_id}`）的结算仍为无绑定：其释放只在未创建子任务时发生，
  键不会被重开；若未来出现重开，无绑定证据将按本节规则返回 `conflict` 而非猜测。
- 模型调用键为每次调用新建的 UUID，不存在重开，行为不变。
- M3-T5 整体生产符合性仍由 Agent D 的最终联合验收单独确认。
