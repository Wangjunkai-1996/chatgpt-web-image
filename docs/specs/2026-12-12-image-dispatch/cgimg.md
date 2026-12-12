# 图服开发说明

本地 HEAD 为 `0341a1344bec`，工作区已有未提交的额度重选草稿。下文的实现步骤和验证用例为待交付项。[总体方案](../2026-12-12-image-dispatch-retry-and-errors.md)

## 现有调用链

| 阶段 | 入口与现有行为 |
| --- | --- |
| HTTP | `http_api.create_app` 的 `generate` 接收文生图。参考图走 `edit` 验证上传，再用同一 `generate`。请求模型携带同一个截止时间和经校验的 Sub2API 请求 ID。 |
| 调度 | `ImageDispatcher._reserve` 使用 `load_dispatch_pool` 的候选快照、别名和本进程占位。每个 worker 的 `n=1`。`generate` 收集已启动的 worker，最多使用现有的三个补派轮次。 |
| 领取 | `http_managed_lease.claim_generation` 在存储锁内复核账号资格及跨进程别名冲突。保留现有租约和管理操作围栏。未托管账号可走旧 worker 路径。 |
| 上游 | `http_upstream.outputs` 在参考图上传和生成之前调用 `preflight_last_image`。`http_upstream_transport.install_hooks` 将提交标记持久化后才发最终生成 POST。 |
| 结算 | `http_dispatch._run_managed` 等待子进程和诊断通道，然后调用 `http_managed_usage.finish`。账本的 `used`、`unused`、`unknown` 取自可核对证据。只有完成结算才能把已确认拒绝交给调度器补派。 |

源码入口见 [HTTP](../../../src/cgimg/http_api.py) · [调度](../../../src/cgimg/http_dispatch.py) · [租约](../../../src/cgimg/http_managed_lease.py) · [上游](../../../src/cgimg/http_upstream.py) · [用量](../../../src/cgimg/http_managed_usage.py)。

## 一、提交前查到零额度

1. 在 `preflight_last_image` 复用现有绑定校验和 `complete_generation_preflight`。核对身份、有效租约、管理与凭据版本，持锁保存上游确认的 0 张、复核时间和可用的重置时间。沿用 `quota_wait` 和既有维护排程。上游不给重置时间时使用原有有界退避。
2. 记录 `quota/quota_exhausted`，将结果抛给 `http_worker` 现有的 `quota_zero` 分支。暂时性探测失败沿 `quota_stale`，保留具体诊断、待复核状态和独立的 `Retry-After` 处理。身份不匹配、计划异常、需重新授权和存储失败沿各自的已有状态与诊断。每次尝试都写用量事件，扣额状态由现有提交和扣额证据决定。
3. 把 stdout 标记作为父进程读取持久证据的提示。复用 `finish(require_unsubmitted=True)`，在同一存储锁内核对有效生成租约、当前管理版本和操作、`possibly_submitted=False`、未扣额以及仍待结算。事件保存为 `unused` 并释放租约后才返回允许补派。租约已过期、已被暂停或替换、写入失败、stdout 不合法时走原来的失败保护。
4. `ImageDispatcher.generate` 复用别名排除、`remaining_time` 和 `_MAX_RESELECTION_ROUNDS`。当前请求排除首账号及其所有别名。只有剩余预算内可领的新账号能完成补派，原配额为零的账号随后也不得领取新任务。失败收尾优先返回已产出的部分结果。若整批无输出、已确认零额度且没有合格替代账号，映射到既有 `image_upstream_quota_exhausted`。工人满载、期限耗尽、仅复核失败或结果未知分别沿真实的失败原因。新增的细分状态或错误形状须与 Sub2API 联调后启用。

对 #1280 事故，测试用两个账号使首账号从快照 1 张变为已确认 0 张。首账号最终 POST 数为 0、事件为 `unused`、租约释放、AUTH 回执可查询到 0 张。备选恰好发送一次最终 POST 并返回有效图片。断言 `initial_attempts=1`、`retry_attempts=1`、`retry_successes=1` 和 `quota_zero`。覆盖文生图、参考图和没有可替代账号的入口。

## 二、最终 POST 明确拒绝

### 解析和持久化

