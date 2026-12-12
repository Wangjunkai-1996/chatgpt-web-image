# AUTH 生图供应快照与派单状态开发计划

基线为 AUTH 本地提交 `0bdd2835e52734c72a058a2261c1ac8cbeb8d316` 和图服 `0341a1344bec`。改动范围为管理回执摄取、可派汇总和供应页面。本篇记录实施与验收设计。 [总体方案](/Users/tokk/Documents/Codex/chatgpt-web-image/docs/specs/2026-12-12-image-dispatch-retry-and-errors.md)

## 事故与验收口径

- 2026 年 12 月 12 日北京时间 12:11:41，账号 #1280 领到任务时图服的本地提示为 1 张，提交前核验为 0 张。图服和 AUTH 后续回执均为 `quota_wait`、`quota_zero`、剩 0 张。本次结算 `charge=unused`，诊断 `image_upstream_quota_exhausted`，首派 1 次、补派 0 次。
- 账本外层 `code=no_image` 用于兼容旧端。AUTH 以 `diagnostic.code` 优先解释，图服端可以关联 Sub2API 请求 ID，AUTH 本地快照通过时间和诊断 ID 核对。本笔 `unused` 描述图服账号用量，NewAPI 用户侧费用由自身流水验证。
- #2654 和 #2686 的反复结果轮询超时说明正余额与当前派单资格应分别投影。事故处置已有人工暂停记录。功能候选需要用合成绑定验证冷却和人工暂停同时存在，再按现场回执确认有人工意图的账号仍保持隔离。

## 现有接口与数据流

1. 图服 `http_managed.query` / `_current_receipt` 从同一次账号存储读取中计算行级可派阻塞原因。AUTH `imageSupplyClient.list` 使用私有 GET `/internal/accounts`，每页 25 行，校验 `target_instance`、`source_instance`、账号 ID 和递增分页游标。控制任务还走 `point` 和 `put`，三类回执都汇入同一处理逻辑。 [图服回执](/Users/tokk/Documents/Codex/chatgpt-web-image/src/cgimg/http_managed.py:25) · [AUTH 客户端](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply_client.go:145)
2. AUTH 在 control lane 约每分钟完成一轮列表对账，整个列表读取预算 30 秒。它逐行写入后才记录全量同步完成时刻。多个分页可能对应不同图服读取时刻，行字段来自该行的同一回执。中途传输或版本校验失败时保留上一次完整同步时间。 [对账循环](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply.go:78) · [列表摄取](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply.go:404)
3. `Store.ReconcileImageAccount` 在事务中验证来源、目标、绑定、非倒退版本以及已发送任务的操作 ID、目标状态和永久标记，再写 `image_bindings.remote_json`。旧操作的最终回执仍可归档，只有与当前 `managed_revision` 匹配的回执才更新当前控制态。保留现有官方终态、身份和自动恢复校验。 [摄取与操作围栏](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:1700)
4. 管理页通过 `GET /api/image-supply/accounts?view=bindings` 获取总览与分页，设置接口带 `last_reconciled_at`。账号行含本地控制版本 `image_supply.revision` 和 `source_version`，动作按钮用这两个版本提交 CAS。页面只访问 AUTH，图服管理密钥留在服务端。 [API 入口](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply.go:495) · [动作版本](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/free-image-supply.js:86)

## 回执契约与版本

