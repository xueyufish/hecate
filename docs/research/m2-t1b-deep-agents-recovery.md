# M2-T1b · Deep Agents 受控动作与持久恢复验证记录

## 测试环境

- Python 3.12，使用仓库锁定的 Deep Agents 0.7.49、LangGraph 1.3.3 和 langgraph-checkpoint 4.3.2。
- 真实 SDK 图由确定性模型回调驱动。宿主集成测试在同一 Python 进程内重建 adapter、gateway、租约与 SQLite 文件连接。
- 下游使用 loopback HTTP 服务，在处理请求时把记录追加到内存列表。连接可在发送回执前断开。该列表用于观察请求次数。

## 已观察到的行为

| 场景 | 证据 |
| --- | --- |
| 固定配置摘要 | `test_recovery.py::test_same_config_yields_identical_digests_across_processes` 在独立 Python 进程核对规范化摘要。 |
| 检查点读取与续跑 | `test_checkpoint.py` 覆盖原线程续跑、初始消息去重、父引用和待提交写入往返，以及损坏、不兼容格式和绑定冲突的拒绝行为。 |
| 审批回调挂起 | `test_deepagents_governed_recovery.py::test_approval_wait_releases_and_a_new_worker_resumes_once` 中，挂起时下游收到 0 次请求。替换同进程内的 worker 对象并传入测试批准值后，原 Run 的下游请求总计 1 次，动作账本记录 `succeeded`。审批状态与等待来自测试回调和内存列表。 |
| HTTP 回执丢失 | `test_deepagents_governed_recovery.py::test_write_effective_receipt_lost_blocks_redispatch_and_stays_visible` 在原 Run 保留检查点后重建 worker，HTTP 请求总计 1 次，恢复新增请求 0 次。原 `execution_id` 的账本记录为 `outcome_unknown`，且 `pending_reconciliation` 为真。 |
| 撤权与审批配置 | `test_restored_batch_rechecks_current_policy` 验证原 Run 中待执行动作恢复时收到当前拒绝策略后，HTTP 请求仍为 0。审批门禁缺失、等待记录器缺失或审批结果无效时，相关回归用例也观察到 0 次请求。 |
| 前序动作投影 | `test_task_control_service.py::test_pending_reconciliation_keeps_predecessor_actions_visible` 单独覆盖后继 attempt 出现后前序未决动作的查询。 |
| 租约与 Offload 单测 | 已接受决策的旧 fence 提交被拒。顺序写入测试拒绝预设的旧纪元。Offload 单测覆盖内存存储适配、读授权、摘要及错误处理。 |

## 返工及复评证据

| 场景 | 证据 |
| --- | --- |
| 写纪元绑定租约 | SQLite 用例验证携带旧 fence 的写入被拒。迟到的待写入保留在原检查点，并保留新检查点和同批的其他待写入。 |
| 检查点凭据 | SQL 改写验证过滤后的正文与摘要一致。解码后的 LangChain 消息及待提交消息验证 Bearer 值已替换，消息仍保持原类型。 |
| 检查点写入不丢失 | LangGraph 的 `aput_writes` 与同检查点的 `aput` 保存并发重叠。`HecateCheckpointSaver` 现以在途保存事件等待行提交后重读，仍无行时响亮抛错，不再静默丢弃任务写入（此前恢复进程会丢失模型与工具消息，复现为双进程恢复用例的偶发失败）。 |
| 原动作引用 | 新提案首次派发前保存原动作引用。承接用例验证一个原动作最多分配给一个后继提案，变更参数及额外提案被拒。两个同工具同参数原动作（一个已完结、一个待审批）按账本状态逐次关联：未决项先派发、已完结项回执重放；`harness_pending_actions` 持久化 `bound_call_id` 绑定标记，重放的后继落在相同绑定上。双进程实验三覆盖授权组（各派发一次）与撤权组（撤权项拒绝、证据保留）的业务写入计数与操作员对账视图。 |
| 不同 durable 后继 Run | B25 用例验证允许时读取回执、当前策略拒绝时回执不披露，两组均无新增 HTTP 请求。B26 用例验证原未知写入仍待对账。 |
| 审批与补件 | 本地账本校验任务、工具及参数摘要。撤销、过期、参数不匹配和账本异常的回归均观察到零派发。审批判定带 `consumed_by_invocation_id` 条件消费（`consume_local_approval`）：同一动作重试复用原消费决定，账本键内嵌原执行 id，其他动作无法借用。双进程用例覆盖已认领的有效租约释放后，由新 Worker 重提原幂等键并续办，以及两份补件正常情况下按序到达。 |
| 绑定补件的退出恢复 | 补件绑定后，投递进度（含消息与已送达修订 id）持久化在运行记录 `input_delivery`，恢复期保持 `resuming` 状态；运行记录 `save_sync` 改为合并 detail，不覆盖认领的租约 fencing 事实。崩溃注入回归：绑定后首次投递前退出、两份补件之间退出，均由新 Worker（接管 `resuming` 认领）按序续投，两份补件各到达一次，业务写入仍恰好一次。 |
| 压缩与 Offload | 独立 Worker 的受管模型调用实际触发压缩并记录用量。第一个写入外置大结果，第二个写入在审批前挂起。新 Worker 续办原 Run，从恢复后的模型输入取出受控引用，独立读取进程逐次验权并核验内容摘要与来源标记。下游请求在挂起前和续办后各新增一次。 |