- 复用 `http_upstream_transport.install_hooks` 对于最终生成 POST 的凭据、HTTPS 来源、无重定向及请求阶段校验。沿用受限 JSON 读取，最多 64 KiB，流式拒绝响应须在现有最多 250 ms 与原截止时间的共同范围内完整读到结尾。只有实际验证过的结构化 HTTP 429 `quota_exhausted` 形状能作为判据。使用脱敏真实样本冻结字段和类型，排除重复键、超限、截断、相互矛盾的字段、任务标识、产出字段及来源变化。提交状态不明时，保留重启后可读的提交标记。
- `classify` / `_error_code` 仍可给普通错误分类，它接受的上下文和形状比重选所需更宽。单独在最终提交拒绝分支按窄判据调用 `record_issue(..., rejected_submit=True)`。准备、上传、轮询、下载的 429 及文本额度提示可用于诊断。此前置组件的明确未提交由各自的持久状态证明，禁止它们替最终 POST 提供拒绝证明。
- `http_managed_outcome.record_issue` 在同一个锁内核对 `Work`、仍有效且期限有限的生成租约、操作/版本、待结算和未扣额。复用现有 `submit_rejected`、`usage_error` 与已验证观察记录。写成功前不授予补派。原有的未知余额和限流复核安排仍由该分支正常更新。
- 在 `finish` 对读出的证据执行同样的版本、操作、租约用途和期限校验，参照 `_auth_rejected_before_submit` 的围栏，兼容子进程已合法刷新凭据的情况。当前草稿判断了 `worker_failed`、子进程退出码 1、已标提交、`submit_rejected` 和未扣额，仍需补齐上述围栏。严格区分已结算、未落盘、已撤销和重启后只有历史记录。对已被更晚管理操作替换的旧尝试，保留相应账本证据以供核对，禁止旧请求据此再次发起生图。

### 请求结果和重启

- 成功结算才返回专用拒绝结果。父进程沿现有受限重选通道处理，无备选时仍能识别额度不足。只有本请求的全部相关图位都有明确证据时才能对外提供任何未来的受理结论。本批先保持现有图服 JSON 错误形状，额度展示码只用于展示。
- 已提交、受理未知的超时或 worker 中断按既有租约和额度待复核处理。进程重启后维护任务可以核对余额和已保存记录，原 HTTP 调用已经结束，禁止从历史失败事件恢复为自动补派。
- 批量等待已开始的工作结算后返回已确认图片。仅替换有确定拒绝证据的图位，保留未提交且按既有规则可派发的图位。混合成功和未知时预计交付量以可解码的实际图片为准。批次停止时不得丢掉已完成的图，也不得把失败数直接变成待重发数。

[上游信任与提交](../../../src/cgimg/http_upstream_transport.py) · [账户观察](../../../src/cgimg/http_managed_outcome.py) · [账本与结算](../../../src/cgimg/http_managed_usage.py)

## 三、晚到图片与冷却

1. 复用 `http_image_trace.observe_conversation` 的 `tool_invoked` 等事件和 `http_upstream.outputs` 的 `result_poll`。沿 `recover_image_result` 与 `recovery_image_ids`，仅按同一提交的会话和消息读取。保留单次受限 GET 重试，并将轮询与签名下载计入原请求剩余时间。关联不完整时返回结果未确认。图片已取得引用而取文件失败记 `download`，未取得可用引用的等待超时记 `poll`。夹具覆盖迟到引用、错会话、错消息、无工具信号、下载失败和断开。统计实际找回比率和开销后再调整预算。
2. 冷却只统计同一个有效绑定中，确认生图工具被调用或取得等效信号、阶段为 `poll`、失败为超时、扣额为 `unknown` 的尝试。用现有子进程私有诊断通道传递严格的布尔信号，在 `settle` 完成分类和扣额判断后写可选资格标记。普通网络错误、无生成信号、已知业务拒绝、下载超时和扣额已知均不入计数。旧事件缺标记保持中性。脱敏历史回放按诊断 ID 连接事件和 worker 证据，找出同窗共享上游异常，然后比较个人超时与共享异常。
3. 初值为同一有效绑定最近一次成功后，6 小时内连续两笔计入冷却的超时。从第二笔结束起冷却 60 分钟。无资格的失败保持中性，成功清除记录，绑定被替换后只读新绑定证据。使用最近用量的可选标记和一个可恢复的到期时间即可。若历史环被淘汰，既有的冷却和试派状态仍通过单独的到期字段保留。到期试派期间再次出现符合条件的超时，从新失败起重新冷却。
4. 在选号、持锁领租约和 `http_managed._current_receipt` 调用同一个冷却判断。同一绑定及别名在到期后继续使用原有独占生成租约试派。实际交付成图才清除试派状态。暂时性额度复核或认证失败按原状态等待资格恢复。人工暂停、移除和重授权优先于自动恢复。余额可继续核验，复核成功不会清除冷却。
5. AUTH 可选回执为 `dispatch_block_reason=image_poll_cooldown` 和 UTC RFC3339 `cooldown_until`。主 blocker 有更高优先级时保持原原因，冷却时间仍可提供。冷却本身保留原账号状态和余额，独立的待复核仍可能显示 `quota_wait` 和未知余额。回执不带私有租约 ID、用户提示、会话或文件地址。到期仍以图服判定的可派资格为准。
6. 持久字段采用向后兼容的可选值。实现前用旧 reader 验证新行与近期事件，使用新 reader 验证旧数据卷和恢复。若回退版本会忽略冷却限制，按总体发布文档先从路由停止相关图服派单和校验未决租约，再允许旧版本接流量。

