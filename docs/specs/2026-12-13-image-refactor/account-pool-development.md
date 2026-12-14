# 图服账号池开发总览

2026 年 12 月 15 日 · 阶段 1 已发布 `0ba1ab8` · 阶段 2 已发布 JSON 兼容版 `c37a193` · 阶段 3 已完成 SQLite 数据切换 · 阶段 4 已按短窗口收尾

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

## 阶段 0 和阶段 1 记录

- 隔离对照分别使用 12 和 64 个合成账号。两档都在模拟持锁 190–250 ms 时重放五个单图编辑。100 ms 预算的五次返回 `429 pool_lock_busy` 对应的容量拒绝，500 ms 预算的五次交付成功。无人工延时的两组均成功。64 账号样本中，JSON 领取约 1.61–1.79 ms，简化的 SQLite 领取约 0.99–1.08 ms。12 账号样本中 JSON 较快。两个独立进程争用同一别名时只有一个领取成功。上游使用本地替身，SQL 原型只覆盖领取和释放。见[复现脚本](../../../scripts/account-pool-prototype.py)。
- JSON 预备版覆盖重启持久状态、鉴权后拒绝新写入、上传和 SSE 断开、已受理任务跨进程写回、延迟回收结算、旧进程未退出时拒绝替换、冻结修订号校验，以及账本租约或结算异常时拒绝冻结。管理查询走原子快照。排空控制须显式启用，并使用与 CLI/MCP 分离的 HTTP 账本。见[发布操作](../../../deploy/README.md#json-账号池的排空与恢复)。
- 直方图在服务重启后清零。普通子进程的启动、执行和退出合计一条耗时。延迟回收发生在父进程回收诊断文件之后时，可能缺少后续子进程样本。旧 JSON 租约只能报告已过期时长，无法从现有字段还原最初领取时间。
- 2026 年 12 月 14 日 15:48（北京时间），`0ba1ab8` 以 JSON 后端发布。隔离容器通过冻结、重启、恢复和账本一致性检查。即时与延迟验收通过，网关直连和路由核对通过。延迟窗口内 11 笔真实请求全部交付，无存储争用拒绝或结算失败，两笔等锁至少 100 ms，最长约 129 ms。代表性高峰、完整维护周期和网关维护响应仍需核验。
- 继续观察到 2026 年 12 月 14 日 17:55:35（北京时间）。同一容器健康，重启与内存耗尽均为 0。汇总到 109 笔完整交付、9 个 HTTP 400、3 个 HTTP 429。其中 2 个派发因 500 ms 存储争用预算耗尽而停止。112 个派发等待样本中 20 个至少等了 100 ms，P95 为 309.089 ms，未见清理告警。这是上线后约两小时的聚合窗口，尚缺完整维护周期与五笔历史冲突的原始到达序列。
- 观察至同日 19:13:30，同一容器健康，零重启和内存耗尽。累计 147 笔完整交付、14 个 HTTP 400、12 个 HTTP 429。429 中有 8 个触发执行槽限制，3 个耗尽账号池争用预算，1 个触发等锁排队上限。159 个派发等待样本的 P95 为 358.838 ms，其中 28 个至少等了 100 ms。维护领取的 206 个持锁样本中有 189 个至少持锁 100 ms，P95 为 161.498 ms。已保留的租约读取日志合计约 147.2 秒持锁。由 169 条有耗时记录的请求结果反推，到达量最高约为 1 秒内 9 笔、10 秒内 10 笔、60 秒内 20 笔。这个估计用于生成回放输入，现有日志无法逐次确认每个 429 遇到了哪一段持锁。
- 阶段 1 核查时，两条上线前的余额待核对记录都处于暂停状态，无租约或维护排期。最近一次用量均为轮询超时且扣额未知。阶段 1 排空后仍会因余额待核对拒绝冻结。后续迁移须保全原始事件、序号、累计值和暂停状态。仅账本显示暂停且没有租约，无法证明相关进程已经退出。

```sh
PYTHONPATH=. .venv/bin/python -W ignore scripts/account-pool-prototype.py
PYTHONPATH=. .venv/bin/python -W ignore scripts/account-pool-prototype.py --accounts 64
uv run --frozen --no-sync pytest -q tests/test_http_release_{admission,control,store}.py tests/test_http_{accounts,pool_timings,dispatch_lock,dispatch_budget,dispatch_failures,worker_pending,worker_cleanup,managed,managed_usage,leases,edit_deadline,image_sse,image_v2,diagnostics,request_deadline,generate_edit}.py
uv run --frozen --no-sync pytest -q tests/test_http_release_store.py tests/test_http_worker_pending.py tests/test_http_worker_cleanup.py tests/test_http_generate_edit.py tests/test_http_diagnostics.py
CGIMG_IMAGE=cgimg-release-check:local CGIMG_SOURCE_INSTANCE=isolated-source CGIMG_TARGET_INSTANCE=isolated-target CGIMG_MANAGEMENT_KEY_HOST_FILE=/dev/null docker compose -f deploy/compose.yml -f deploy/compose.management.yml config --quiet
git diff --check
```

两档原型通过。首次合并回归通过 287 项。补入子进程启动检查后，直接相关的 48 项回归通过。Compose 配置和差异检查通过，已跳过全量套件。

## 阶段 2 隔离开发记录

- SQLite 隔离账本当前使用结构版本 11。写入许可绑定后端、账本文件路径、账本标识、导入批次和结构版本。事务入口的 50 ms 预算同时覆盖进程内排队和 SQLite 等锁，只在事务开始前重试。每次重试重新核对许可。生成尝试同时记录租约和身份别名，提交意图只授予一次发送权限。确认退出且有终态后才能释放。最后一张额度的同身份复核与账本证据在同一事务中提交。 [账本](../../../src/cgimg/http_sqlite_ledger.py) · [额度复核](../../../src/cgimg/http_sqlite_preflight.py)
- HTTP 隔离入口走真实调度器和子进程，网络调用由本地替身提供。测试覆盖意图写入失败时零次生成发送、额度归零后补派、明确额度拒绝、扣额后本地处理失败、撤销与交付竞争，以及发送后子进程退出。SQLite 只接受能和本次提交的结构化流关联的图片。重启可以结算未发送、明确拒绝和已确认扣额的尝试。证据缺失或冲突时继续占用身份。 [真实子进程回归](../../../tests/test_http_sqlite_worker_integration.py) · [重启回归](../../../tests/test_http_sqlite_recovery.py)
- 生成路径支持已绑定的托管账号，以及有刷新凭据和稳定用户 ID 的普通账号刷新。只有刷新意图提交后才发送 OAuth 请求。新凭据通过身份核对后，与别名一同写入。托管账号同时校验工作区和套餐。可信的 OAuth 明确拒绝会封禁提交，托管账号标记需重授权，已有换绑仍可在旧尝试退出并结算后进入验证。普通账号明确拒绝及双方结果未知的刷新继续保留占用。 [凭据刷新](../../../src/cgimg/http_sqlite_refresh.py)
- 托管管理入口支持修订、精确重放、凭据清除和活动生成期间换绑。旧任务仍由旧绑定结算，确认结束后才验证候选凭据。暂停或撤销活动账号时，先持久保存命令并阻止新的提交授权。进程退出且结算证据足够后，应用命令、结算和释放占用在同一事务完成。待验证账号与额度复核共用维护子进程，退出后按原管理修订和身份核对结果。 [管理写入](../../../src/cgimg/http_sqlite_admin.py) · [额度维护进程](../../../src/cgimg/http_sqlite_maintenance_process.py)
- Mac 本地合成测试使用 15 ms 上游周转。八并发的 1,000 次尝试中，改动前完成 943 次。失败发生在领取、提交意图、扣额证据、结算前读及结算。重启可安全补记未发送和已扣额的尝试，12 条只有提交意图的记录仍占用原身份。服务生命周期内保留不持读事务的 WAL 连接，并在独立于调度锁的进程内锁上串行短写。领取、状态读取、提交意图、确认扣额、确认拒绝和结算各有耗时和争用统计。后续精确镜像验证按用户接受的短测范围执行。
- 用 1,140 个合成托管账号、四个槽和单张批次模拟观察到的到达形状。双倍到达量下，推迟计算未选账号的别名、复用空候选读快照的校验结果后，SQLite 领取 P95/P99 从 32.357/72.138 ms 降到 20.113/30.506 ms，40 笔完整交付，429、504 和未决均为 0。这是 Mac SQLite 3.50.4 的 60 次领取小样本。原定每档 1,000 次的方案已按用户决定调整为短测，尾延迟结论仍受样本量限制。 [对照脚本](../../../scripts/account-pool-load.py)
- Uvicorn 工厂默认启动 JSON，也支持显式选择 SQLite 只读或写入。只读模式保留鉴权后的管理查询，拒绝生成、编辑和管理写入，同时关闭维护。SQLite 写入启动核对已存在的账本和持久许可，取得实例锁后先恢复再受理请求。该轮开发时，只读打开 WAL 和三种模式的容器启动尚待精确镜像验证。后续结果见本页阶段 2 发布和阶段 3 切换记录。[切换演练](../../../tests/test_http_account_cutover_rehearsal.py) · [启动回归](../../../tests/test_http_sqlite_readonly_api.py)
- 启动恢复后继续占用身份的尝试，在脱敏事件日志记录 `image_attempt_recovery_hold`，用 `attempt_id` 关联此前的 worker 事件。原因区分 OAuth 结果未知、提交结果未知、证据冲突和结算未确认。[恢复日志回归](../../../tests/test_http_sqlite_recovery.py)
- 本地阶段 1 镜像挂载当前代码后通过 WAL、外键、同步模式、只读打开和备份试验。实际加载的 Debian `3.40.1-2+deb12u2` 运行库触发 `wal_reset_fix_unverified`。候选 Dockerfile 已固定官方 SQLite 3.55.0 归档和 SQLite 源代码标识，`docker buildx build --builder desktop-linux --platform linux/amd64 --check .` 通过。该轮开发时精确候选镜像的构建和目标本地卷自检尚未完成，后续已通过，结果见本页阶段 2 发布和阶段 3 切换记录。[镜像自检](../../../src/cgimg/http_sqlite_check.py) · [构建与运行](../../../deploy/README.md#构建发布镜像)

## 阶段 2 发布与验证范围

| 验证对象 | 结果 |
| --- | --- |
| 早期候选 `651fea7` 的合成冲突回放 | 每轮 5 组，每组 100 次。首次前台交付 499/500 张，1 次编辑未交付，原因未确认。补充诊断并调整收尾逻辑后，复测前台交付 500/500 张。两轮后台各交付 500/500 张。 |
| 隔离环境挂载修复代码后的短测 | 40/40 单完整交付，共 60/60 张。60 次领取的 P95 为 9.915 ms，P99 为 13.673 ms。 |
| JSON 兼容版 `c37a193` | 定向回归通过 63 项。发布镜像通过 SQLite 3.55.0 自检和三种模式启停。发布后的延迟窗口内，5 笔真实请求完整交付 14 张图片，无存储拒绝或请求超时。 |

两轮回放分别见本地归档 `.deploy/20261214T115507Z-651fea758a50-Af8gDx/` 下的 `replay-100.json` 和 `replay-100-diagnostics.json`，短测见同目录的 `sys1-review-final.json`。回放结果仅归属早期候选。按约定采用短测，未执行每档 1,000 次领取的长压测或全量测试。

## 阶段 3 迁移与生产切换结果

2026 年 12 月 14 日北京时间，`b54ad967338805052c2e9e6122969f966bf46d6d` 已在 `sys1` 完成 JSON 到 SQLite 的正式切换。生产镜像为 `kkai/chatgpt-web-image:20261214T145324Z-b54ad9673388-MqYdFk`，镜像配置 ID 为 `sha256:1d032f7cc0c4752d3c8b7fd08056996297eb85f54b5290f2fe4aef01ed18754f`。迁移批次为 `b54ad96`，账本 ID 为 `0e95031d103040d7afe2cfba69e94bd2`，结构版本为 11，切换窗口耗时 26.08 秒。

正式冻结导入时，账本包含 1,140 条账号、368 条已配置账号、8 条已结算未知保护租约和 2 条暂停历史未知记录，共 10 条持久历史占用，8,787 条历史事件及 11,146 次累计成功。待处理管理记录为 0。逐行核对、账号顺序、别名、保护租约和累计数据均无差异。正式冻结后的导入耗时 6.828 秒，连同核对与备份恢复共 8.955 秒。此前独立副本的对应耗时为 6.845 秒和 8.835 秒。

最终镜像通过 SQLite 三模式启动和双镜像同库恢复。最终候选执行准备耗时 0.101 秒，旧兼容版本执行同库恢复核验耗时 2.961 秒。本机两批定向测试分别通过 42 项和 37 项。按用户决定未执行全量测试及约两小时长压测，短测结果不外推为长期峰值保证。

正式切换后的业务验收已通过，对账结果为 `ready=true`。受控生成耗时 23.707 秒，图片编辑耗时 22.397 秒，均返回 HTTP 200 和 1024×1024 PNG。两条路径各产生 1 次生成尝试，成功交付并确认使用 1 次，释放占用 1 次，没有拒绝，10 条历史占用和其中 8 条保护租约逐条匹配。随后在同一账本上完成排空、冻结、最新数据备份、重新授权和重启，恢复开启维护，耗时 9.48 秒。维护回执位于 `sys1` 的 `/srv/kkai/chatgpt-web-image/phase3-maintenance-b54ad96`，最终许可修订为 `9252e9836f0248538a451ab48844ae3c`。

2026 年 12 月 14 日 23:08:22（北京时间）最终审计显示完整性和外键检查正常，1,140 条账号累计成功 11,150 次。新增 4 次生成尝试均已确认使用且已交付，其中 2 次来自验收请求、2 次来自自然流量。北京时间 23:00（UTC 15:00）起的日志窗口内，4 笔请求均返回 HTTP 200、完整交付且无错误码，没有无法解析的日志行。实例健康，重启计数为 0，重启策略为 `unless-stopped`。活动请求、生成预留、未确认退出的进程和结算失败均为 0，10 条历史未知占用仍保留。`kkai_frontend` 独立容器的模型列表请求返回 HTTP 200，列出 7 个模型。

阶段 3 已完成。正式迁移前曾因脚本路径错误临时排空约 20 秒，随后已恢复，期间没有切换数据。此项操作偏差已记入发布记录。

**阶段 4 于 2026 年 12 月 15 日按短窗口收尾。** 本次采用 12 月 14 日 23:00:00 至 23:08:22（北京时间）的归档记录，未延长至 24 小时。4 笔请求中含 2 笔受控验收，全部完整交付。可比高峰、完整维护周期及长期尾延迟均未验证。详见[阶段 4 验收记录](account-pool-rollout.md#本次观察结论)。

## 阶段 3 迁移前核查

阶段 3 的保护租约迁移先在中间版本 `4c9b7b2` 演练，随后由最终版本完成生产切换。迁移工具支持把明确列出的已结算未知保护租约迁移为 SQLite 持久占用，保护租约可以跨重启保留。正式冻结已经确认请求、维护、子进程、收尾和外部写入者退出，并逐条核对这些占用的历史证据。

| 阶段 2 存档中的观测点（北京时间） | 活动租约 | 过期租约 | 未结算使用 | 余额待核对 |
|---|---:|---:|---:|---:|
| 21:51:48 首次余额审计 | — | — | — | 7 |
| 第二次排空前、排空期间和恢复接入时的四次采样 | 5 | 2 | 0 | 9 |
| 换版后首份状态记录 `control-final.json` | 6 | 3 | 2 | 9 |
| 延迟状态记录 `control-delayed.json` | 3 | 4 | 0 | 9 |

破折号表示该次审计未提供该项。22:08:31 的余额审计仍有 9 条待核对。净增 2 条在第二次排空前就已出现，原因无法从汇总数确定。延迟记录显示 `can_freeze=false`。这些历史汇总用于追踪变化，阶段 3 已通过最终冻结快照逐条核对原事件、序号、累计值、租约及全部身份别名。

`--historical-hold DISPATCH_ID SEQ` 用于暂停且没有租约的历史未知记录。`--protected-lease DISPATCH_ID LEASE_ID SEQ` 用于仍有生成保护租约的已结算未知记录。后者要求 `possibly_submitted=true`，没有待结算、已扣额或明确拒绝标记，最新事件必须为相同序号的 `failure` 与 `charge=unknown`，并与租约诊断 ID 一致。账号状态须为 `ready` 或 `quota_wait`，期望状态为 `active`，`terminal_blocked=false` 且无待执行管理命令。快照中的全部租约和不确定余额必须被清单完整覆盖，任何不匹配都会拒绝冻结及导入。

原 JSON 快照字节保持不变。SQLite 将原租约完整保存到 `_cgimg_migration_lease`，同时在 `reservations` 中保留原租约 ID 和 `historical_seq`，继续占用全部身份别名。通用释放不能解除这些历史占用。迁移只保全既有未知状态，不会把未知扣额补记为成功、清除余额标记或重新发送原请求。结构版本保持 11。 [保护租约实现](../../../src/cgimg/http_account_import_holds.py) · [保护租约回归](../../../tests/test_http_sqlite_historical_hold_protected.py)

在 `sys1` 的隔离副本中，1,140 条账号、368 条已配置账号、8 条已结算未知保护租约、2 条暂停历史未知、8,787 条历史事件及 11,146 次累计成功已完成核对。逐行逆投影、账号顺序、别名和租约 ID 的差异均为 0，一致备份与空目录恢复一致。中间副本导入耗时 6,413 ms，连同核对与恢复共 8,488 ms。首次副本包含 `usage_pending=true` 的在途记录，工具正确拒绝导入且未改动源文件，结算结束后的新副本通过。正式切换最终保留 10 条历史占用，待处理管理记录为 0，切换窗口耗时 26.08 秒。

## 阶段 3 本地演练记录

- [隔离导入](../../../src/cgimg/http_account_import.py)匹配源摘要，在新目录核对完整行、别名和顺序。[反向导出](../../../src/cgimg/http_account_export.py)可将干净账本重新导入并保留历史累计。领用和结算产生的证据无法完整放回旧 JSON 时，导出主动失败。
- 停机冻结及同库回退命令均持有实例锁和发布锁。冻结核对运行修订与账本身份。回退签发前再核对冻结修订及逻辑摘要。独立进程演练保全了停写时的占用、提交意图、扣额和累计成功数。工具会拒绝替换到原路径的旧备份，即使账本 ID 和批次相同。精确镜像的跨版本结果见下文，实际发布仍须保存本批冻结与许可回执。 [同库回退回归](../../../tests/test_http_sqlite_rollback.py) · [摘要核验](../../../src/cgimg/http_sqlite_snapshot_verify.py)
- 离线导入要求逐条指定历史未知记录，保护租约还需提供原租约 ID，并核对冻结快照摘要。演练保留了原始历史、暂停状态、原租约证据和全部身份别名。通用释放无法解除历史占用，备份读回后仍能拦截共享别名的账号。正式导入仍须独立核验旧写入者已全部退出。 [历史记录回归](../../../tests/test_http_sqlite_historical_hold.py) · [保护租约回归](../../../tests/test_http_sqlite_historical_hold_protected.py)
- 本地串联演练从 JSON 排空冻结、导入、只读验收到正式写入许可，运行真实 SQLite worker 和合成上游。模拟提交后子进程退出，备份并重新签发同库许可后，原未决记录仍占用账号，其他账号可生成。三笔生成恰好对应三次合成上游提交，原 JSON 字节不变。单次本地演练从 JSON 排空到 SQLite 许可共约 0.28 秒，从 SQLite 排空到备份核对、重启与独立账号验证共约 0.56 秒。演练不含实际流量排空、网关、容器启动和生产数据规模，不能直接用于定维护窗口。 [串联演练](../../../tests/test_http_account_cutover_rehearsal.py)
- 最终镜像 `b54ad9673388` 通过 SQLite 3.55.0 自检，JSON、SQLite 只读和 SQLite 写入三模式均通过。跨镜像演练由最终版本执行准备，耗时 0.101 秒，由旧兼容版本读取同库并执行恢复核验，耗时 2.961 秒。历史占用、结果未决记录、新增写入、服务恢复和原 JSON 字节不变检查均通过。Mac 上的发布归档位于 `.deploy/phase3-20261214/`。`sys1` 的正式切换回执位于 `/srv/kkai/chatgpt-web-image/phase3-b54ad96`，维护恢复与最新备份回执位于 `/srv/kkai/chatgpt-web-image/phase3-maintenance-b54ad96`。

```sh
uv run --frozen --no-sync pytest -q tests/test_http_account_migration.py tests/test_http_sqlite_*.py
```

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

最终候选镜像的 SQLite 兼容性、三模式启停、数据副本核对、跨版本同库恢复、生成、编辑、结算、维护恢复和首个短观察窗口已通过。正式切换已保存源码、镜像配置 ID、批次、账本、结构版本和切换耗时。阶段 4 的结论仅覆盖已记录的短窗口。 [上线操作单](account-pool-rollout.md)
