# NewAPI 生图错误、重试与用量日志开发说明

2026-12-12 · 待开发。源码依据为本地 `production/kkrich` 的 `8f815fd96df2`。事故运行版本为 `c18bd2866`。入口及测试名按本地提交核对。

总方案见[生图派单、重试与错误反馈修复方案](../../specs/2026-12-12-image-dispatch-retry-and-errors.md)。下文的 NewAPI 源码路径以应用 checkout 为根目录。

## 事故回放

| 场景 | NewAPI 收到的证据 | 首期预期 |
| --- | --- | --- |
| 四笔参考图编辑在 0.449–0.659 秒内失败 | 上游 502、`unknown_error`，上游诊断称前一次结果未确认。Sub2API 证据显示同一请求的第一跳返回不明类型的 403，备用未发送 | 保留 502，显示结果未确认，外层 POST 次数为 1 |
| 四笔参考图编辑在 129–135 秒后失败 | 上游 502、`unknown_error`。图服已经提交，停在结果轮询。其中三笔有生图工具信号 | 显示等待出图超时，保留轮询阶段和已有工具信号。继续核对原任务，外层 POST 次数为 1 |
| 12:11:41 的 `gpt-image-2` 文生图 | 4.058 秒、502、`image_upstream_quota_exhausted`，NewAPI 单次转发。图服在真正发送生成 POST 前核验账号 #1280 剩余为零，账号用量为 `unused` | 图服有合格备选时同一请求内部重选，NewAPI 返回实际成图。备选用尽才显示确证的上游额度不足 |

额度事故的 NewAPI 记录保存外层请求 ID `202612120411376336986628268d9d6afm8nG01`
和上游响应请求 ID `f9f011f8-cebd-46d2-a4c0-b4237f79b1fb`。
Sub2API 转给图服的关联 ID 另见总方案。验收关联按每一跳的字段含义匹配。

## 入口与改动位置

| 路径 | 当前行为与开发位置 |
| --- | --- |
| 普通图片 API | `controller/relay.go` 的 `relayHandler` 调用 `relay/image_handler.go:ImageHelper`。非 200 的普通 JSON 交给 `service/error.go:RelayErrorHandler`。公共错误走 `controller/kkai_public_error.go`。 |
| 客户端要 SSE、上游给 SSE | `relay/channel/openai/relay_image.go:OpenaiImageStreamHandler` 用共享扫描器读取真正的上游 SSE。零成图错误当前通过 `openAIImageJSONBridgeUpstreamError` 解析。已有成图时，后续普通错误目前会作为上游帧透传，仍保留已完成数量。受信图片错误改走结构化解析和公共过滤。 |
| 客户端要 JSON、上游给 SSE | `relay/channel/openai/image_json_bridge.go` 负责收集有效成品和错误。复用同一错误解析，提交过外部 HTTP 200 后保持当前写出协议。保留对断连后已取得成图和使用量的结算。 |
| 上游给普通 JSON、客户端要 SSE | `relay/channel/openai/relay_image.go:openaiImageJSONAsStreamHandler` 校验先行，再将完整成图转换成事件。带错误的 200 JSON 也要经过可信来源判断。此路径不能代替真正 SSE 夹具。 |
| Image Studio | 当前异步入口由 `controller/image_studio_async.go` 接受，`controller/image_studio_worker.go:executeAsyncImage` 构造并执行图片请求。同步 Studio 回执仍由 `controller/image_studio_relay.go` 处理。Studio 的错误字段沿现有任务 DTO 与库存记录回传。 |

同步请求验收调用 `POST /v1/images/generations` 与 `POST /v1/images/edits`。
Studio 验收通过 `POST /api/image-studio/generations` 和原任务的
`GET /api/image-studio/generations/:id` 读取状态，另覆盖旧 Playground 入口。
保留请求幂等键、用户隔离和当前任务查询权限。

## 可信 Sub2API 响应