[轮询证据](../../../src/cgimg/http_image_trace.py) · [原任务结果恢复](../../../src/cgimg/http_image_recovery.py) · [候选判断](../../../src/cgimg/http_capacity.py) · [AUTH 回执](../../../src/cgimg/http_managed.py)

## 四、指标与回归

- 复用 `image_admission_attempts` / `image_admission_reselection`、`image_worker_failure` 和 `image_worker_timing`。按 Sub2API 请求 ID 串联首派、已拒绝原因、实际补派、补派成功、无备选与耗尽的请求。分开统计 worker 启动和真实最终 POST。诊断保留阶段、工具信号、结果引用是否出现和扣额状态，后台授权日志才可关联账号及诊断 ID。
- 冷却上线前记录账号超时数、试派首图成功率、排除后可派容量、按模型和生成/编辑拆分的延迟。兼容窗口验证同一请求的重复提交和重复结算均为零。回放后记录样本量和共享上游异常，确认阈值后再投入生产。

| 定向用例 | 断言 |
| --- | --- |
| #1280 回放、没有备选、截止时间耗尽 | 精确的真实 POST 次数、单独的失败原因和同一截止时间。 |
| 零额度与租约/管理变更竞态 | 两次检查均受同一锁保护。关闭、替换、存储写失败和进程被杀均不触发补派。 |
| HTTP 429 完整体、截断体、超限体、重复键及非最终 endpoint | 只有当前可信最终 POST 的已证拒绝可补派。旧状态仍可读，通用超时、限流、断网或重启后的未知任务没有第二次 POST。 |
| 同账号早到成功、冷却到期并发试派、再次超时、管理命令 | 成功的状态更新与结算同一事务。到期同一别名仅一个租约，人工暂停优先，AUTH 与容量统计一致。 |
| 晚到结果和批量部分成功 | 保留已确认输出，查询只读原任务，下载和轮询分阶段，按两级账本逐张对齐。 |
| 原生 SSE 与非流式 JSON | 先以旧协议跑兼容，再逐项核对新错误映射。使用真实帧和已提交 HTTP 头路径夹具。 |

实现后在图服仓库执行受影响用例，使用隔离上游夹具和临时账号存储。

```sh
uv run pytest -q tests/test_http_quota_preflight.py tests/test_http_quota_recheck.py
uv run pytest -q tests/test_http_auth_settlement.py tests/test_http_dispatch_failures.py tests/test_http_dispatch.py
uv run pytest -q tests/test_http_managed.py tests/test_http_managed_usage.py tests/test_http_capacity.py
uv run pytest -q tests/test_http_image_poll_retry.py tests/test_http_managed_result_recovery.py tests/test_vendor_contract.py
```

复用现有额度复核和原生 SSE 夹具。上线执行图服部署手册和跨服务回退检查。[额度复核](../2026-12-04-quota-recheck.md) · [原生 SSE 验收路径](../2026-12-05-native-image-stream.md) · [图服部署说明](../../../deploy/README.md) · [跨服务交付](README.md)
