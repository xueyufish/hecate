# M2-T5 Skill 资产包与 Rule of Two 实施记录

## 独立实现范围

- `POST /api/skills/import` 支持旧版 Markdown 和标准 ZIP。ZIP 必须由租户工作区编辑者导入。通过同入口的 `skill_id` 查询参数导入同名资产的新版本。共享内置 Skill 使用的零 UUID 命名空间继续沿用既有读取规则。
- ZIP 在内存中校验。必备 `SKILL.md`；可选 `scripts/`、`references/`、`assets/`。导入检查根目录、路径成分、文件类型、大小和数量、重复与大小写碰撞。服务端记录资源摘要和完整 ZIP 摘要。工具声明只收窄 Agent 已有权限。
- 复用现有 `ObjectStorage`、`SkillPackageReference` 和 `SkillVersionService`。对象按工作区、Skill 和包摘要寻址，写入后校验回读，再登记版本。对象存储失败时事务回滚。数据库提交失败或被中断时，可能保留一个无版本引用的完整对象，供相同摘要重试复用。并发或历史版本可能引用同一对象，因此错误路径不主动删除它。
- Agent 版本清单和任务 Skill Catalog 分别保存包摘要，配置快照仍独立计算摘要。恢复使用历史版本。读取前验证存储绑定和内容。受管包的模型目录仅呈现摘要信息，激活才返回正文，脚本内容仅供 Sandbox。兼容入口继续服务旧文本。
- 提交、发布及 Agent 版本回滚检查已有 Skill 闭包和已授权工具。发布先完成门禁，再写回执和发布指针。运行时在 Deep Agents、Controller 和交互入口检查装配后的能力，在 Skill 激活和恢复时复查。未建可信能力描述的已注册外部工具保守按三类能力处理。现有未接执行器的 custom 工具不计为可达。
- Child Run 检查父任务冻结配置及目标默认部署版本，并应用已有工具收窄。子运行输入按不可信处理。Offload 读取按不可信及机密数据处理。任务注册的读写能力仍经既有审批和撤权链派发。
- 提供 `SkillScriptExecutor` 作为 M3-T1 消费端。校验工作区、Skill 版本、摘要、脚本路径和动作关联，按商定接口转发 `ApprovedSkillBundle`。仅允许标准库 Python，隔离未验证时拒绝。

## 验收结果

| 条目 | 独立阶段证据 |
| --- | --- |
| A01 | 标准 ZIP 经真实导入 API 归档。内存存储与真实 MinIO 分别通过。 |
| A02 | 越界路径、保留名称、大小写碰撞、符号链接和缺少 `SKILL.md` 的包被拒绝。 |
| A03 | 更改脚本和引用内容后完整摘要改变，配置摘要可以保持一致。 |
| A04 | 包读取、脚本请求和导入替换使用工作区绑定。专项覆盖异租户读取及脚本拒绝。 |
| A05 | Agent 版本记录完整包摘要。替换、回滚后原包仍可访问，历史加载验证原始对象。已有 Controller 恢复用例通过。 |
| A06 | 目录不呈现正文及脚本。激活后加载正文，支持资产包和旧版文本并存。 |
| A07 | 隔离缺失、版本或摘要不符、路径无效时拒绝。真实 Docker 联合专项通过。 |
| A08 | 危险组合在 Agent 提交和发布处被拒绝。 |
| A09 | 动态 Skill 激活合成第三种能力、追加外发工具后的装配拒绝和真实脚本端到端专项通过。 |
| A10 | Child Run 已接入父子能力合并检查，现有 Child Run 回归通过。共享产物读取和写入并存的负例在装配门禁通过，跨入口产物传递待联合验收。 |
| A11 | 读写分段的装配门禁正例与现有隔离子任务回归通过。分段流程的端到端数据隔离仍待联合验收。 |
| A12 | 对旧版危险快照执行 `force` 发布被拒绝。发布指针未移动，未生成成功回执。 |
| A13 | 现有 M2-T3 权限链回归通过。真实连接器的对象、字段和目的地变更重判待 M3-T1 接线后验证。 |
| A14 | M2-T3、Kill Switch、Child Run 和发布回执回归通过。真实联合回归待执行。 |
| A15 | 旧版 Markdown 导入、Skill 版本及加载测试通过。 |
| A16 | 真实 MinIO、Docker 与 T0 Gateway 的联合专项验证了 S02 能力组合和 S03 隔离。 |

## 实际检查

以下测试由仓库的 Python 3.12 独立环境通过 `scripts/dev.py test … -q` 执行。除另列的 MinIO 专项外，使用本地测试夹具。计数含重复运行的测试时分组记录。