1. 从实际 `http.Response.Request` 校验原始 `POST`、最终确切 origin 和原始用途。现有 `service/image_generation_errors.go:IsImageOutcomeGatewayRequest` 仅接受配置 `KKAI_IMAGE_OUTCOME_GATEWAY_ORIGIN` 的 origin 与两条路径 `/v1/images/generations`、`/v1/images/edits`，拒绝重定向响应链、带 userinfo 的 URL 和不匹配的 Host。JSON 与 SSE 使用相同判断。
2. 修改 `service/image_error_description.go:ImageGatewayResultDescription` 与 `service/image_generation_errors.go:ImageStudioGatewayError` 的共享解析路径。严格限制完整错误 envelope、UTF-8、64 KiB、字段及枚举。普通 HTTP JSON 与 HTTP 200 心跳后的 JSON 正文识别标准 `error`。真实 SSE 识别实际 `data: {"type":"error","error":{…}}`，并检验 200 与真实流媒介的组合。重复键、未知或冲突的结果字段、半截响应按未知受理。
3. 解析结果分别带出展示原因、停止外层重试、可信未受理证据和可用的重试提示。只有可信 Sub2API 发出的稳定枚举可授权财务判断。任务 ID、完成图片、可信用量或费用证据与拒绝声明冲突时，保留出图和用量事实，交由既有对账规则处理。
4. 元数据放行仅面向约定键和值。当前展示解析的错误体白名单拒绝所有 `metadata`，现有限流解析只接受单键顶层的 HTTP 错误 envelope。给原响应直接附上 outcome metadata 会丢失展示原因，真实 SSE 也无法沿当前调用链识别该证明。须在字段约定明确后同步扩展两条路径，并保留现有展示码的旧 body 形状。
5. 当前 `service/error.go:RelayErrorHandler` 对所有 4xx/5xx 接受 `X-Sub2-Retry-Status: exhausted`。图片路径需要按可信 origin 限定。保留当前文字及其他非图片协议的标记行为。该标记只说明本次请求停止，供 `controller/relay.go:decideRelayRetry` 使用。有关账号额度及财务归属的判断来自独立证据。
6. `service/image_generation_errors.go:IsDefinitiveImageProviderError` 当前仅凭 200 或 502、OpenAI 错误种类及 `image_provider_error` 判断。新图片证据走严格解析后的内部字段。迁移前与 Sub2API 核实历史 `image_provider_error` 的真实来源和使用范围，做旧版网关夹具。未知来源的同名错误不得成为新增的可信未受理证明。

### 首期跨层约定

| 证据位置 | 支持值 | NewAPI 使用范围 |
| --- | --- | --- |
| HTTP 4xx/5xx 响应头 | `X-Sub2-Retry-Status: exhausted` | 受信图片入口停止外层重试。 |
| 原有 HTTP 入场限流错误的 body | `error.metadata.kkai_image_outcome=rejected` 和既有 `kkai_image_reason=rate_limit` | 生产端继续发送这组字段。消费端保留既有允许的字段组合和第 2 至 4 步校验，符合执行租约及反证条件时走已有异步结算分支。 |
| HTTP 200 后的 SSE 终止错误或已发 JSON 心跳后的终止 JSON 错误 | `error.metadata.kkai_image_retry_status=exhausted`，由 Sub2API 生成 | 两种可信终止错误都停止外层重试。财务仍依赖现有证据。 |

真实 SSE 的拟议终止事件如下。上游已发送的 HTTP 状态仍是 200，
NewAPI 在日志里记录逻辑错误，并去掉内部元数据后构造公共事件。

```text
event: error
data: {"type":"error","error":{"type":"upstream_error","code":"upstream_outcome_unknown","message":"Image outcome could not be confirmed.","metadata":{"kkai_image_retry_status":"exhausted"}}}

```

首期同时解析终止 SSE 和 HTTP 200 心跳后的终止 JSON，沿用已经验证的 HTTP 拒绝范围。
终止 SSE 和普通 JSON 先解析实际响应结构，再共用展示分类。
转发前采用现有公共错误过滤，从公共 `metadata` 中去掉三个内部字段
`kkai_image_retry_status`、`kkai_image_outcome` 和 `kkai_image_reason`，只保留服务器签发的公共描述。
其他非图片错误的既有转发策略照旧。

### 外层重试与传输

