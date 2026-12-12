# Sub2API 图片派发与重试开发说明

2026-12-12 · 待开发与验收。Sub2API 本地基线为 `release/v0.2.28-kkai` 的 `3d63c1f4aae15e79b591c51bf7e9ffd1d16dd683`，与事故时图片角色源码对应。[总体方案](../2026-12-12-image-dispatch-retry-and-errors.md)

## 事故路径与改动范围

渠道 #49 的 4 笔短失败都经过 OpenAI 兼容的参考图编辑入口。Sub2API 发给外部账号绑定 #2692 后收到 403，记录 `openai.images.upstream_failover_switching` 并选中图服绑定 #17630。该绑定在真正发送之前发现同请求仍有未确认派发，返回 502 和 `X-Sub2-Retry-Status: exhausted`。首次 POST 为 1 次，备选 POST 为 0 次。事故记录只有 403 和换路日志，#2692 的错误正文类型及生成是否受理仍未知。

4 笔长失败均实际发到 #17630，图服内部提交后轮询结果超时。Sub2API 无法仅凭收到的 502 判断上游是否扣额或迟到出图。图服负责在原会话内补查和处理其 OAuth 租约，Sub2API 负责区分请求的下游转发表现并保留可关联的结果原因。

首期修改同步 OpenAI 图片路径中配置了私有图服的混合路由，覆盖图服与外部 API 的任意排列和同账号重试。OpenAI 响应接口内部调用图片工具、其他平台图片实现、Sub2API 自有 `/async` 路由走各自的执行路径。NewAPI Image Studio 的工作进程调用同步图片接口时适用本说明。纯外部 API 图片组现有通用 502 换路有测试约束，扩大范围需另行评估。

## 现有入口与数据流

| 文件 | 运行中的职责和改动位置 |
| --- | --- |
| `backend/internal/server/routes/gateway.go` | `/v1/images/generations`、`/v1/images/edits` 及无前缀兼容路径转给图片 handler。独立注册的 `/async` 使用不同 handler。 |
| `backend/internal/handler/openai_images.go` | `OpenAIGatewayHandler.Images` 解析模型、大小、引用图和流模式，经现有准入及余额预留后选账号、拿并发槽，再调用 `ForwardImages`。现有切换预算、同账号计数、私有图服繁忙状态和请求上下文在此维护。将换路前的累计证据检查放在此处，覆盖同账号与跨账号两种重试。 |
| `backend/internal/service/openai_account_scheduler.go`、`openai_gateway_scheduling.go` | `SelectAccountWithSchedulerForImages` 按分组、模型、图片能力、排除集调用调度器，现有条件满足时从 native 能力回退 basic。沿用快照、组内过滤及最后调度检查。 |
| `backend/internal/service/openai_images.go` | `ForwardImages` 分流 API Key 与 OAuth 类账号。`forwardOpenAIImagesAPIKey` 根据 `IsChatGPTWebImageAccount` 识别图服绑定，当前在该分支前半段检查 `rejectionEvidence.outstanding`。组装请求、选择上游错误分支及解码非流式结果也在此处。 |
| `backend/internal/service/openai_images_failure.go` | `TrackRateLimitRejections` 为本次请求初始化一份 `imageRejectionEvidence`，已有 `dispatch`、`rejected`、`lastRateLimited` 与严格响应解析。扩展提交前拒绝证明和与累计尝试的关联。 |
| `backend/internal/service/openai_images_responses.go`、`openai_images_direct.go` | 保留 OAuth 的本地原生通道、Responses 适配和批量拆分，核对这些出口的实际 POST、流内错误和部分交付。复用现有 `writeOpenAIImagesUpstreamErrorResponse`、`buildOpenAIImagesStreamErrorBodyFromUpstream`。 |
| `backend/internal/service/openai_pre_send_transport_error.go` | `trackOpenAIUpstreamSend` 与 `mayFailover` 使用 httptrace 加明确的连接前失败证据判断是否未发出。收到响应头、写请求或仅缺少 trace 均不能确认未发送。 |
| `backend/internal/handler/openai_gateway_handler.go`、`ops_error_logger.go` | 已有最终错误写出和运营记录。用图片分支调用既有错误写出，核对响应提交后的记录和终态归因。 |