| 回执字段 | 含义与 AUTH 处理 |
| --- | --- |
| `accepted_revision`、`active_revision`、`credential_revision`、`operation_id` | 管理、启用和凭据版本各自校验，操作 ID 匹配已发送任务。它们围住账号身份和管理员动作。 |
| `usage_revision`、`recent_usage`、`successful_images_total` | 独立的用量快照版本。延续现有最多 64 条尝试、单调累计成功数和旧记录去重规则。 |
| `quota_remaining`、`quota_reset_at`、`quota_checked_at` | 剩余张数、预计重置、实际额度核验时间。0 表示确认无额度，`null` 表示未知。额度核验时间缺失时呈现时间未知。 |
| `dispatch_block_reason` | 延续 `quota_zero`、`quota_unknown`、`quota_stale`、`upstream_rate_limited`、`maintenance_lease` 和 `generation_lease`。新增 `image_poll_cooldown`。未知的非空原因归一为 `unknown`，该账号暂不可派。 |
| `cooldown_until` | 可选 UTC RFC3339 时刻。冷却本身不改变生命周期或可信余额，`image_poll_cooldown` 是确认有余额时的派单阻塞。在 `quota_wait`／`quota_unknown` 等并发阻塞下也可传该时间。字段缺失、`null` 或异常值显示时间待确认，已知阻塞保持有效。 |
| `quota_recheck_not_before`、`next_check_at` | 已有的额度复核最早时刻和下一次检查计划。页面沿原含义显示，冷却另用 `cooldown_until`。 |

最小改动落在 `ImageRemoteAccount`、`ImageSupplyStatus`、`imageDispatchBlockReason` 和 `imageSupplyRow`。新时间属于 `remote_json` 的可选属性，沿用当前 SQLite 列，不新增表。为此字段使用容错解码并归一为 UTC，允许有效的秒和亚秒 RFC3339 值。有效旧回执、已存在的 JSON 行、列表和点查继续走同一类型，回执大小仍受客户端现有 1 MiB 限制。 [远端回执模型](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:418) · [页面行模型](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:720) · [现有 HTTP 解码](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply_client.go:128)

下例为同一活动绑定的合成回执片段。超时结算后，扣额待确认，冷却计时也已开始。

```json
{
  "account_id": 9901,
  "state": "quota_wait",
  "desired_state": "active",
  "usage_revision": 31,
  "quota_remaining": null,
  "dispatch_block_reason": "quota_unknown",
  "cooldown_until": "2026-12-12T05:11:41Z"
}
```

随后额度复核发现仍有余额，首要阻塞原因改为冷却，最近核验的余额可在详情中查看。

```json
{
  "account_id": 9901,
  "state": "ready",
  "desired_state": "active",
  "usage_revision": 32,
  "quota_remaining": 5,
  "quota_checked_at": "2026-12-12T04:41:41Z",
  "dispatch_block_reason": "image_poll_cooldown",
  "cooldown_until": "2026-12-12T05:11:41Z"
}
```

### 缺字段、空值和同版本更新

- `mergeUsage` 先归一派单原因，再调用 `mergeUsageSnapshot`。已知 `quota_unknown`／`quota_stale` 或有效活动状态的显式空余额，继续清除合并过程中拟保留的旧正余额。额度 0 是有效数字，需要独立覆盖。 [用量合并](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_usage.go:161)
- 老图服可不返回 `usage_revision`。保留历史及成功合计，从有效回执使用当期余额与生命周期。额度周期变化、历史周期缺失时清掉沿用的额度总数和成功槽位范围。当前实现对空值采取保守处理。候选需要保持该语义，并覆盖升级后的旧回执重新出现。
- 同一 `usage_revision` 常见于时间推进或租约变化。保持已接受用量历史且不重复累加，采用来自当前有效回执的阻塞原因与 `cooldown_until`，两者一起更新。原额度快照按现有规则合并，明确的空余额或待复核状态优先。
- 新回执仍有冷却原因但没有结束时间时，保留冷却并清除旧时间。同一活动版本的后续有效快照可以因额度待核对、到期试派或结果成功改变首要阻塞原因。按该回执更新冷却时间字段。单纯的本地时钟或显示倒计时不得改变资格。
- 缺少新增时间字段是旧协议正常形态。兼容旧图服的无阻塞回执时仍校验版本、状态和正余额。未知非空阻塞原因保持不可派。只有当前有效活动绑定可以展示关联的冷却时间。对无阻塞原因并携带时间的回执，时间单独解释，不代替图服的可派结论。空额度、缺字段和 0 的组合需做独立测试，防止把旧正余额带回。
- 已被更新的 `accepted_revision`、`active_revision`、`credential_revision` 和操作意图沿现有事务围栏处理。相同管理版本下低于当前的用量修订或非法用量快照，保留已接受的历史和可信额度；这类回执不能凭空清除已知阻塞。控制 lane 按现有顺序完成读与写，保持该顺序以避免迟到的同版本快照覆盖较新的投影。