- 可信网关表示本请求已终止，或已经观察到原请求可能发送、响应已经开始、已有图或有可信使用量时，外层停止。复用 `ErrOptionWithSkipRetry` 与 `controller/relay.go:decideRelayRetry`。同一请求的源供应方与备用选择由 Sub2API 处理，NewAPI 的重试预算不能重复启动网关的内部预算。
- `relay/channel/api_request.go:doRequest` 已用 `httptrace` 标记 `WroteHeaders` 和 `WroteRequest`，并限制图片网关请求的 `GetBody` 自动重放。保持明确未发出的本地传输错误仍走现有路由决策。阶段不明确的 HTTP 错误交给受信响应判断，裸 403、HTML、截断和缺少受理证据均属于结果未确认。
- 当前 `ImageHelper` 对可信 200 响应消费失败已加跳过重试标记。普通非 200 错误和真实 SSE 终止事件仍须分别测试。下游已经提交 200 时通过原有错误事件输出公开信息。读取耗尽、取消和没有完成事件时，复用现有流结束原因。仅心跳、预览帧、`[DONE]` 不构成成品。
- 代码扩展前冻结双方协议样本，写明 HTTP 状态、SSE `type`、展示码、outcome 及 reason 键的精确位置、终止标志和兼容版本。网关应生成自有证据，不转发供应方原始同名键。光靠 NewAPI 文案或正则匹配不产生重试、拒收或退款授权。

## 展示码与响应契约

| 已验证场景 | 稳定展示原因 | 简体中文提示及行为 |
| --- | --- | --- |
| 受理或生图结果未知 | 复用 `upstream_outcome_unknown` 作为分类。加入必要的可信图片展示映射 | 上游返回错误，生图结果未确认。请保留请求编号。Studio 原任务处于核对期间时显示已有核对提示。普通 JSON 保留 502。 |
| 已提交，等待结果超时 | 复用 `image_request_timeout`，管理员阶段为 `poll` | 等待出图超时，尚未收到图片。请先核对原请求。首期保留网关已验证的 HTTP 状态，已发 200 时走错误事件。 |
| 已有生成活动，最终缺少可用结果 | 复用 `image_result_missing` | 已观察到生图活动，但暂时没有可交付的图片。请先核对原请求。超时和明确结果缺失各自使用已获证据，下载失败记录其自身阶段。 |
| 上游账号额度确定不足，且图服无合格备选 | 复用 `image_upstream_quota_exhausted` | 上游生图额度暂不足，请稍后再试。保留当前 502 展示合同，明确拒绝权由独立证明决定。 |
| 提交前短时并发占满 | 沿用受信入场限流分类和 429 | 生图服务繁忙，请稍后再试。仅有经现有解析校验的 `Retry-After` 时将提示转发。 |
| 当前无合格账号或入口不可用 | 首期引入双方明确约定的原因，沿现有能力保持兼容 | 当前没有可接单的生图账号，请稍后再试。503 切换前验收旧客户端、Sub2 路由和计费。未知上游 429/503 保留现有回退。 |
| 用户账户额度不足 | `insufficient_user_quota` | 账户可用额度不足，请补充额度后再生成。仍由 NewAPI 本地额度校验决定。 |

同步 OpenAI 错误沿 `controller/kkai_public_error.go` 的 `error.metadata.image_error` 和公共 `message` 传递。
保留原有上游状态与客户端协议，管理员用状态字段核对。
Studio 同步提交错误和 GET 历史任务沿现有 `image_error` 结构消费。
由 `relaykit/types/image_error.go`、`service/image_error_catalog.go`、三份 locale YAML 和
`web/default/src/features/image-studio/{schemas.ts,image-generation-error.ts}` 一起更新。
历史及未知枚举用已有安全占位，旧 frontend 的可选 schema 会忽略未知描述而继续读取任务。

`upstream_outcome_unknown` 目前已有粗分类及本地翻译键 `unknown_outcome`，`image_request_timeout` 已有粗分类。
这两个值尚未进入 `ImageErrorDescription.Valid` 与受信结果展示白名单。
若加入结构化描述，以白名单定义其 public reason，别名在服务端统一归一化。
保持内容策略、参数校验和引用图验证的既有优先级和结构。

## 账本、任务和余额

