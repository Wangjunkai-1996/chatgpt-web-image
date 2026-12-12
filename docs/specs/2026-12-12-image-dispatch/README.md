# 生图可靠性修复开发与联调

2026-12-12 · 四个服务已完成本地代码改动。以 [总体方案](../2026-12-12-image-dispatch-retry-and-errors.md) 的事故证据和功能范围为准。各服务的源码基线、开发入口和预期用例见分工文档。

| 负责人 | 实施内容 | 交接物 |
| --- | --- | --- |
| [图服](cgimg.md) | #1280 提交前零额度、最终 POST 明确拒绝、租约与结算、迟到结果、冷却和试派 | 候选筛选、持久证据、兼容的错误输出、AUTH 回执样例和真实 POST 计数 |
| [Sub2API](sub2api.md) | 混合路由的实际派发证明、备选预算、部分结果、三种响应终态、运营诊断 | 旧版与新版响应样例、全请求的实际派发计数、图片角色发布结果 |
| [NewAPI](newapi.md) | 可信错误与标记消费、同步和 Studio 停止重试、用户结算、错误描述与毫秒日志 | 成功和未决任务账本、JSON/SSE 客户端输出、日志及权限测试 |
| [AUTH](auth.md) | 冷却回执、可派汇总、同步与版本围栏、暂停和管理员展示 | 新旧回执及同版本更新样例、汇总测试、状态与操作验收 |

## 开发约定

1. 图服只补派已证明未提交或明确未受理的图位。Sub2API 在本期混合路由内负责等价备选入口。NewAPI 消费可信终止证明，保持同一请求的重试预算。三层均按真实派发计数，收到错误、选中候选、启动 worker 和真正发出 POST 分别记载。
2. 真实生成结果、已确认用量、外层停止重试、上游明确拒绝分别取证。已经存在的未知尝试不能由后来的拒绝抹去。有确认成图时按实际交付数结算，未知账项依现有规则保留，未经证明的重提和重复结算均为零。原任务的迟到结果通过同一提交标识读回。
3. 复用现有租约、结算、错误目录和回执格式。提交或结算受进程重启、写失败、角色取消、请求超时及管理变更影响时，测试须核对持久状态和后续行为。所有接受证明的入口校验来源、字段、版本和当前请求位置。部署使用既有控制器与回退操作。
4. 同一跨服务样例保留 NewAPI 请求 ID、Sub2API 请求 ID、允许列表内的阶段与逻辑状态、图服诊断 ID、派发次数和交付张数。AUTH 通过已存在的版本或诊断字段核对。普通用户只接收安全文案和可对照的请求编号。脱敏夹具不包含凭据、提示词、上游原始响应、内部地址和签名下载 URL。

## 冻结响应和回执契约

| 传递边界 | 兼容和新增字段 | 使用条件 |
| --- | --- | --- |
| 图服 → Sub2API | 保留旧 `error.type/code/message/param` 形状和既有状态，包括 `image_upstream_quota_exhausted`。新展示码由接收端先支持。 | 旧 Sub2API 对状态、错误码和字段数有严格限制。图服额度展示码只描述已获知的额度原因。 |
| Sub2API → NewAPI，普通 JSON | 继续使用响应头 `X-Sub2-Retry-Status: exhausted`。既有可信限流响应沿用 `error.metadata.kkai_image_outcome=rejected`、`kkai_image_reason=rate_limit`。 | 受信图片入口的终止头用于停止重试。现有已验证的限流证明按已存在的结算条件消费。 |
| Sub2API → NewAPI，已提交的 SSE 与 HTTP 200 JSON 心跳 | 保持实际 HTTP 状态与响应格式。在终止错误中使用拟新增的 `error.metadata.kkai_image_retry_status=exhausted`。 | 终止字段只用于停止重试。可与独立核验通过的既有限流字段共存，首期不扩大其资金证据范围。NewAPI 转成公开错误前过滤内部字段。 |
| 图服 → AUTH | 可选 `dispatch_block_reason=image_poll_cooldown` 和 UTC RFC3339 `cooldown_until`。遇到优先级更高的阻塞保留该阻塞，冷却时间可独立回传。 | 可派统计以图服资格及新鲜回执为准。可信余额、冷却和人工意图独立呈现。到期试派由图服独占租约限制。 |
| NewAPI → 用户与管理员 | 既有错误分类和公开描述。用量日志新增可选 `duration_ms`，沿用 `use_time`。 | UI 优先显示精确毫秒，缺失和已知小于一秒使用对应历史表现。受授权详情才展示内部阶段、请求 ID 和脱敏尝试数据。 |

