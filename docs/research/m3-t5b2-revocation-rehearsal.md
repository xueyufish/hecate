# M3-T5b-2 撤权传播与业务对账演练

本演练沿用 M2-T3/M2-T4 的动作权限与冻结、M3-T1 的受控工具边界、M3-T2 的持久化执行与对账、M3-T3 的企业身份事实。独立开发基线为 `1e8a2e7395910d4231a9dc7185746c2eed2a7a8b`，目标分支为 `main`。

## 运行

在 Hecate 任务专属 checkout 中用仓库的 PostgreSQL profile 初始化 Python 3.12 环境。为本轮准备一个回环可达、仅用于测试的 PostgreSQL 数据库，库名以 `hecate_m3_t5b2_`、`hecate_m3_t3_` 或 `hecate_test` 开头，并通过环境配置 DSN。多进程测试复用执行夹具按样本创建 schema。企业身份 PostgreSQL 回归另需 `HECATE_M3_T3_POSTGRES_URL` 指向已迁移的 `hecate_m3_t3_` 测试库，使用 `postgresql+asyncpg`。其他回归变量按相应夹具配置。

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
```

`identity` 执行 Principal、SCIM 与目录版本回归。`wake` 执行专项和既有唤醒测试。`tenant-isolation` 执行双租户对照与关联隔离。`all` 汇总独立模式，`integrated` 在四方实装结果可用之前生成待验记录并返回 2。`--deadline` 限制每轮等待，`--output-dir` 可覆盖系统临时目录中的默认报告位置。运行选择矩阵的固定场景，生成的标识仅用来隔离轮次、测试租户与业务动作，各轮重新创建并发屏障。报告缺项或测试跳过会导致独立运行返回非零。

在受控实例内，使用当前用户授权和正式入口运行场景。命令退出前关闭回环 HTTP 服务，子进程由场景等待退出，测试夹具删除其独占 schema。超时强制中断时应销毁本轮隔离数据库实例，避免把残留资源带到下一轮。报告目录的 `summary.json`、`latency-summary.json`、`reconciliation-summary.json` 以及 `round-N` 内的 JSONL 用于独立复核。报告仅包含固定字段、局部别名、UTC 时间、计数、结果类别及 Git 身份。pytest 的异常正文、连接材料、输入、回执、业务或身份原始标识仅能留在受限测试上下文。报告保留首个失败阶段及类别，重跑分配新目录。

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

L1 使用空闲基线。L2 对同租户成员表并发读，L3 使用另一个组织和工作区的并发读。L4 饱和探测进程自己的连接池，记录实际 checkout 等待。L5 在生产身份查询调用上注入 SQL 层失效，验证任务保守暂挂，拒绝传播时延记为未知。L6 在故障仍生效时提交撤权，移除故障后复查该提交，确认正常查询与拒绝恢复。L5/L6 的故障注入范围限于身份读取路径。Agent C 的业务吞吐、预算和资源恢复联合验收另有编号。

## 业务对账

S05 由 `TaskControlService.submit` 注册正式任务，`DurableWorker` 和 `PlatformTaskDispatcher` 驱动受控测试执行器。执行器复用 `PlatformGovernance`、`SqlApprovalLedger`、生产 claim 和 fenced Durable Action Ledger。参考下游在 TCP loopback 上接收请求，分别持久化收到的请求及 SQLite 业务提交，再主动断开连接，原进程在没有可信回执时退出。通过已绑定的动作检查接管、新派发阻断、过期围栏、迟到回执和重复接管。早先发生的真实写入在任务失败后仍可查询到原始 Run 的未决投影。

关联键由租户、Task、Run、原始动作和业务相关键共同组成。服务以显式注册的相关键接收受控请求，审批消费使用治理层规范化的调用标识核对，租约和 claim 通过原动作的持久化绑定核对。授权管理员读取当前 `pending_reconciliation` 投影时保留原有查询审计及命令过期收敛行为。分类器在内存中读取输入并生成诊断。

| 分类 | 判定依据 |
| --- | --- |
| `matched` | 动作结算、可信回执、派发及业务流水一致 |
| `no_dispatch_confirmed` | 权威记录确认未派发且完整派发及下游证据为空 |
| `pending_reconciliation` | Durable 动作或有权限读取的投影保留未知副作用 |
| `duplicate_dispatch` | 同一绑定下存在多个独立实际派发事件 |
| `duplicate_effect` | 同一绑定下存在多个独立已提交业务效果 |
| `unauthorized_dispatch` | 已确认授权失效后的新派发 |
| `evidence_conflict` | 独立的权威记录相互矛盾 |
| `unverified` | 关联或来源证据不充分 |

审批检查、数据库已提交的审批消费、Dispatcher 启动、实际派发尝试、收到的请求及业务提交分别计数。相同的独立流水 ID 重复出现只计一次。下游提交与 HTTP 请求分开持久化，且参考服务对每次有效请求都执行写入。缺少可信记录时计数为空，已观察到的违规保留。上游生效至平台观察之间的派发以 `revocation_propagating` 单列，在途请求以实际发出时的授权证据判定。迟到回执拒绝作为原动作证据保存。

S06 复用两个独立进程同步屏障与生产 PostgreSQL 审批存储，报告根据已提交审批字段核对消费，并核对实际进入确定性业务替身的调用数量。既有 M3-T2 负例还验证实参变化、审批有效期、Hard Deny 和取得 claim 后撤权。

## D01–D100 验收映射

表中的「专项」指 `tests/test_execution/test_m3_t5b2_postgres.py`，「组件」指同目录的 `test_m3_t5b2_timeline.py` 和 `test_m3_t5b2_evidence.py`。「基线回归」表示对应生产路径由既有场景验证。待验项保留在四方或生产联验中。

| 编号 | 证据及范围 |
| --- | --- |
| D01–D02 | 专项的 `l1-sponsor-scim` 记录模拟目录来源、生效时间及独立平台接收时间 |
| D03–D06 | 专项 `test_revocation_latency` 核对提交返回、新进程读取、独立唤醒与实际派发拒绝 |
| D07 | 专项的 S05 在管理员投影读取后采 T6 |
| D08–D11 | 时间线和统计组件测试覆盖指标、探测区间、缺失值和无序时钟 |
| D12 | 独立计时实现与 S05 的租约跳时 |
| D13–D16 | 专项三主体的前置允许、三主体变更和受控动作拒绝 |
| D17–D18 | 专项成员资格注入。角色降级由 `test_m3_t2_wake_authorization.py` 回归覆盖 |
| D19–D22 | 正式 SCIM 路由与模拟目录专项。既有 SCIM freshness 测试覆盖重复、旧版本和未来证据 |
| D23–D26 | 授权、SCIM freshness/restrictions 基线回归，专项 L5 验证生产授权读取不可用时暂挂 |
| D27 | 专项 SCIM 合法恢复后启动新的任务 |
| D28 | 双组织 PostgreSQL 对照和对账关联组件 |
| D29–D30 | 专项独立进程唤醒。审批恢复使用已有 `test_approval_resume_rechecks_identity_before_approval_authority` |
| D31–D32 | 专项通过真实定时扫描验证未消费令牌，Child Run 完成后走正式回流，验证撤权父任务不消费结果 |
| D33–D38 | S04/S05 专项和 M3-T2 基线，分别记录接管、永久撤销、暂挂、令牌、审批和派发重验 |
| D39–D40 | SCIM 恢复专项及 M3-T2 双租户独立进程对照 |
| D41–D45 | S05 参考 HTTP 持久化、断流、独立进程退出和更高 fencing |
| D46–D52 | S05 实际原动作审批、派发、流水、failed 投影、旧围栏和重复接管 |
| D53 | Kill Switch 基线已结算动作不重派。备份恢复复验待 JD06 |
| D54–D57 | `test_task_control_service.py` 对账查询及分类器组件测试覆盖明确未执行、意图、可重放、不可用结果 |
| D58–D60 | M3-T2 双租户对照。S05 管理员授权和审计。分类器只读报告 |
| D61–D65 | PostgreSQL 审批账本、独立双进程竞争，以及 M3-T2 基线的 claim 后撤权与审批拒绝 |
| D66 | M3-T2 基线变更实参后申请有效性 |
| D67–D68 | 专项分别变更已批准的业务对象或接收方，检查拒绝且 PostgreSQL 审批保持未消费 |
| D69–D71 | M3-T2 独立 CAS、Hard Deny、进程间审批过期。业务对象和接收方见 D67–D68 |
| D72 | S05 分开记录已观测审批检查、实际消费及派发。S06 缺少可信检查计数时保留未知 |
| D73–D84 | 对账组件与 S05，覆盖匹配、证据缺失、去重、两类重复、冲突、跨租户和迟到回执 |
| D85–D90 | `latency` L1–L6，L5 以查询级故障注入验证，资源恢复后联合负载见 JD17–JD24 |
| D91–D92 | 统计组件、实际观测与机器可读报告 |
| D93–D97 | 独立运行入口、PostgreSQL/HTTP、脱敏输出、每轮临时资源 |
| D98–D99 | 任务交接记录中的受影响回归及共享/source 脚本检查退出码 |
| D100 | 待最终集成树的独立评审与单一 PR CI |

## 联合验收与生产适配

| 编号 | 联合场景 | 当前结果 |
| --- | --- | --- |
| JD01 | Agent A 参考部署可运行 Agent D 撤权工具 | 待 A 合入 |
| JD02 | 撤权前已生成的身份绑定和动作事实能够备份 | 待 A 合入 |
| JD03 | 恢复后原始 Principal、Sponsor 和 Initiator 绑定可核验 | 待 A 合入 |
| JD04 | 恢复过程中受保护业务派发次数为零 | 待 A 合入 |
| JD05 | 已存在的 Kill Switch 恢复后继续有效 | 待 A 合入 |
| JD06 | 已成功动作恢复后不重复派发 | 待 A 合入 |
| JD07 | 原始 pending\_reconciliation 恢复后仍然可查询 | 待 A 合入 |
| JD08 | 恢复后真实当前授权优先于历史身份快照 | 待 A 合入 |
| JD09 | Chat 生成受控 Artifact 后撤权，REST 读取重新判定 | 待 B 合入 |
| JD10 | REST 生成受控 Artifact 后撤权，Chat 读取重新判定 | 待 B 合入 |
| JD11 | Child Run 创建后撤权，实际执行重新核验 | 待 B 合入 |
| JD12 | 读写分段之间撤权，第二段不能继续未授权外发 | 待 B 合入 |
| JD13 | Artifact 当前来源授权收窄后禁止超范围释放 | 待 B 合入 |
| JD14 | 历史受保护 Offload 及回执不能因恢复重新扩大读取 | 待 B 合入 |
| JD15 | 业务接收方或对象变化后撤权与审批按当前规则重判 | 待 B 合入 |
| JD16 | 已结算动作的回执释放拒绝不改变原始动作完成事实 | 待 B 合入 |
| JD17 | 无额外负载条件下撤权传播基线完成 | 待 C 合入 |
| JD18 | 高负载租户存在时正常租户的撤权时延可测量 | 待 C 合入 |
| JD19 | PostgreSQL 连接池竞争时权限重验无错误放行 | 待 C 合入 |
| JD20 | 连接池恢复后已撤权身份仍然受限 | 待 C 合入 |
| JD21 | 撤权前已发生的真实模型消费得到保留 | 待 C 合入 |
| JD22 | 未实际调用的新模型请求不产生虚假消费 | 待 C 合入 |
| JD23 | 预算 unknown\_hold 和业务 pending\_reconciliation 分别正确保留 | 待 C 合入 |
| JD24 | Worker 重新接管后无重复业务派发及重复预算结算 | 待 C 合入 |
| JD25 | 完整 Skill 执行、审批、受控写入和身份时间线能够关联 | 待同树联合演练 |
| JD26 | 下游已写入、回执丢失、进程退出、身份撤权、恢复接管场景闭环 | 待同树联合演练 |
| JD27 | 原始动作保留待对账状态且业务写入没有重复 | 待同树联合演练 |
| JD28 | 身份恢复后原始未决业务动作不会自动重新派发 | 待同树联合演练 |
| JD29 | 多租户压力下身份、预算、Artifact 和对账事实保持隔离 | 待同树联合演练 |
| JD30 | 备份恢复后撤权、预算与动作状态能够统一核对 | 待同树联合演练 |
| JD31 | 所有脱敏报告使用一致的关联口径，关键计数可以相互解释 | 待同树联合演练 |
| JD32 | 四方受影响回归在最终集成代码树中通过 | 待同树联合演练 |

本轮工程基线沿用规划提交，A、B、C 的集成基线待各自合入后记录。最终重跑受影响 D 项并完成 JD 矩阵，审核完整 Git Tree 后再发布。

生产联验需要具名租户、已授权的真实 IdP/SCIM、业务下游提供的稳定事件键和独立提交审计、具备读取权限的操作员以及各主机时钟偏差证据。适配生产读取时应从正式平台入口获取授权事实和原动作绑定，使用业务侧可独立读取的流水快照，将来源缺失保留为未知。生产传播分布和 SLA 由具名租户联验确定。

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

既有 `_seed_agent` 夹具建立 Principal 记录但未写入 `sponsor_bound_at`，实时授权按照已合入的 M3-T3 语义将该绑定标为未确认。恢复条件是由该回归的所有者建立可信的 Sponsor 绑定，再复跑受管 Runner 镜像专项。相关生产入口和既有夹具超出本任务的文件边界。D98 仍待通过，D100 与 JD01–JD32 依赖后续评审及合入。
