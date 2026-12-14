# 图服账号池开发总览

2026 年 12 月 14 日 · 源码基线 `0f2cdec` · 阶段 0 原型通过，阶段 1 通过本地定向验证

[架构决策](account-pool-architecture.md) · [分批上线与回退](account-pool-rollout.md) · [工程总览](README.md)

| 分册 | 主责 | 实施产物 |
| --- | --- | --- |
| [存储与迁移](account-pool-storage.md) | 数据库开发 | 读写边界、逐行存储、迁移核对、备份及回退工具 |
| [调度与进程](account-pool-runtime.md) | 并发开发 | 本地槽位、持久租约、提交与结算、进程回收和故障验证 |
| [HTTP、管理与验收](account-pool-http.md) | 接口与质量开发 | 路由行为矩阵、暂停接入、排空证据、日志和网关联调 |

## 实施顺序

| 工作 | 前置与交付 | 合并或发布前需要的证据 |
| --- | --- | --- |
| 阶段 0 · 隔离原型 | 固定紧凑 JSON 基线，用合成记录、独立进程、固定时钟和本地上游替身对照 SQLite | 复现五笔已知冲突的时序，证明同身份互斥。原型记录业务规则暂缺项和初步收益。阶段 1 的观测设计可并行 |
| 阶段 1 · JSON 预备发布 | 先把读取、业务写入和排空收尾的行为固定成测试，再接入本机发布控制、维护暂停、脱敏状态及全量耗时 | 正常流量和现有 JSON 可读。持续请求中确认停止接入生效，在途能结算，冻结后业务状态不变。记录可比高峰样本 |
| 阶段 2a · SQLite 读与写 | 固定操作契约及字段核对规则，以此实现兼容版的只读查询、逐行变更、领取、提交意图、结算、管理及维护 | 启用 SQLite 生产写入前，业务调用者都已接入共同的存储和许可校验。按同一组断言比较两种后端。生产兼容版继续使用 JSON |
| 阶段 2b · 调度接入和迁移工具 | 2a 的操作契约固定后可并行。运行时接入锁外领取、取消与子进程。迁移组实现预检、导入、独立对账和恢复 | 至少通过一次真实应用入口走到子进程替身和持久账本的验证。用临时目录演练首次迁移及保留最新写入的回退 |
| 阶段 2c · 兼容版联合验收 | 在同一目标镜像和隔离卷内汇合 2a 与 2b。验证启用 JSON 和 SQLite 两种配置的启动与关闭 | 根据上线方案通过峰值对照、故障注入和写入许可演练。确认回退路径能表达活动及待核对状态，汇总可复现报告 |
| 阶段 3–4 · 切换与观察 | 使用第二次发布验收通过的工件，按上线方案停写、核对及同库放量 | 回退和窗口时间取演练实测。上线后的真实请求、峰值和完整维护周期另出验收记录 |