`imageRejectionEvidence` 当前是请求内存状态，跨重选和批量解析结构副本共享。同请求内每次派发前 `dispatch()` 增加 `outstanding`，收到被该路径承认的拒绝或传输确认未发出才 `rejected()`。API Key 这条路径可以为明确限流或当前定义的部分 502 错误消账，普通 403 无对应消账分支。通用 `shouldFailoverOpenAIUpstreamResponse` 又可把 403 判为可切换，形成先选中后终止。已有 `hasUnprovenOutcome` 和 `ImageOutcomeDefinitive` 另外承担既有响应分类，尤其涉及通用 `image_provider_error`。首期内部派发资格需要单独核实这两个旧语义是否提供足够的未受理证据。

## 实现顺序

### 1. 在请求开始确定混合路由范围

- 在 `Images` 的现有调度准备阶段获取稳定的请求级判定。以本次生效的候选组和正常路由可达范围为准，复用组与账号的既有配置视图、平台及模型能力过滤和 `IsChatGPTWebImageAccount`。实现前核对现用快照是否可读出配置绑定与当前健康过滤的区别。
- 私有图服因并发、冷却、临时停止调度或当前排除集被过滤时，原混合路由仍按同一提交保护处理。通过一次请求判定保持重选前后行为一致。既有读取接口无法可靠识别时，先确认最窄的配置来源和未知时的保护行为，避免临时用当前选中账号推断整个组。
- 不硬编码 #49、#20、#2692 或 #17630。现有模型映射、能力、优先级、账号并发槽和请求限制继续参与首次选择与备选资格判断。多个 ID 绑定同一个私有图服时，共用既有 `webImageBusy` 资源边界。

### 2. 从实际派发点记录证据

| 尝试状态 | 判定依据 | 同一图位可再发 |
| --- | --- | --- |
| 本地未开始 | 参数、资格或并发槽在调用传输前完成判定 | 账号和路由级失败走现有调度，参数和内容类失败结束请求 |
| 运输层证实未送出 | `mayFailover` 识别到具体提交前故障，同时传输信息无请求写出迹象 | 可在预算内切换 |
| 可信供应方明确未受理 | 完整响应通过受信路径、结构和明确稳定错误码核验，当前无任务、图片或冲突字段 | 仅账号和路由类拒绝可在预算内切换 |
| 已发出且未确认，或已受理但未完成 | 裸 403、未知代码、截断、HTML、发送后断链、轮询超时、任务 ID 已出现但无结果 | 结束同一图位的重提 |
| 已有部分或完整成图 | 现有解码与计费路径确认可交付的最终产物 | 保留有效结果，完成该图位 |

- 复用 `imageRejectionEvidence` 持有请求级证据，在 `doOpenAIUpstream` 和受支持的等价运输边界前增加本次尝试。检查 API Key、OAuth 适配、OAuth batch 和 direct 嵌套分支的调用顺序。现有计数以单请求同步派发为前提，若同一分支包含多张原始图位或嵌套回退，使用各自的尝试身份或调用范围单独销账。后来的拒绝只对应当前尝试，前次未知仍留在累计状态。
- 选中账号、拿槽失败、构建请求失败和切换动作各自记录，供事件关联。真实发送计数以传输回执与隔离夹具的 HTTP 服务端 POST 次数交叉核对。保留请求调用运输但发送状态未知的类别，避免把所有 `doOpenAIUpstream` 调用展示为已到达供应方。
- 外部供应方只接受经文档或脱敏生产样本核验的拒绝契约。复用受大小限制的完整读体、UTF-8 和重复 JSON 字段检查。使用可信来源、端点、实际 HTTP 状态、受控 `type` 与 `code` 组合，校验字段类型并排除任务 ID、部分结果、混合成功和冲突结构。传输中的截断、重定向信任变化或源不可核对时维持未知。上线前登记已验证的供应方、代码及未受理证明，#2692 暂无已验证的 403 契约。
- 现有 `explicitImageRateLimit`、`webImageAdmissionRejection`、`explicitCodexImageEndpointRejection` 用于各自协议。图服 `server_busy` 依赖私有服务的准入语义，普通 API 的 429 或通用 502 仍需核对既有受理与账务规则。可信确定失败与证明从未受理分别保存。调用 `stripUnprovenImageFailureCode` 的透传路径须先清理外部供应方自带的内部证明字段和新增的终止标记，再由 Sub2API 根据本次请求决定写入哪些字段。

### 3. 在继续前应用累计证据