- 保留 `controller/image_studio_worker.go` 在 I/O 后读取持久化执行记录的顺序。只在 `queued`、`preparing` 且未派出时使用准备失败分支，使用 `CompleteImageExecutionWithDescription`。进入 `dispatching` 后，受理或用量不明走 `MarkImageExecutionUnknownWithDescription` 和原任务 outbox 对账。持有 fence、租约失败、任务重启或 duplicate callback 都沿同一工单恢复，不重新排队。
- 存量可信限流结算通过 `kkai_image_outcome=rejected`、可选 `kkai_image_reason=rate_limit`、受信 origin 和 Studio fence。普通 429 与已写 SSE 200 都不是这个证明。新增明确未受理类型前，核对网关是否已确认所有尝试，保留 `CompleteImageExecution` 的反证保护。无明确证明时保留资金待核对。
- `service/image_async_execution.go:CompleteImageExecution` 先核对 ready/staging 资产和 accounting intent。ready 数量与 intent 一致时据此结算，少于请求数时为 `partial`。限流怀疑与现有图片或记账线索冲突时返回 `ErrImageAccountingNotReady` 并继续核对。恢复期限结束按既有状态和资金规则收尾，保存原始展示描述。确认已扣、未决、零扣及部分交付均验收重复完成和旧 fence。
- 同步 `relay/request_billing.go:RefundFailedRequestBilling` 在最后一次有效尝试后处理，durable tenant 和 membership 上报使用量或未知结果的分支与普通钱包不同。尤其注意 `relay/channel/api_request.go:ConfirmedMembershipRejection` 在真正解析响应前读有限 body 再放回流，当前 502 与 503 不通过该函数的状态白名单。首期展示码不得扩展这条资金入口或清除旧的不确定标识。
- 图服 `charge=unused` 是上游帐号用量事实。NewAPI 用本地结算流水确认用户资金和记账次数，保持中间尝试的处理与最终交付各自有据。真实 SSE 断连用当前客户端断开计数策略，不擅自改成按客户端已读图片计费。

## 用量日志和权限

1. 在 `service/relay_error.go:ProcessChannelErrorAfterPolicy` 附近复用原始请求开始时间和一次失败时间读数。
   新图片日志可选 `other.duration_ms` 保存非负整数毫秒，`Log.UseTime` 保持现有整秒类型和旧 API。
   明确测得且小于 1 毫秒可显示「<1 ms」，未知起点省略字段。
   同步成功行按 `relay/image_handler.go:ImageHelper` 到 `service/text_quota.go:PostTextConsumeQuota`
   的消费写入链保存同一口径，覆盖即时写入和 Studio 计费回执。
   Studio 异步保留原始入队和执行时间，分别展示排队／任务耗时与单次 relay 耗时。
2. 在默认前端 `usage-logs/types.ts` 和共用 `TimingMetricsCell` 增加可选精度。桌面 `common-logs-columns.tsx`、移动 `common-log-mobile-card.tsx`、`details-dialog.tsx` 优先用毫秒，449 ms 按毫秒原值显示。旧日志有计时证据且 `use_time=0` 时显示「<1 秒」。缺起点或旧记录状态无法判定时显示「—」。管理员历史可展开 `request_policy[].elapsed_ms`，标注其尝试口径。CSV 在首期保留原格式及列名。
3. `model/log.go:recordRelayLog` 的 `created_at` 是写入时点。列表名称保持一致，运营追溯用请求编号与服务时间切窗。后台日志若使用同一请求时间线，禁止把尝试的最末 `elapsed_ms` 伪装成完整的跨服务耗时。
4. `other.image_error` 给结构化公开原因，`content_parts` 给可翻译的列表短句。管理员详情通过 `admin_info.image_upstream_error` 展示有限、脱敏的 HTTP 状态、稳定代码、失败阶段和请求相关性。扩展 `service/image_generation_diagnostics.go` 及默认端的类型、详情。外部供应方原 403 只在确实由可信网关提供时记录。HTTP 200 的真实 SSE 诊断同时保留传输状态和逻辑错误，避免覆盖。
5. 写入调用 `LogOther.SetAdmin`，读取由 `model/log.go:formatUserLogs`、
   `FormatAdminLogs`、`FormatRootLogs` 及实际日志接口权限保证隔离。
   管理端 `/api/log/` 用 `AdminAuth`，用户 `/api/log/self` 用 `UserAuth`，
   token 入口 `/api/log/token` 用 `TokenAuthReadOnly`。
   普通用户和 token 接口仅见授权范围内的请求号、公开原因与耗时。
   账号标识、供应方原始 body、提示词、附件、会话和凭据不得进入新增公开元数据或复制操作。
   前端隐藏仅负责展示。

## 首期验收

以下命令在实现后，从 NewAPI 应用 checkout 运行。
命令仅选择相关包与用例。新增同目录回归夹具纳入对应范围，失败时只复验受影响用例。