阶段 2a–2c 是第二次生产预备发布内部的开发顺序。每个改动单独审查。跨模块改动以同一组接口行为与账本断言通过作为联调完成条件。涉及同一调度器或 HTTP 入口的改动顺序合并。实际放行门槛沿用发布方案。 [候选版放行标准](account-pool-rollout.md#候选版放行标准)

## 阶段 0 和阶段 1 本地记录

- 隔离对照分别使用 12 和 64 个合成账号。两档都在模拟持锁 190–250 ms 时重放五个单图编辑。100 ms 预算的五次返回 `429 pool_lock_busy` 对应的容量拒绝，500 ms 预算的五次交付成功。无人工延时的两组均成功。64 账号样本中，JSON 领取约 1.61–1.79 ms，简化的 SQLite 领取约 0.99–1.08 ms。12 账号样本中 JSON 较快。两个独立进程争用同一别名时只有一个领取成功。上游使用本地替身，SQL 原型只覆盖领取和释放。见[复现脚本](../../../scripts/account-pool-prototype.py)。
- JSON 预备版覆盖重启持久状态、鉴权后拒绝新写入、上传和 SSE 断开、已受理任务跨进程写回、延迟回收结算、旧进程未退出时拒绝替换、冻结修订号校验，以及账本租约或结算异常时拒绝冻结。管理查询走原子快照。排空控制须显式启用，并使用与 CLI/MCP 分离的 HTTP 账本。见[发布操作](../../../deploy/README.md#json-账号池的排空与恢复)。
- 直方图在服务重启后清零。普通子进程的启动、执行和退出合计一条耗时。延迟回收发生在父进程回收诊断文件之后时，可能缺少后续子进程样本。旧 JSON 租约只能报告已过期时长，无法从现有字段还原最初领取时间。
- 第一批候选镜像、网关维护响应和代表性生产高峰仍待验收。阶段 2 的业务存储和正式迁移仍待实施。

```sh
PYTHONPATH=. .venv/bin/python -W ignore scripts/account-pool-prototype.py
PYTHONPATH=. .venv/bin/python -W ignore scripts/account-pool-prototype.py --accounts 64
uv run --frozen --no-sync pytest -q tests/test_http_release_{admission,control,store}.py tests/test_http_{accounts,pool_timings,dispatch_lock,dispatch_budget,dispatch_failures,worker_pending,worker_cleanup,managed,managed_usage,leases,edit_deadline,image_sse,image_v2,diagnostics,request_deadline,generate_edit}.py
uv run --frozen --no-sync pytest -q tests/test_http_release_store.py tests/test_http_worker_pending.py tests/test_http_worker_cleanup.py tests/test_http_generate_edit.py tests/test_http_diagnostics.py
CGIMG_IMAGE=cgimg-release-check:local CGIMG_SOURCE_INSTANCE=isolated-source CGIMG_TARGET_INSTANCE=isolated-target CGIMG_MANAGEMENT_KEY_HOST_FILE=/dev/null docker compose -f deploy/compose.yml -f deploy/compose.management.yml config --quiet
git diff --check
```

两档原型通过。首次合并回归通过 287 项。补入子进程启动检查后，直接相关的 48 项回归通过。Compose 配置和差异检查通过，已跳过全量套件。

## 跨模块契约

| 边界 | 实现与验收要求 |
| --- | --- |
| 进程启动与存储选择 | 同一实例的 API、维护、worker 指向同一已授权的后端及账本。子进程启动校验实参、后端、账本标识和许可一致。路径和许可均不能由图像或管理请求决定。SQLite 缺库、错库和状态不明时停止派发。CLI/MCP 使用独立存储，旧工具若实际共享路径则先纳入冻结 |
| 请求受理与停写 | HTTP 受理与进入排空使用同一状态边界。已受理任务按原截止收尾。冻结前核对上传、排队、预留、普通和托管子进程、维护进程、发送、管理提交及收尾写入均已归零。关停结果为失败时停止切换。只有已隔离且没有存活写入者的持久未决记录可以随账本迁移 |
| 选池与执行 | 本地执行槽由调度器持有。SQLite 候选查询和领取在调度条件锁外。领取原子验证账号与全部规范别名、期限、版本和资格。有界重试仅在原预算内进行。成功领取后仍须复核取消和整单截止，才能批准执行 |
| 提交与收尾 | 每次生成各有唯一的租约和尝试 ID，普通和托管路径遵循相同约束。提交意图只授予原执行者一次发送权。恢复进程发现旧意图时继续核对原尝试。演练意图已落盘但未发送，以及已发出但未收到回包，分别核对外部替身调用为零次和一次。准备补派只依据可安全重试条件与持久状态。一张图结算失败时保留其他已确认图片 |
| 结果与计数 | [诊断通道](../../../src/cgimg/http_diagnostics.py#L60)当前会生成临时尝试 ID。新库应从领取开始保存尝试 ID 并在诊断处沿用，避免被重新生成的值覆盖。网关请求号只用于关联。该机制不能对两个独立 HTTP 请求去重。扣额、托管成功用量、图服构造的图片和网关实收张数各按自己的证据计算 |
| 失败分类与发布许可 | 存储竞争、容量不足、账本故障和维护拒绝有独立的内部原因。正常流量沿用现有公开错误。维护期响应按接口分册联调。许可、当前模式和运行账本无法核对时保持冻结，由发布工具依据演练过的路径恢复 |

### 改造时先固定的代码边界

1. **配置和注入。** [应用工厂](../../../src/cgimg/http_api.py#L339)统一解析运行配置。[构造应用](../../../src/cgimg/http_api.py#L141)与[调度器](../../../src/cgimg/http_dispatch.py#L332)仍能注入本地替身。测试显式设置执行槽、批宽、排队和版本开关。构造器默认批宽 4，工厂默认 1，[Compose](../../../deploy/compose.yml#L22)的默认执行槽 128 也不同于本次对照选择的 4。保持[一个 HTTP 进程](../../../Dockerfile#L20)。
2. **一次领取只有一个所有者。** 现有 [run_image](../../../src/cgimg/http_dispatch.py#L246) 先尝试托管领取，普通路径在 [\_run_legacy](../../../src/cgimg/http_dispatch.py#L270) 领取。改用调度器预领的 SQLite 路径要向后传递已确认的租约，后续只核对原记录。测试一次派发只产生一个尝试，已取消的预领没有子进程和外部调用。
3. **存储与业务分工。** 存储层负责一致读取、条件写、冲突和持久化。复用现有的[资格判断](../../../src/cgimg/http_capacity.py#L99)、[管理校验](../../../src/cgimg/http_managed_schema.py#L61)与[用量投影](../../../src/cgimg/http_managed_usage.py#L251)。SQL 筛选可缩小候选集，必须在固定输入下与既有规则逐条核对。HTTP 层不拼接 SQL，数据库事务中不发送响应。
4. **比较差异。** 每项对照记录输入、旧版结果、候选结果和差异依据。单列旧版过期回收、撤销后未决保护、纯读查询、启动时缺库及维护期拒绝这几类有意变化。其余差异在迁移前逐条解释。保留文件锁的 JSON 回归，给数据库增加同一行为的多连接或多进程用例。

## 功能追踪清单

四份开发文档共索引基线的 56 个 HTTP 测试模块。下表和分册给出已有用例与需要补齐的场景。索引只说明有可查的回归入口，实际通过情况由实现者在每个变更中填写。

| 需保留或验证的能力 | 代码入口与回归参照 |
| --- | --- |
| 生图、编辑、模型列表、鉴权、v2 开关、JSON/SSE、尺寸、格式、动画和超分 | [HTTP 入口](../../../src/cgimg/http_api.py#L241) · [上传解析](../../../src/cgimg/http_edits.py#L133) · [基础接口](../../../tests/test_http_api.py) · [两版协议](../../../tests/test_http_image_v2.py) · [SSE](../../../tests/test_http_image_sse.py) |
| 队列与线程余量、单图和多图、续批补派、四图试验、部分交付及截止 | [首派和续批](../../../src/cgimg/http_dispatch.py#L443) · [四图分组](../../../src/cgimg/http_dispatch.py#L540) · [容量](../../../tests/test_http_capacity.py) · [重试预算](../../../tests/test_http_dispatch_budget.py) · [批次结果](../../../tests/test_http_batch_outcomes.py) |
| 普通账号 ID、别名互斥、租约、定向冷却、进程写回与旧格式 | [账号文件](../../../src/cgimg/http_accounts.py#L75) · [普通租约](../../../src/cgimg/http_leases.py#L40) · [账号回归](../../../tests/test_http_accounts.py) · [并发领取](../../../tests/test_http_leases.py#L125) |
| 托管命令重放、版本检查、撤销与取消、维护、额度周期、用量流水和累计 | [管理命令](../../../src/cgimg/http_managed.py#L80) · [维护](../../../src/cgimg/http_maintenance.py#L21) · [托管结算](../../../src/cgimg/http_managed_usage.py#L184) · [管理回归](../../../tests/test_http_managed.py) · [累计值](../../../tests/test_http_managed_counter.py) |
| 普通及托管进程退出、已提交但结果未知、延迟回收和结算失败 | [普通子进程](../../../src/cgimg/http_dispatch.py#L270) · [延迟回收](../../../src/cgimg/http_worker_cleanup.py#L121) · [退出测试](../../../tests/test_http_worker_cleanup.py) · [未决收尾](../../../tests/test_http_worker_pending.py) |
| 子进程接收编辑图片、同一次生成的结果恢复、额度或鉴权明确拒绝后的补派、GIF 原图和超分失败 | [编辑 IPC](../../../tests/test_http_generate_edit.py) · [结果恢复时限](../../../tests/test_http_recovery_deadline.py) · [鉴权补派](../../../tests/test_http_auth_reselection.py) · [拒绝证据](../../../tests/test_http_rejected_stream.py) · [GIF](../../../tests/test_http_web_gif_stream.py) · [超分](../../../tests/test_http_upscale_slots.py) |
| 就绪、管理查询与分页、冻结只读、文件隔离、迁移与写入许可 | [就绪](../../../src/cgimg/http_api.py#L225) · [管理 GET](../../../src/cgimg/http_management_api.py#L131) · [正式切换](account-pool-rollout.md) · [数据核对与测试](account-pool-storage.md) |
| 脱敏日志、原因聚合、端到端张数、网关与 CLI/MCP 边界 | [日志白名单](../../../src/cgimg/http_event_log.py#L24) · [归档复盘](../../../src/cgimg/http_error_report.py#L106) · [事件回归](../../../tests/test_http_request_logging.py) · [双版联调](api-migration.md#双版适配与离线联调) · [CLI](../../../tests/test_cli.py) · [MCP](../../../tests/test_server.py) |

### 共用组件的定向回归

仅在开发触及对应路径时加入下列用例。用于确认存储与调度变化没有破坏已在使用的图片能力。

| 改动涉及 | 额外回归参照 |
| --- | --- |
| 普通账号提示、托管预检拒绝、重选与扣额 | [账号提示](../../../tests/test_http_account_hints.py) · [预检终态](../../../tests/test_http_preflight_terminal.py) · [鉴权结算](../../../tests/test_http_auth_settlement.py) · [额度终态](../../../tests/test_http_image_quota.py) · [额度预检](../../../tests/test_http_quota_preflight.py) · [身份一致性](../../../tests/test_http_quota_identity.py) |
| 生成和编辑参数、模型行为、本地超分 | [请求校验](../../../tests/test_http_image_validation.py) · [生成处理](../../../tests/test_http_generate.py) · [模型行为](../../../tests/test_http_web_models.py) · [超分](../../../tests/test_http_upscale.py) |
| 编辑上游上传、原图下载、原尝试轮询 | [编辑上传](../../../tests/test_http_generate_edit_upload.py) · [GIF 原图](../../../tests/test_http_web_gif.py) · [GIF 下载](../../../tests/test_http_web_gif_download.py) · [结果轮询](../../../tests/test_http_image_poll.py) · [轮询重试](../../../tests/test_http_image_poll_retry.py) |
| 请求关联、进程诊断、错误归档、轮询和终态证据 | [请求关联](../../../tests/test_http_image_trace.py) · [进程诊断](../../../tests/test_http_diagnostics.py) · [归档](../../../tests/test_http_error_archive.py) · [轮询证据](../../../tests/test_http_poll_trace.py) · [终态证据](../../../tests/test_http_turn_evidence.py) · [终态失败](../../../tests/test_http_turn_failure.py) |
| 图片输出校验、双版错误语义与历史日志兼容 | [输出校验](../../../tests/test_http_image_output.py) · [已知错误与兜底](../../../tests/test_http_result_errors.py) · [v1 兼容](../../../tests/test_http_api_migration.py) · [个案归因](../../../tests/test_http_error_case.py) · [轮转日志报告](../../../tests/test_http_error_report.py) |

### 复核直接读写入口

基线中，以下六个模块共 19 处显式调用 `_save_all`。这是源码位置数，同一操作可能有多个写入分支。实施时按操作逐一标记为保留 JSON、已接入新库或已退役，并补上对应测试。接口或进程开发者还须核对间接调用方和外部导入工具。

| 模块 | 需核对的写入 |
| --- | --- |
| [http_accounts.py](../../../src/cgimg/http_accounts.py#L75) | 读取时旧格式升级、选池补 ID、定向冷却、普通 worker 保存 |
| [http_leases.py](../../../src/cgimg/http_leases.py#L40) | 普通领取和释放 |
| [http_managed.py](../../../src/cgimg/http_managed.py#L80) | 管理命令与回执变更 |
| [http_managed_lease.py](../../../src/cgimg/http_managed_lease.py#L60) | 生成和维护领取、释放、提交意图和版本条件写回 |
| [http_managed_outcome.py](../../../src/cgimg/http_managed_outcome.py#L63) | 验证、维护、生成前额度核对、结果与失败记账 |
| [http_managed_usage.py](../../../src/cgimg/http_managed_usage.py#L184) | 收尾、用量结算和相应状态变更 |

可在仓库根目录重查现有调用和回归索引。新增存储入口、间接导入或测试文件时，先补全上表或对应分册。第二条命令列出还没有链接到四份开发文档的 HTTP 测试模块。

```sh
rg -n '(_read_all|_save_all|_locked)\(' src/cgimg/http_*.py
for test_file in tests/test_http_*.py; do rg -q -F "(../../../$test_file" docs/specs/2026-12-13-image-refactor/account-pool-{development,storage,runtime,http}.md || printf '%s\n' "$test_file"; done
```

### 联调验收样例

| 在本地替身中设置的故障 | 从真实调用入口独立核对 |
| --- | --- |
| 一笔普通编辑在子进程返回前断开，随后进程正常退出但输出为空 | 读取原尝试证据。若可能已发送且结果未知，重启后保持隔离。若确认已经扣额，只记一次。HTTP 计数与进程槽位分别按各自终态归还 |
| 托管多图已成功一张，下一张等待存储时到达整单截止 | 已确认的一张继续交付。截止后不启动新任务。v1 不加摘要，v2 部分摘要与同一派发结果相符。按真实输出核对 JSON 和 SSE |
| 管理写、后台领取与停止接入同时发生 | 用屏障轮流让受理和排空先完成。只有排空前已受理的操作可结算。排空成功时活动写入者为零，持久占用均可解释。只读重启后没有新增业务写入 |
| 用量已确认，响应编码或本地超分失败 | 核对使用记录、成功计数和实际响应张数分别符合各自的判定条件。诊断 I/O 故障不能替换原失败原因，恢复后没有重复结算 |

## 代码评审与验收记录

- **存储与并发互审。** 对照两进程同身份竞争、撤销与发送相撞、提交确认中断、过期和迟到写回。逐项查看索引、事务耗时和唯一约束，检查是否有按账号循环查询、持锁回调或无界等待。
- **并发与接口互审。** 从一笔普通编辑、一笔托管多图和一次维护领取追到退出、账本与响应。验证最后一槽竞争、已接纳的上传和慢 SSE、普通 worker 输出损坏、关闭时收尾失败。要能从排空状态区分仍在执行和已退出但未结算的任务。
- **质量与发布互审。** 用实际发布镜像在临时目录核对 SQLite 运行库、单 worker 配置、许可落盘和目录隔离。使用冻结快照、独立预期和可重复步骤核对迁移与回退。校验管理权限、受限日志目录以及错误响应和日志的字段白名单。
- **用例有独立判定依据。** 回归固定旧版行为或给出经确认的新行为。优先复用现有 HTTP 测试夹具，跨进程用有界屏障，截止用可控时钟，外部调用由本地替身计次。普通和托管路径均需从真实 HTTP 入口走到派发、子进程和临时账本，并核对外部调用、交付和持久状态。保持 `_vendor` 中标为 VERBATIM 的文件不变。 [仓库开发约定](../../../AGENTS.md)
- **每个开发单元附结果。** 记录基线提交、改动范围、覆盖功能、故障注入、验证命令和结果、工件标识、未验证事项及对应分册。先跑受影响模块。扩至全量或未知时长命令时遵守仓库约定。合并后把可重复的测试留在仓库。 [定向验证](README.md#代码质量怎么验收)

待实测事项包括运行镜像的 SQLite 兼容性、代表性峰值吞吐、两种后端对照、所有写入者隔离和回退耗时。首次迁移前由发布负责人核对实际部署配置和外部调用者，再以演练结果确定维护窗口。 [上线操作单](account-pool-rollout.md)