首批共享夹具需固定方法、路径、媒介、状态、有效和无效字段、终止事件及预期 POST 数。明确未受理的最终 POST 429，以及 #2692 的供应方 403，分别以脱敏样本证明契约。#2692 当前只有 HTTP 状态及日志，按受理未知处理。冷却初值为两笔、6 小时及 60 分钟，投产参数以历史回放及容量影响为依据。

## 端到端验收工作表

| 总体方案条目 | 夹具和关键判定 | 牵头与验收证据 |
| --- | --- | --- |
| G1 · #1280 提交前零额度 | 从本地 1 张复核成实时 0 张。首账号 0 次最终 POST 与 `unused`，备选恰好 1 次并有可解码的图。无备选仍报告额度不足。写入失败时备选 POST 为 0。 | 图服主责，AUTH 核实零额度与不可派，NewAPI 核实只结算交付的 1 张。 |
| G2 · 可信最终 POST 拒绝 | 验证完整 429、普通 429、截断或冲突错误、租约过期或版本变动。受理明确时成功补派，未知时保留持久证据并停止。 | 图服主责，核对首选和备选的真实 POST 和用量事件。 |
| G3 · 短 403 与混合换路 | 用首跳外部与首跳图服分别覆盖明确未发送、可信未受理、裸 403、未知 JSON、HTML 和截断。只有可安全补派的用例有一次备选 POST。 | Sub2API 主责，NewAPI 核对接收到终止标记后的外层 POST 数。 |
| G4 · 轮询超时、迟到与下载 | 迟到图只能从原提交找回。无引用、错误关联、轮询超时与下载失败分别断言，重复 POST 为 0。保留提交及用量未决记录。 | 图服主责，Sub2API 和 NewAPI 核对展示与受理语义。 |
| G5 · 批量、断流与双层计费 | 部分可解码图片后断开，夹带拒绝证明、重复事件、任务 ID 或未知受理。保留原图片和用量，验证每个图位的实际派发和费用。 | 三服务分别核对图服账号账本、Sub2API 使用量和 NewAPI 用户流水，含 Studio 原任务及同步入口。 |
| G6 · 状态与错误传递 | 普通 JSON、HTTP 200 JSON 心跳与真实 SSE 分别走原入口。验证额度、容量、超时、结果缺失、参数及结果未知。篡改来源或字段均无账务授权。 | Sub2API/NewAPI 共享样例。验收 API、Studio、历史记录和管理员详情。 |
| G7 · 冷却、试派和人工暂停 | 验证并发、重启、余额复查、过期回执、重复回执、人工暂停与冷却到期竞态。冷却和暂停账号从可派汇总排除。到期合格时仅一笔生成租约。 | 图服/AUTH 共享回执样例。核对 #2654、#2686 的既有人工管理状态。 |
| G8 · 用量时间 | 同一请求从实际时间记录 `449 ms`，再验证历史小于 1 秒、未知和普通秒级请求。管理和普通用户权限分别断言。 | NewAPI 主责，核对真实 API 字段和桌面、移动、详情的格式。 |

完整链路用可控上游响应实际穿过图服、Sub2API 和 NewAPI，以真实接收的请求、返回图片可解码结果及两侧结算为准。同步文生图、参考图编辑、原生流、批量与 Studio 均走生产同类入口。对每项填写当前实现提交、夹具入口、执行命令、实测 POST、成图与结算、未覆盖项。

## 本地实施记录

| 条目 | 已核对行为 | 仍需验证 |
| --- | --- | --- |
| G1 | 模拟最后一张从 1 变 0，首账号最终 POST 为 0，账本 `unused`。备选最终 POST 为 1 并交付图片，账本 `used`。无备选仍返回额度不足。 | 完整三服务链路的用户与账号两侧结算。 |
| G2 | 合成 429 样本覆盖完整错误、重复键、截断、超限及工作版本变化。只有当前租约结算成功且证据齐备才允许补派。 | 投产前核对真实供应方的脱敏拒收响应契约。 |
| G3 | 三个 multipart 首跳 403 夹具各发出一次上游 POST，备选 POST 为 0。Sub2API 返回 `upstream_outcome_unknown`。 | #2692 的供应方未提供可验证的 403 拒收细节。 |
| G4 | 结果超时后最多一次同会话补读。晚到结果可以交付，读到图片引用后无法取得文件记下载失败，两者均无重复生成 POST。 | 用历史样本度量补读挽回率和延迟。 |
| G5–G6 | Sub2API 的原始响应经 NewAPI 文生图和 multipart 编辑入口，覆盖普通 JSON、200 JSON 心跳、SSE 及旧错误契约。8 例各有首选 POST 1 次、备选 0 次。部分 SSE 保留已交付的图片与结算计数。 | 对同一批量和 Studio 请求核对完整链路的两侧持久流水。 |
| G7 | 图服真实管理回执通过 AUTH 本地对账。正余额仍按冷却剔除，旧别名无法绕过，到期用独占租约接一笔试派。新旧图服数据卷均可读取，旧图服调度会忽略新冷却字段。 | 历史超时回放、生产容量评估、旧 AUTH 消费新回执及浏览器验收。 |
| G8 | NewAPI 使用毫秒记录生图耗时，桌面和移动端兼容秒级旧记录。管理员可区分真实 SSE 的 HTTP 200 和逻辑 502。 | 生产同一请求的客户端与日志对照。 |