```mermaid
flowchart TD
    A["处理实际转发结果"] --> B{"有已确认最终图片？"}
    B -->|有| C["交付并计费确认的图片"]
    B -->|无| D{"明确参数或内容错误？"}
    D -->|是| E["结束并返回具体提示"]
    D -->|否| F{"同一图位的先前尝试均可证明未提交？"}
    F -->|否| G["保留结果待核对并结束重试"]
    F -->|是| H{"故障可换路且仍有预算？"}
    H -->|是| I["按现有规则最多发一次备选"]
    H -->|否| J["返回现有终态及可用原因"]
    I --> A
```

1. 在 `Images` 每次处理 `UpstreamFailoverError` 时，先执行现有写出状态、取消和截止检查，再判断本次错误类别及累计证据。只有前次尝试均可证明适合重提、未输出有效图片且内外预算允许时，才进入同账号等待或备选选择。
2. 混合路由默认最多实际发出一个备选 POST。同账号重试和跨账号换路共享这一预算，候选过滤及拿槽失败不消耗真实转发预算。复用当前 `maxAccountSwitches`、账号池重试约束、`Retry-After` 和剩余请求截止时间，采用其中更窄的允许范围。现有不同原始图位的派发规则单独计算。
3. 已受理或未知的失败在原出口收束。复用现有 `NextAccountStop` 语义及稳定展示错误，按实际响应提交状态写出终止标记。成功输出或部分输出一旦确认，保留其数据和使用量，按现有输出规则终止整批重提。保留 APIKey 整批透传和 OAuth 把仍未派发图位按原批次推进的行为，遵守现有中断逻辑。
4. 将通用判定应用于备选为伙伴 API 和备选为图服的两种情况。保留 `forwardOpenAIImagesAPIKey` 中图服发送前保护，作为直接调用或遗漏路径的兜底。完整验证新判定后再评估能否消除重复判断。
5. 失败归属区分已实际尝试的上游与仅被调度选中的备选。保护在备选发送前结束时，备选的账号健康与上游失败计数保持原有状态。后续独立请求继续按现有真实故障及健康信号选路。

## 下行契约与观测

| 场景 | Sub2API 输出与 NewAPI 接收要求 |
| --- | --- |
| 结果未确认，响应头可写 | 拟用现有 NewAPI 展示分类 `upstream_outcome_unknown`，通过约定的结构化图片错误传递。保留 HTTP 502 与 `X-Sub2-Retry-Status: exhausted`，现有消费者可安全结束。最终 JSON 类型和字段与 NewAPI 联调后冻结。 |
| 已受理后结果缺失或超时 | 图服有确切生成信号、未取到图片时可沿现有 `image_result_missing` 受信结构传递。图服有结构化超时时，新版消费者用 `image_request_timeout` 和阶段展示，沿旧状态处理兼容。普通超时不推断生成或额度。 |
| 已确认额度错误 | 私有图服 `image_upstream_quota_exhausted` 已有 502 结果描述路径。该展示码可能对应提交前核实或提交后的拒绝，Sub2API 在两种情况都维持旧安全行为，换号证明由图服负责。 |
| 明确图片准入限流 | 保留现有 HTTP 状态和 `Retry-After` 约束，满足 `ImageRateLimitRejectionMetadata` 时在 `error.metadata` 写 `kkai_image_outcome=rejected` 与 `kkai_image_reason=rate_limit`。存在未确认尝试时不发拒绝证明。NewAPI 仍按可信来源、限流响应和执行租约验证账务证据。 |
| 已提交真正 SSE | 保留已经发出的状态、Content-Type 和 `event: error` 格式。在终止错误的原有 `error` 对象中合并 `metadata.kkai_image_retry_status=exhausted`，标记已结束本次路由的重试责任。既有通用流内 writer 尚未写入此字段。 |
| JSON 心跳已提交 HTTP 200 | 保留 HTTP 200、原 Content-Type 与 JSON 正文。使用同一个终止错误结构，在 `error.metadata` 追加 `kkai_image_retry_status=exhausted`，已发出的响应头保持其实际值。 |
| 进度帧后断开或部分输出后失败 | 传输结束不能覆盖已观察到的最终图片。已输出部分图片则返回、归档及计费对应部分。仅有进度或预览且终态缺失时，保留未知，外层通过既有保护阻止重提。 |