```sh
go test ./controller -run 'Test(ImageGatewayResultDiagnosticsPublicResponse|ImageErrorDescriptionAPIAndStream|ImageErrorDescriptionRateLimitEvidence|TrustedImage|GetAllLogsProjectsDiagnosticsForOperatorRole)'
go test ./controller -run 'Test(ImageAsyncWorkerPreservesRecoveryBudgetAndRefundsUnknownAfterDeadline|ImageAsyncWorkerEditExecutesAndArchivesExactlyOnce|ImageStudioSubmissionArchivesCompletedSSEAfterClientCancellation|RelayExhaustedPoolIsNotReplayed|MembershipUnknownOutcomeStopsOtherwiseRetryableChannelFailure)$'
go test ./relay/channel/openai -run 'TestOpenaiImage(JSONBridge|StreamHandler|DoResponse)'
go test ./service -run 'Test(ImageStudioRateLimitProofRequiresMatchingGatewayResponse|SyncImageGatewayRetryAfter|ImageGatewayProofRequiresOriginalVirtualHost|ImageUpstreamErrorDiagnostic|ImageErrorDescription(AttemptLogs|StoredFormat|AsyncReconciliation))$'
go test ./service -run 'TestImage(AsyncUnknownErrorClassificationPreservesBillingAndFence|AsyncDefinitiveProviderErrorRefundsImmediately|RateLimitRefundUsesOriginalFundingAtomically)$'
cd web/default
bun run test src/features/image-studio/api.test.ts \
  src/features/usage-logs/components/__tests__/image-upstream-error.test.tsx \
  src/features/usage-logs/components/__tests__/mobile-card.test.tsx
```

上线前还需从完整链路取得以下验收证据。

| 夹具 | 核验 |
| --- | --- |
| 普通非 200 JSON、已发心跳的 200 JSON 和真实 SSE | JSON 心跳夹具先提交 200 和空白心跳，再写终止错误正文。真实 SSE 写有效 `Content-Type`、心跳、实际 `data:` 字节和终止事件。三条路径各自验证公共响应、管理员诊断和外层补派 POST 次数。零图未知受理产生一次最终公开错误。 |
| 路由保护 | 裸 403、非可信 origin、重定向、Host 不匹配、重复键、有任务或输出证据的伪造拒收、截断、超长、先心跳后错误。不录入新的可信拒收或触发重复 POST。对已写流保留原输出。 |
| 限流与额度 | 明确入场拒绝传合格的 Retry-After，无效、重复及越界值省略。已提交不明的 429、503 与 502 分别验证未决。#1280 复刻在图服首账号生成 POST 为 0，备选成功为 1，NewAPI 外层 POST 为 1，只结算已交付的一张。 |
| 产出和资金 | 先写一张再失败、仅心跳、正常短批量、真实 SSE 断流及近截止晚到图。检查同步和 Studio 归档后的本地支出、储备、退款、成员配额、token 账本及原始任务状态，重复回执保持幂等。 |
| 历史兼容与授权 | 三种 locale、旧错误体、未知枚举、历史 0、449 ms、正常分钟记录，分别检查桌面、移动、详情、公开 API 和脱敏管理员接口。排除普通用户从 API 或 CSV 读到管理员信息。 |

## 兼容发布与回退

- 先部署兼容旧版 Sub2API 的 NewAPI 消费方，再打开网关新错误和证据的发送。联调同时跑旧 NewAPI／新网关、和新 NewAPI／旧网关。确认旧解析器接到新增元数据走安全通用提示，且旧限流退款不会被混合新字段错误触发。旧 Studio 任务与日志继续可读，新增字段放入既有 JSON，无 DDL。
- 上线形态按当前基础设施和应用发布手册选择。后端与默认前端联改走本地不可变镜像和相应外部前端路径。format 1 由精确配对验收，format 2 以线上已安装控制器能力及 API 契约为准。先验证旧前端能读取候选后端，再验证新前端能读取相邻后端与回退版本。
- 隔离候选覆盖文生图、参考图编辑、真实 SSE、Studio 部分结果和账本。验收生产版本、有效路由、灰度分档、错误聚合及回退就绪按现行手册执行。按模型和生成方式记录请求级错误率、未知受理、毫秒时延和重复 POST。观察到重复提交、误退款、缺图却结算或权限泄漏时停止放量并走现有控制器回退。

[NewAPI 发布入口](/Users/tokk/Documents/Codex/runbooks/newapi-upgrade-and-deployment.md)