上一轮隔离 PostgreSQL 19 的迁移套件 22 项通过，覆盖 `003_harness_run_record` 的空库升级、重复升级和结构漂移。

## 本轮（第 6 轮返工）新增验收

- 真后继 Run 接管：平台将任务改链到后继 Run（`apply_task_state` 的 `event_run_ref`）后，后继以 `adopt_original_run` + 新调用 ID 逐次关联两个同参数原动作——未决项在原动作自己的审批与执行 ID 下派发一次，已完结项回执重放；首次采用以已接受决策的动作顺序区分候选，持久化采用次序后，账本状态变化或 SDK 生成新调用 ID 都保留原绑定。普通动作账本仍校验任务当前 Run。专用采用路径重验任务、后继链接、原动作引用和活派发租约，对其他链接保留 B26 待对账语义。未知结果保留：`test_true_successor_keeps_unknown_outcome_evidence` 验证 outcome-unknown + 待对账证据在二次接管后保持、零重派发。
- 审批引用锚定原动作所属 Run：`_approval_ref` 按动作身份（原 Run）取键，后继读取并消费操作者对原动作的同一判定，不再以自己的 Run 铸新键。
- 补件投递的提交间隙：适配器将平台输入修订 ID 写入 SDK 消息 ID，恢复时沿持久检查点父链核验快照和增量写入。已进入线程的修订续跑原轮次，尚未进入的修订按序投递。双进程实验覆盖正文相同的两份修订和补件轮次触发新审批时的退出接管。运行日志在持久化前复用凭据过滤。

## 第 5 轮返工验收（保留）

- 双原动作逐次关联：`test_two_identical_originals_keep_own_approval_and_receipt`（授权组绑定标记、回执与审批行逐动作对账、重放确定性）与 `test_revoked_twin_original_refuses_and_keeps_reconciliation_evidence`（撤权组零派发、证据保留）。
- 审批消费边界：`test_approval_retry_reuses_consumed_decision` 验证已消费判定被同一动作复用且消费绑定不变。
- 绑定补件退出恢复：双进程实验四在绑定后首次投递前与两份补件之间注入 `os._exit`，接管 `resuming` 认领的新 Worker 按序续投、各一次到达；`save_sync` 合并 detail 保留认领 fencing 事实。
- 检查点写入竞态：`aput_writes` 不再静默丢弃并发于 `aput` 的任务写入（等待在途保存后重读，仍缺失即抛错）；双进程实验的偶发恢复丢失随之消除（修复前 8 次内必现，修复后 8/8 通过）。

## 待交付与验收

- 真实 PostgreSQL 和 S3/MinIO 故障覆盖仍待验。强模型五维对照、生产入口迁移及控制器退役由后续工作包跟踪。