同版本字段的变动需要图服旧／新生产者夹具覆盖。当前代码的 `retainQuota` 在活动／凭据版本改变时会清空旧额度总量和槽位，实施时继续让派单证据只从当前绑定投影。 [相同用量版本合并](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_usage.go:175) · [已生效版本判断](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:964)

## 可派指标与界面

### 总览与单行

- 在 `imageSupplyOverview` 与 `imageSupplyRow` 复用同一派单条件。绑定为当前有效活动版本，图服和本地状态均为 `ready`，剩余张数大于 0，派单阻塞为空。总览中「可派账号」加 1、「可派剩余额度」加该行张数。额度总数缺失时保留现有未知统计语义。
- 冷却、在途生成、额度复核、权限失效、人工暂停及其他不可派原因均退出可派合计。具体行仍可显示上一份可信余额。区分「快照可派」和「整池累计」字段。绑定视图里的总览按配置的来源与目标统计整个绑定池，搜索、排序和翻页只影响行列表。
- 前端 `statusLabel` 增加「生图冷却中」，详情通过 `accountContent` 展示「冷却至」及北京时区的完整日期时间。冷却期间保留实际数字并给「最近核验余额」标签，同时显示额度核验时间。额度为 0 显示「0 张／额度已用完」，未知显示「未知／待核对额度」。保留「正在生图」「额度复核中」「已暂停」「状态待确认」等区别。
- 到期后图服通过原独占租约先放行一次恢复尝试。成功才结束图服恢复阶段，再次符合条件的轮询超时由图服重新计时。AUTH 遇到刷新后的可派快照可展示当前可派资格，正在试派时跟随生成租约状态。只凭本地已过时间或正余额无法写入恢复结果。
- 快照同步超过现有三分钟阈值时标记为历史快照，保留已知数值并显示同步时间；失败或未完成的一页不更新「最近完整同步」。浏览器已有 60 秒刷新，在后台或请求乱序时继续沿 `loadList` 的读取属主和弃用逻辑。无需为逐秒倒计时增加轮询。

[总览计算](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:978) · [页面状态与汇总](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/free-image-supply.js:280) · [用量卡片](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image-supply-quota.js:90)

### 单行状态断言

| 最新有效图服投影 | 行状态及时间 | 计入可派合计 |
| --- | --- | --- |
| `ready`，正余额，`image_poll_cooldown` | 生图冷却中，显示最近核验余额与冷却至时间 | 否 |
| `quota_wait`，空余额，`quota_unknown`，另有冷却时间 | 待核对额度，详情独立显示冷却至 | 否 |
| `quota_wait`，0 张，`quota_zero` | 额度已用完，展示预计额度重置时间 | 否 |
| `ready`，正余额，`generation_lease` | 正在生图，展示最近核验余额 | 否 |
| `ready`，正余额，无阻塞，这次快照允许到期试派 | 当前可派，图服租约允许一笔恢复尝试 | 是 |
| `paused`，人工操作已确认 | 已暂停，历史余额可按现有规则查阅 | 否 |
| `ready`，正余额，非空未知阻塞 | 状态待确认 | 否 |

### 时间与可访问性