图服两项合格超时的观察窗为 6 小时，冷却 60 分钟。工作区尚未生成各服务的发布提交。上线按接收端先行和各服务发布手册执行。

### 定向验证命令

图服两批分别通过 182 和 103 项，含重叠用例。两轮均有已存在的 Starlette 测试客户端弃用提示。用前一版源码与当前源码互读两代临时账号存储，两种组合均通过读取和用量检查。

```sh
uv run --no-sync pytest -q tests/test_http_preflight_terminal.py tests/test_http_managed_result_recovery.py tests/test_http_dispatch_failures.py tests/test_http_dispatch.py tests/test_http_quota_recheck.py tests/test_http_api.py
uv run --no-sync pytest -q tests/test_http_managed_result_recovery.py tests/test_http_image_poll_retry.py tests/test_http_quota_recheck.py tests/test_http_rejected_stream.py tests/test_vendor_contract.py
```

Sub2API 在 `backend` 目录运行，两个 Go 包均通过。

```sh
GOPROXY=off GOSUMDB=off go test -timeout=90s -tags=unit ./internal/handler ./internal/service -run 'Test(OpenAIGatewayHandlerImages_|OpenAIGatewayServiceForwardImages_OAuthBatch|OpenAIImages(Keepalive|Provider)|ForwardOpenAIImagesAPIKey_)'
```

NewAPI 后端定向通过，前端 37 项通过，类型检查和改动文件 lint 通过。前三行在应用根目录执行，末三行在 `web/default` 执行。

```sh
go test ./controller ./service ./relay/channel/openai -run 'Test(ImageGatewayResultDiagnosticsPublicResponse|ImageErrorDescription|TrustedImage|GetAllLogsProjectsDiagnosticsForOperatorRole|ImageStudioRateLimitProofRequiresMatchingGatewayResponse|SyncImageGatewayRetryAfter|ImageGatewayProofRequiresOriginalVirtualHost|ImageGatewayTerminalRetryMarkerIsScopedAndStopOnly|ImageUpstreamErrorDiagnostic|ImageAsyncUnknownErrorClassificationPreservesBillingAndFence|ImageAsyncDefinitiveProviderErrorRefundsImmediately|ImageRateLimitRefundUsesOriginalFundingAtomically|RelayExhaustedPoolIsNotReplayed|MembershipUnknownOutcomeStopsOtherwiseRetryableChannelFailure|OpenaiImage(JSONBridge|StreamHandler|DoResponse))'
go test ./controller -run 'Test(ImageAsyncWorkerPreservesRecoveryBudgetAndRefundsUnknownAfterDeadline|ImageAsyncWorkerEditExecutesAndArchivesExactlyOnce|ImageStudioSubmissionArchivesCompletedSSEAfterClientCancellation)$'
go test ./controller ./service -run 'Test(ImageAsyncWorkerPolicyRejectionRefundsWithoutResubmitting|ClassifyImageGenerationErrorUsesStructuredDiagnostics|ImageGatewayTerminalRetryMarkerIsScopedAndStopOnly|ImageAsyncDefinitiveProviderErrorRefundsImmediately|ImageRateLimitRefundUsesOriginalFundingAtomically)$'
bun run test src/features/image-studio/api.test.ts src/features/usage-logs/components/__tests__/image-upstream-error.test.tsx src/features/usage-logs/components/__tests__/mobile-card.test.tsx
bun check -b
git diff --relative --name-only -z -- '*.ts' '*.tsx' | xargs -0 node_modules/.bin/oxlint -c .oxlintrc.json
```

AUTH 两个 Go 包定向通过，Node 14 项通过，界面扫描通过。实际图服回执的临时联调通过 8 例。