| 分组 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| Skill 版本、包引用、依赖及 M2-T5 内存专项 | 54 | 0 | 0 |
| Agent 版本、发布回执、Skill API 与 Provider Registry | 89 | 0 | 0 |
| Controller Skill Catalog、Skill Binding、Child Run 与层边界检查 | 122 | 0 | 0 |
| 最后一次运行装配修改后，重验 Controller Skill 与 Harness 权限链 | 43 | 0 | 0 |
| Skill 服务和 Skill Registry | 107 | 0 | 0 |
| M2-T3 主权限链、Harness 权限链和 Kill Switch 准入及跨入口 | 100 | 0 | 0 |
| M2-T5 专项，启用临时真实 MinIO | 11 | 0 | 0 |

`scripts/dev.py check all`、`scripts/dev.py hooks check` 和 `git diff --check origin/main` 通过。真实 MinIO 由本机 Docker 启动并在测试后停止。脚本端的 Stub 只验证消费者契约。上述表格记录 M3-T1 合入前的独立阶段；联合验收见下节。

主要命令如下，MinIO 专项使用同一测试文件并额外设置 \`HECATE_M2T5_TEST_MINIO\`、\`HECATE_M2T5_TEST_MINIO_USER\`、\`HECATE_M2T5_TEST_MINIO_PASSWORD\`。

\`\`\`powershell
$p = '.venv/Scripts/python.exe'
& $p scripts/dev.py check all
& $p scripts/dev.py hooks check
& $p scripts/dev.py test tests/test_tools/test_skill_package_governance.py tests/test_tools/test_skill_versioning.py tests/test_tools/test_skill_version_packages.py tests/test_tools/test_skill_dependency.py -q --tb=short
& $p scripts/dev.py test tests/test_api/test_agent_versioning.py tests/test_api/test_agent_publication_receipt.py tests/test_api/test_skills.py tests/test_api/test_skills_provider_registry.py -q --tb=short
& $p scripts/dev.py test tests/test_layering_domain.py tests/test_execution/test_controller_skill_catalog.py tests/test_execution/test_controller_skill_binding.py tests/test_execution/test_agent_child_run.py --tb=short -q
& $p scripts/dev.py test tests/test_execution/test_controller_skill_catalog.py tests/test_execution/test_controller_skill_binding.py tests/test_execution/test_harness_policy_chain_m2t3.py -q --tb=short
& $p scripts/dev.py test tests/test_services/test_skill/ tests/test_skill_registry/ -q --tb=short
& $p scripts/dev.py test tests/test_core/test_policy_chain_m2t3.py tests/test_execution/test_harness_policy_chain_m2t3.py tests/test_execution/test_kill_switch_admission.py tests/test_execution/test_kill_switch_cross_surface.py -q --tb=short
& $p scripts/dev.py test tests/test_tools/test_skill_package_governance.py -q --tb=short
git diff --check origin/main
\`\`\`

## M3-T1 联合验收

#452 合入后，新的交付分支基于 \`47f7fe928e5773e4d60423dd34f58cbc2acf9947\`。Controller 与 Deep Agents 仅为冻结工具面显式授权的 \`execute_skill_script\` 公布脚本工具。Skill 激活返回可引用的版本、包摘要和脚本路径。在派发前，RuntimePort 从任务冻结目录重新验证脚本、版本、摘要与当前能力组合，并将已验证的包交给现有 Sandbox 端口。脚本的 Gateway 工具取包声明与运行工具面的交集，业务参数、接收端和释放字段继续由 T0 连接器核验。只有在已验证的受控读取路径中才按受限能力计算，开放外发仍参与 Rule of Two。

- 在真实 MinIO 下执行资产包专项，13 通过，0 失败，0 跳过。联合用例经导入、发布、冻结目录和生产 RuntimePort 进入真实 Docker，再经 T0 Gateway 请求本地测试服务。容器只见 loopback，不继承测试宿主环境变量。Gateway 只释放获准字段。篡改摘要在执行前被拒绝，额外开放外发使组合拒绝。
- M3-T1 Sandbox/Gateway 专项 18 通过，0 失败，0 跳过。Controller 目录、绑定、Harness 权限链和层边界 68 通过，0 失败，0 跳过。REST 写入、Harness 恢复和交互编排回归 27 通过，0 失败，0 跳过。
- 使用本地参考读端点验证生产 Gateway 实现。具名业务系统写入、凭据与回执仍依赖各业务接入的实际授权配置。完整 pytest 和平台矩阵由替代 PR 的 CI 验证。