1. 回执时间按 UTC 解码并存储，网页统一用现有 `Intl.DateTimeFormat` 的 `Asia/Shanghai` 展示。与额度重置、最早复核和完整同步分别标注。过期未见下一份快照仍保留原状态，可附「等待图服同步」。无效时间显示「时间待确认」。
2. 总览数值、状态和详情提供可读文字，图标及颜色作为辅助。可操作控件保持原生按钮和可用键盘操作。刷新状态沿用现有 `role=status` 节点发布更新，避免周期性重复播报所有账号或抢走搜索框与当前行焦点。
3. 使用 390 px 和 1200 px 候选页面检查列表文本可换行以及时间、详情、暂停／恢复操作可读。页面边界回到既有更新和错误提示，无新绘图库或前端依赖。 [页面结构](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/index.html:2298)

## 人工暂停与竞态

- 继续使用已有管理员鉴权、同源校验和 `POST /api/image-supply/actions`。每次动作提供 `request_key`、`account_id`、`expected_revision`、`expected_source_version`。相同键和相同参数回同一回执，版本改变提示刷新后核对。
- 暂停沿用 `desired_state=paused`、`reason=operator_pause`。HTTP 202 为登记，收到图服相同操作和版本的 `state=paused` 后才确认。图服现有 `receive` 暂停分支会撤销该账号租约并尝试取消本地子进程。网页现有「正在生成的任务可以收尾」与此不符，改为「暂停新派单，正在处理的任务可能中断」。已提交的上游任务按结算证据处理。
- 模拟暂缓账号又被人工暂停、暂停与派单抢锁、旧 ready／冷却回执晚到、同一按钮重复操作、发送后断线重启，以及暂停后冷却到期。验收核对 `image_tasks` 最终为 `done`、当前绑定为 `paused`、候选池无该账号。已提交任务的扣额未知记录和历史版本不能被暂停回执抹掉。
- 手动恢复仅按现有 AUTH 控制流程执行。控制任务在调用 PUT 前、点查后和保存时继续检查绑定版本；图服按新版本处理排空／验证。自动冷却到期只给处于活动绑定的账号试派，由租约互斥。人工暂停继续优先。

[控制动作事务](/Users/tokk/Desktop/KKAI_AUTH/internal/store/image_supply.go:1198) · [点查、CAS 与回执](/Users/tokk/Desktop/KKAI_AUTH/cmd/server/image_supply.go:312) · [图服暂停与租约](/Users/tokk/Documents/Codex/chatgpt-web-image/src/cgimg/http_managed.py:123)

## 定向验收

### 测试夹具

使用一个正常成图绑定和一个受影响绑定。让模拟图服从真实客户端 HTTP 路径发送准备好的快照，数据库经管理 API 读回。

1. 先发送余额可派的有效快照，再使用同绑定新用量版本发送扣额未知、随后余额复核成功的两阶段回执。
2. 固定合成时钟，在同一用量版本切换到期可派与占用生成租约两份回执。调整浏览器时钟可覆盖早于、等于和晚于结束时刻。
3. 由正常 UI 动作提交人工暂停，通过重放取得同一操作回执，再发送旧版本和错误目标。核对任务状态、活动版本及成功数。
4. 切换到旧生产者夹具，额外测试省略、显式空和非法时间。混入第二个可用账号同页发送，独立核对汇总。

### 通过条件

| 场景 | 验收断言 |
| --- | --- |
| 新旧回执与字段组合 | 零、`null`、缺失分开断言。相同 `usage_revision` 变化阻塞时间与原因不重复计数。旧版缺少扩展字段可摄取，非法可选时间不阻断其他字段和同页健康账号。 |
| 绑定与用量版本 | 点查、列表和 PUT 的旧活动／凭据版本、旧操作、错误目标不可恢复可派。旧用量修订不能覆盖已接受历史及清除可信冷却。快照合并保留新旧事件累计计数。 |
| 跨层 #1280 回放 | 合成图服返回首账户确认零额度和补派结果。AUTH 显示首账户 0 张、`quota_zero` 和 `unused`，第二个账号独立记录成功。与图服请求 ID／诊断 ID 对应。 |
| 冷却及到期 | 正额度冷却行退出两项可派合计，详情仍展示余额。浏览器钟偏或快照过期不会自行恢复。新回执、生成租约、实图成功和重新冷却状态按图服投影变更。 |
| 人工暂停、竞态和崩溃重启 | 操作登记和确认文案分别正确，当前版本独占，可重复读取回执。旧候选/重放不解除人工暂停，挂起请求的 `unknown` 结算可核对。 |
| 边界与呈现 | 错误目标／分页失败不更新完整同步时间。不同筛选和翻页下总览口径一致。用键盘完成搜索、展开和操作，刷新反馈可读且焦点稳定。 |