```sh
go test ./internal/store -run '^TestImage(Supply(UsageDiagnostic|GeneratedImagesAcrossProducerUpgrade|ReadyReceiptCannotRestoreUnknownQuota|OverviewAndQuotaOrder|SettingsAndActionCAS|RejectsStaleLoginAndRemoteRevision|PlanReviewStopsAfterManualPause)|RemoteAccountCooldownTime|BatchLoginQuotaUnknownRuntime|BatchLoginConcurrentReceipts|BatchLoginPauseAndTrialBoundaries|DirectOverviewAndReceiptHistory)$' -count=1
go test ./cmd/server -run '^TestImageSupply(RecoversLostReceiptAfterRestart|ArchivesSupersededOperationThroughReadOnlyPoint|ClientRejectsRedirectsAndInvalidPointReceipts|AccountsSortQuery)$' -count=1
node --test cmd/server/free-image-supply.test.cjs cmd/server/image-supply-quota.test.cjs
/Users/tokk/.codex/skills/impeccable/scripts/impeccable detect --json --changed
go test -overlay /tmp/kkai-auth-image-receipt.7BaqgP/overlay.json ./cmd/server -run '^TestImageSupplyRealCgimgReceiptBytes$' -count=1 -v
```

Sub2API 原始响应联调使用临时 Go overlay。第一条在 Sub2API 的 `backend` 目录，后两条在 NewAPI 应用根目录。Sub2API 产生 4 种响应，NewAPI 的文生图和编辑入口各消费 4 种。

```sh
KKAI_MARKER_FIXTURE=/tmp/kkai-image-marker-wire.9D77gE go test -tags unit -overlay /tmp/kkai-image-marker-wire.9D77gE/sub-overlay.json ./internal/handler -run '^TestOpenAIGatewayHandlerImages_(WebImageReplayBoundary|WebImageResultErrors|FailureMarkerAfterCommittedJSONWhitespace|WebImageAdmissionAfterKeepalive)$/^(bare_edit_403|request_timeout_committed_stream)$' -count=1 -v
KKAI_MARKER_FIXTURE=/tmp/kkai-image-marker-wire.9D77gE go test -overlay /tmp/kkai-image-marker-wire.9D77gE/neu-overlay.json ./controller -run '^TestRelayExhaustedPoolIsNotReplayed$/^(request_budget_does_not_reset_on_backup|terminal_JSON_after_committed_heartbeat|terminal_JSON_after_committed_heartbeat_without_marker|terminal_event_after_committed_SSE_heartbeat)$' -count=1 -v
KKAI_MARKER_FIXTURE=/tmp/kkai-image-marker-wire.9D77gE go test -overlay /tmp/kkai-image-marker-wire.9D77gE/neu-overlay.json ./controller -run '^TestRelayExhaustedPoolIsNotReplayed$/multipart_edit$' -count=1 -v
```

四个工作区的 `git diff --check` 均通过，全量测试跳过。

## 兼容、上线与回退

1. 图服内部额度重选先用旧下游协议验证，保留已有错误形状。独立验收新图服＋旧 Sub2API、新图服＋旧 AUTH 及新旧图服数据卷。通过后可按图服手册独立交付；涉及新回执或错误字段时，按接收端实际能力安排启用。回退旧图服前按手册控制流量，防止旧版本跳过冷却或忽略未确认账项。
2. 跨层新错误和终止字段按消费者先行。NewAPI 先验收旧 Sub2API，随后 Sub2API 验收与新版 NewAPI 和旧图服的组合，再启用新版终止字段和混合路由。AUTH 验收新旧图服回执的组合和旧 AUTH 消费新回执的影响。遇到旧消费者无法安全回退的组合，先回退生产端字段或停用对应路由。
3. 发布前重新确认 #17630 的有效路由、手工暂停回执及回滚身份。完整测试先在隔离链路执行。生产受控检查按对应手册覆盖私有图服的真实入口、参考图与备用路径。检查结果以同一请求的实际路由、有效图片与结算核对为准。
4. 按模型、路由、生成或编辑记录样本数，比较成功率和延迟 P95、轮询超时、补派挽回、冷却后首单、容量拒绝、重复 POST 与未确认账项积压。重复提交、重复扣费和候选版本特有故障触发停止放量。回退依照各服务现行控制器与手册，保存人工操作、租约和未决账项。

[图服发布说明](../../../deploy/README.md) · [Sub2API 发布手册](/Users/tokk/Documents/Codex/runbooks/sub2api-upgrade-and-deployment.md) · [NewAPI 发布手册](/Users/tokk/Documents/Codex/runbooks/newapi-upgrade-and-deployment.md) · [AUTH 发布说明](auth.md)