`X-Sub2-Retry-Status: exhausted` 和新增的 `error.metadata.kkai_image_retry_status=exhausted` 均只阻止 NewAPI 自动重发。可写响应头的普通 JSON 继续使用原有头标记和原 HTTP 状态。响应已经提交时，用对应正文的终止错误传递等价标记。NewAPI 从已验证的 Sub2API 图片来源和完整终止错误识别正文标记，公开错误仅保留约定错误码、提示和请求号。

同一个 `error.metadata` 可以同时携带终止标记与经过独立校验的 `kkai_image_outcome=rejected`、`kkai_image_reason=rate_limit`。追加标记时合并字段并保留既有拒绝证明，单独出现时只应用停止重试判断。现有退款及重新入队仍由受信限流结果、结构和 NewAPI 执行租约共同决定。SSE 及 JSON 心跳的已提交场景使用各自现有的财务证据入口及约束，且未知码、重复字段、截断和其他供应方伪造字段均不产生已拒绝或可退款结论。

复用现有结构化日志、`OpsUpstreamErrorEvent` 和请求级终态。必要时在真实派发处记录转发开始及证据结果，在 `Images` 记录停止或选中备选。输出关联字段包括 Sub2API 请求 ID、传入关联 ID、受控上游请求 ID、路径、路由模型、运营用绑定 ID、请求内序号、原始图位索引、发送状态、受理状态、真实提交次数、受控状态与错误代码、终态和确认产出数。保留可用的图服诊断关联 ID。禁止记录完整正文、令牌、提示词、参考图片和原始文件地址。对于当前错误日志未覆盖或只写 debug 的结果，先确保短失败能按同一请求 ID 查到受控证据，避免重复记流水。

| 运营计数 | 取值规则 |
| --- | --- |
| 首选和备选选择数 | 账号符合筛选后才计一次选择，后续拿槽失败时仍可关联到这次选择。 |
| 实际发送和送出未知数 | 有连接写入、响应或可信传输回执时归到实际发送。未建立明确证明时单列未知。隔离验证以夹具收到的 POST 计数。 |
| 确认未受理和受理未知数 | 按最终留存的尝试证据计数。HTTP 403 仍保留原始状态，归属未知时不推断原因。 |
| 最终结果 | 按外层请求 ID 去重，成功和部分成功单列。图服内部换号次数来自原图服请求及其诊断记录。 |

## 定向测试

以 `openai_images_failure_contract_test.go` 的 `imageFailureSequenceUpstream` 与 `TestOpenAIGatewayHandlerImages_WebImageReplayBoundary` 为准，扩展真实 multipart 和实际调用账号序列断言。结构化错误使用完整受控夹具，已受理未知的分支断言没有后续 POST。

| 用例 | 断言 |
| --- | --- |
| 混合路由外部 API → 图服，三种裸、HTML、截断 403 | 实际 POST 1 次，备选 0 次，输出未知及终态。日志能说明第一跳 403，并区分发现候选和发送。 |
| 混合路由外部 API → 外部 API，另有图服绑定暂不可派 | 未确认的首跳仍阻断，验证保护依据在整个请求内稳定。 |
| 可信受理前账号拒绝 → 等价备选，或传输确认未发送 → 备选 | 首种由上游拒绝，第二种首选没有收到 POST。备选收到恰好 1 次，返回可解码的图。 |
| 已知输入、内容、模型能力限制 | 现有参数和内容错误保持对应提示。确认可归属于单账号权限的模型错误走明确受理前拒绝规则。别把公共模型不支持当容量或账号故障。 |
| 已确认拒绝但超预算、已取消、已写有效图片，或备选是同资源的额外绑定 | 备选额外 POST 为 0 次。原账号已有授权的忙重试单独验证可信 `Retry-After`、无等待预算和重复绑定。 |
| 未知尝试后收到另一次明确拒绝，或伪造证据、重复字段、任务回执混入 | 累计未知状态仍在，拒绝元数据不外发。 |
| 一张已完成后链路断开，或批量部分成功，或只有预览后中断 | 交付与计费均按确认图片。已执行图位不重发，未发图位只按既有策略推进。 |
| 无候选、私有入口停用、私有准入忙、零额度结果 | 各自的错误原因可识别。候选不足、HTTP 429 和额度提示分别保留真实来源与对应契约。 |
| 响应前错误、JSON keepalive 后 HTTP 200、SSE 错误帧 | 响应前错误保持原状态和 `X-Sub2-Retry-Status: exhausted`。已提交场景保持原状态和格式，并在终止错误中发 `error.metadata.kkai_image_retry_status=exhausted`。三种路径均验证 NewAPI 备选 POST 为 0。 |
| 单独终止标记、限流证明与终止标记共存、伪造标记 | 仅有 `kkai_image_retry_status` 时没有拒绝或账务授权。结构、来源及请求证据均符合既有限流规则时，同时保留两项拒绝字段并按原条件处理账务。伪造、未知值、重复字段和截断响应不得扩大可信证据。 |