实现后在 AUTH 仓库运行以下定向命令，测试数据使用合成回执和临时数据库。扩展既有测试函数或更新正则以匹配实际新增名称。

```bash
go test ./internal/store -run '^TestImageSupply(UsageDiagnostic|GeneratedImagesAcrossProducerUpgrade|ReadyReceiptCannotRestoreUnknownQuota|OverviewAndQuotaOrder|SettingsAndActionCAS|RejectsStaleLoginAndRemoteRevision|PlanReviewStopsAfterManualPause)$' -count=1
go test ./internal/store -run '^TestImage(BatchLoginQuotaUnknownRuntime|BatchLoginConcurrentReceipts|BatchLoginPauseAndTrialBoundaries|DirectOverviewAndReceiptHistory)$' -count=1
go test ./cmd/server -run '^TestImageSupply(RecoversLostReceiptAfterRestart|ArchivesSupersededOperationThroughReadOnlyPoint|ClientRejectsRedirectsAndInvalidPointReceipts|AccountsSortQuery)$' -count=1
node --test cmd/server/free-image-supply.test.cjs cmd/server/image-supply-quota.test.cjs
```

使用现有测试的时钟和并发控制，分别断言事务后数据库、API JSON 和渲染文本。若实现改变锁边界，仅对受影响的事务与并发用例加竞态检测；扩大范围按仓库验证规则执行。本文只做开发设计，以上测试由实现阶段执行。

## 发布、监测与回退

1. 候选先联调旧图服／新 AUTH、新图服／旧 AUTH、新图服／新 AUTH。旧 AUTH 已有未知阻塞原因的保守归一，验证未知原因不会被计入可派合计，并确认仍能完整 ingest。确认管理读写回执、同版本更新、已暂停账号和历史用量在每一对版本中可读。
2. 图服冻结精确协议并验收后与 AUTH 版本联动发布。在 Mac 构建 AUTH Linux amd64 和对应 smoke 二进制。按 AUTH 手册验明实际服务用户候选／回退运行时、在途任务、SQLite 一致性备份及权限，再切换独立 systemd 服务版本。保留精确源码、二进制和前版本坐标。
3. 用即时检查确认服务、有效管理路由和鉴权。延迟检查跨至少一个完整成功的图服同步周期及手册要求的巡检。核对新旧回执、同步时间、按原因分布的账号数、可派合计和手动暂停；同一次快照计算图服与 AUTH 的数量差异并记录原因。
4. 监测 `reconcile_conflict`、`target_instance_mismatch`、`target_state_regressed`、无效可选字段、同步延迟及各阻塞原因数量。图服侧另外记录冷却后首单成功率、重复 POST 和扣额未知积压。使用实例及脱敏标识，日志不保存原始回执、邮箱和凭据。
5. AUTH 手册要求有效版本验收失败时留存证据并诊断，收到明确回退指示才切回已验兼容 release。回退只切版本，继续使用现有业务数据库。图服回退前也用旧镜像读取新格式的隔离数据卷，确认人工暂停、租约以及未确认扣额可继续保护。回退后复核控制版本、同步状态与被暂停账号的派单资格。

[AUTH 发布与回退](/Users/tokk/Desktop/KKAI_AUTH/SYS1_DEPLOYMENT.md:696) · [图服运维与回退](/Users/tokk/Documents/Codex/chatgpt-web-image/deploy/README.md)