Sub2API 后端建议在该仓库的 `backend` 目录执行下列定向验证。若触及公共调度器或契约文件，再覆盖对应的直接调用路径。

```bash
go test ./internal/handler ./internal/service -run 'Test(OpenAIGatewayHandlerImages_|OpenAIGatewayServiceForwardImages_OAuthBatch)'
```

复用 `TestOpenAIGatewayHandlerImages_RateLimitProofAcrossDispatches` 验证累计尝试，复用 `TestOpenAIGatewayServiceForwardImages_OAuthBatchReturnsPartialSuccess` 验证两个成功图位及使用量。原纯外部 API 通用 502 用例继续覆盖历史重试。NewAPI 从 `controller/image_gateway_edit_retry_test.go` 验证整条同步与 Studio 路径，并配合 `controller/image_studio_async_integration_test.go` 和账务合约核对归档与结算。跨层夹具提供实际可解码图片，按服务端收到的 POST 计数，对比外层请求数、网关转发数、图服内部生成 POST 数和两层结算。

## 兼容矩阵与发布交接

| 相邻版本 | 发布前确认 |
| --- | --- |
| 旧图服 ↔ 新 Sub2API | 保留原生 400／413／429 的准入识别，旧通用 502 作为旧语义收束，缺少结果字段按未知处理。 |
| 新图服 ↔ 旧 Sub2API | 新轮询与重选在图服内完成。获准独立发布的错误形状继续走旧网关已识别的契约，新增字段先经旧版严格解析回归。 |
| 旧 Sub2API ↔ 新 NewAPI | 新消费者可以解析旧码、裸 502 和既有头标记。已提交路径未带新正文字段时遵循既有保护，旧日志及 Studio 任务可读。 |
| 新 Sub2API ↔ 旧 NewAPI | 普通 JSON 保持既有头标记和限流证明。单独验证旧 JSON 与 SSE 消费方对新增 metadata 的处理，现有保护须阻止已提交请求重发。若存在不兼容，先发布接收端，再启用新版正文输出。 |

1. 图服额度修复可在兼容旧 Sub2API 后单独交付。跨层新增展示字段先由 NewAPI 支持新旧两版，再启用新 Sub2API 输出。修复生成证据、错误展示、入口恢复三个阶段各自留下可核验的请求与版本。
2. 生产按 [Sub2API 本地构建与蓝绿发布手册](/Users/tokk/Documents/Codex/runbooks/sub2api-upgrade-and-deployment.md) 发现现行镜像、源码、活动槽位与回滚对。本改动在同步图片角色实际执行时声明 `image` 范围。若改到共享路径且文本角色行为变化，重新评估范围。走现有控制器的 Mac 构建、直传和 10% → 50% → 100% → complete，按手册取观察与回滚证据。
3. 单独复核图服入口状态、等价模型映射、适用路径及已暂停账号回执。自然流量若只命中外部上游，仅覆盖外部路径。恢复私有入口前用已批准的受控路径核对文生图、参考图编辑、备选分支、可解码产物与账务，记录实际路由和请求。发布后按请求去重比较 403 后真实备选数、未知受理停止数、真实取回率、延迟分布和待核对积压。
4. 候选特有重复 POST、结果丢失、账务异常或无法解释的错误需停止放量。通过已安装控制器按当前 release ID 回退受影响图片槽，必要时先撤回新启用的私有路径。保留图服数据卷、人工暂停状态、未确认结算和回滚对象。回退后复核有效路由、真实终态及请求关联。相邻服务回退使用上表的兼容组合。

发布前待确认的条目为外部供应方可证明未受理的具体代码、混合组配置的最窄可靠来源、新超时与未知结果的完整 wire 形状，以及 #17630 当时的入口与实际可交付条件。测试命令供实施验证，本文件基于本地源码与已归档的事故记录。
