# 步骤 6、7 · 图服 HTTP 接口迁移与退役

[返回开发目录](README.md) · [步骤 4 批次判定](batch.md) · [内部 v1 退役开发总册](api-retirement-development.md)

**2026 年 12 月 15 日，sys1 图服已停用内部 v1。** 步骤 6 记录早期试用和双版协议，步骤 7 保留[内部 v1 退役计划](#sys1-内部-v1-退役计划)。客户端使用 Sub2API 的公开 `/v1`。实际发布及核对结果见[实现与学习记录](api-retirement-implementation.md)。

## 步骤 6 · 先验证收益

图服开发提供合成批次，网关开发用相同图片、数量和时间戳评估下列场景。记录两版分别能作出的判断、网关具体处理差异、可删除的推断逻辑和维护成本。复用图片字节，按传输模式分别准备一组两版共享的夹具。[JSON 工作结果](../../../src/cgimg/http_generate.py#L148)只含 `b64_json`，SSE 工作结果另含实际 `size`、`output_format`。禁止向两个版本重复提交同一真实任务。

| 对照样本 | 现有能力 | 试用决策 |
|---|---|---|
| 请求 4 张，完整 JSON 返回 2 张 | 比较请求数和有效图片数即可 | 只需显示缺图时结束工作，保留 v1 |
| 收到两个完整事件后断流 | v1 已有 `[DONE]`，可识别未完整传输 | 仅需判断断流时改进接收端 |
| 两次均完整返回 2/4，分别因容量不足和结果轮询超时停止 | v1 成功体无法区分原因 | 若网关确需分别统计容量问题与结果超时，先验证已有诊断能否满足，再考虑 v2 |

网关负责人提交至少一个 v1 无法兼容解决的实例和可验证的消费行为。记录试用入口、直连调用方、脚本、低频周期、负责人、基线、复核日及清理清单。若无明确收益或无法隔离试用流量，继续用 v1，跳过后续迁移。

### 第五阶段离线评估

2026-12-13 · 图服基线 `42d19e2` · 本地 Sub2API `release/v0.2.29-kkai` 的 `87a125fd2321f43bf597d8be79d4fb69d3195264`。以下使用合成图片和进程内请求。

| 对照样本 | 实际验证 |
|---|---|
| 请求 4 张，完整 JSON 返回 2 张 | 图服生成、编辑均返回 HTTP 200 和两张 PNG。网关用相同的 JSON 响应夹具跑 `ForwardImages`，验证普通请求和 `stream=true` 的多图请求均只访问替身一次，输出 HTTP 200，`ImageCount=2`，响应为 JSON。网关源码中的按图计费也使用该张数。 |
| 两个完整事件后断流 | 图服 ASGI 回归分别在第一、第二个完成事件后中断，确认此时无 `[DONE]`。跨块 PNG 仍组成一个完整事件。网关源码显示私有多图流式请求改走 JSON，私有单图 SSE 在解析事件前按结果未知处理。通用 SSE 的干净 EOF 不检查 `[DONE]`。 |
| 无可用账号或轮询超时，均完整返回 2/4 | 生成、编辑各走 JSON 与 SSE，共四组对照、八次请求。固定时间戳和图片字节后，两种原因的 v1 响应状态、响应头和正文相同。完整 SSE 恰有两个逐图完成事件和一个 `[DONE]`。每笔只记一条 `image_request_result`，以请求 UUID 和 `case_id` 关联 `image_request_admission.stop_reason`，可区分 `no_eligible_accounts` 和 `result_poll_timeout`。 |

[图服对照用例](../../../tests/test_http_api_migration.py)也验证了 `events.jsonl` 中没有合成提示词、凭据、邮箱和图片。按[部署指南](../../../deploy/README.md#定期复盘生图错误)查询时，一个网关请求 UUID 可能有多个图服 `case_id`，逐个核对。若相关事件因关闭留存或轮转而无法查到，原因记为 `unknown`。

Sub2API 的接收点位于该基线的 `backend/internal/service/openai_images.go`。`ForwardImages` 从第 829 行将多图流式请求转为上游 JSON，第 1470 行的 `webImageResponseOutputs` 按 `data[]` 中非空字符串类型的 `b64_json` 计数。成功体允许附加字段。`openai_images_failure.go` 第 331 行的 `webImageResultError` 要求顶层仅含 `error`，且只映射它能识别的私有结果错误。网关验证使用临时 Go overlay 和内存 HTTP 替身，覆盖接收、转发与返回张数。生产链路、实际账单、网关 SSE 接收及外部直连调用方未做动态验证。

**当时的决定是继续运行 v1。** 两种停止原因使用相同的交付和计数逻辑，事后排查可以查留存诊断。缺失图片的上游结果仍未确认，停止原因不能单独作为补发或调整计量的依据。

```sh
CGIMG_TASK_TIMEOUT=0 .venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_api_migration.py
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_image_sse.py -k 'disconnect_under_backpressure or spanning_transport_chunks'
env GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off go test -mod=readonly -overlay "$phase5_overlay" ./internal/service -run '^TestPhase5PrivateImagePartialJSON$' -count=1 -timeout=10s -v
```

上述三组分别通过 4、3、2 例。第三条在 Sub2API 的 `backend/` 下使用本机缓存的 Go 1.27.5。临时 overlay 复用 `openai_images_apikey_error_test.go` 的测试辅助函数，从图服用例取固定 PNG 和时间戳，给私有图服的 4 张请求注入两张 PNG 的 JSON 响应。分别设置 `stream=false` 和 `stream=true`，检查一次替身调用、HTTP 200、JSON 等值、`ImageCount=2` 和 `result.Stream == false`。该临时用例未写入网关仓库。Python 两组均有 Starlette TestClient 的既有弃用提醒。全量测试未运行。

### 双版适配与离线联调

2026-12-13 · 图服 `codex/phase5-api-assessment`，基线 `0d9112e` · Sub2API `codex/private-image-v2`，基线 `87a125fd2321`。

1. 图服继续提供三条 v1 路由。设置 `CGIMG_ENABLE_IMAGE_API_V2=1` 后，也提供 v2 模型、生成和编辑。
2. 在同一私有网络内，待联调的 Sub2API OpenAI API Key 账号使用 `http://kkai-chatgpt-web-image:8080/v2` 作为基础地址。原账号继续使用 `/v1`。要回切时，为后续新请求恢复该入口的 `/v1` 配置。
3. Sub2API 校验后消费私有摘要，并写一条 `openai.images.private_v2_summary` 诊断。网关按有效图片计数，公开 JSON 和逐图 SSE 使用原有格式。断流保留已验证图片，缺少完整尾部时不发送 `[DONE]`。模型目录复用原请求和缓存，管理侧图片自测验证并移除摘要。

[离线夹具](../../../tests/export_image_http_fixtures.py)由图服真实 HTTP 路由和本地调度器生成，图片来自合成 worker。一次请求 4 张且交付 2 张时，网关即可区分 `capacity` 和 `result_timeout`，无需按请求 ID 到图服查询。两种场景的公开正文相同，实收张数均为 2。JSON 和完整 SSE 均验证了这一点。网关继续将多图流式请求转为上游 JSON，离线多图 SSE 夹具直接验证解析器。

结果未确认、v2 路由未开启而返回 404、429 摘要矛盾时，双版账号均可见的网关回归确认只向 v2 发出一次请求。成功摘要声称的张数与实收矛盾时，仍按已校验张数交付。

#### NewAPI、Sub2API 和图服的本地 HTTP 验收

2026-12-13 · NewAPI 基线 `d23e44190`。通过回环 HTTP 请求实际鉴权、图片路由和标准计费逻辑。图服运行合成 worker。Sub2API 使用内存账本捕获扣费命令与用量记录，NewAPI 使用临时 SQLite。两个网关的测试单价分别为每张 0.01 和 500 单位。

| 场景 | 客户端收到 | Sub2API 与 NewAPI 的用量记录 |
|---|---|---|
| 容量不足、结果轮询超时，各请求 4 张 | v1、v2 均为 HTTP 200、2 张图 | 每次各写 1 笔，金额分别为 0.02 和 1,000 单位 |
| multipart 编辑 | v1、v2 均为 HTTP 200、1 张图 | 每次各写 1 笔，金额分别为 0.01 和 500 单位 |
| v2 完整 SSE | 1 张图和一次 `[DONE]` | 各写 1 笔、计 1 张，NewAPI 记 `end_reason=done` |
| v2 首图后截断 | 1 张图后结束，缺少 `[DONE]` | 各写 1 笔、计 1 张，NewAPI 记 `end_reason=eof` |

8 个样本各只访问一次图服，公开响应无私有摘要。NewAPI 未鉴权请求返回 401。NewAPI 用量日志可把 EOF 标为 `status=ok`，判断 SSE 完成时应核对 `end_reason=done` 或公开流中的 `[DONE]`。

本次跳过全量测试。真实上游、Sub2API PostgreSQL 事务、生产账单、延迟和峰值内存仍待验证。v2 试用和旧版退役继续按下文门槛推进。

### 同一执行结果，三个入口

以下为双版试用的接口与约束。

| 用途 | 来自 v1 的请求 | v2 候选入口 | 共享行为 |
|---|---|---|---|
| 生成 | `POST /v1/images/generations` | `POST /v2/images/generations` | [JSON 校验和默认值](../../../src/cgimg/http_api.py#L53) |
| 编辑 | `POST /v1/images/edits` | `POST /v2/images/edits` | [multipart 读取](../../../src/cgimg/http_edits.py#L133)、上传槽和请求时限 |
| 查模型 | `GET /v1/models` | `GET /v2/models` | [同一查询函数](../../../src/cgimg/http_api.py#L318)、同一目录，不附加摘要 |

1. [路径表](../../../src/cgimg/http_protocol_stats.py#L13)登记两版生成、编辑和模型查询。按匹配的路由确定版本，保持 [请求初始化](../../../src/cgimg/http_api.py#L239) 和错误处理一致。编辑复用生成流程，只创建一个上下文和一个截止时间。解析请求体之前的异常也要能根据匹配路由选择响应格式。
2. `Dispatcher.generate` 保持列表返回和原异常。v2 通过请求私有的 `DispatchOutcome` 读同一次调度写入的停止原因。该对象不进入输入模式或公开响应。成功保留既有次序并按请求数取图，零图沿用原异常处理。
3. HTTP 层负责选格式。调度、图片处理、诊断和计量共用原流程，不传版本参数，不从日志推断原因。v1 冻结状态码、响应头、JSON、错误字段、SSE 事件与顺序。只在私有 v2 图片响应中暴露摘要。CLI/MCP 的 `paths`、`image_paths` 及 `missing_slides` 保持独立。

**事件数量**　[已建立上下文并构造响应](../../../tests/test_http_request_logging.py#L44)时记录一次请求结果，含参数错误、受控上传超时、发头前的失败和已经构造的 SSE。401、早于初始化的坏 JSON、模型查询及[客户端在上传期间断开](../../../tests/test_http_edit_deadline.py#L17)均为零条。流在发头后中断不能补记第二条。

### JSON 候选契约

请求 4 张，图服因轮询超时返回 2 张时仍为 HTTP 200。示例用占位符代替图片字节。

```json
{
  "created": 1797120000,
  "data": [{"b64_json": "<image-1>"}, {"b64_json": "<image-2>"}],
  "summary": {"outcome": "partial", "requested_images": 4, "response_images": 2, "reason": "result_timeout"}
}
```

已匹配的两条 v2 图片路由在受控响应中返回四字段 `summary`。`response_images` 为 0 到 4 的整数，按最终列表项或逐图完成事件计数。两张内容相同的图计 2，多帧 GIF 计 1。`requested_images` 取进入共享生成函数后写入的 `image_requested`，为 1 到 4 的整数，默认 1。失败时如尚未设置该值，则为 `null`，不二次解析。未受控错误和传输中断可能没有摘要。模型、管理、健康检查和未匹配路由保持原状。

| `outcome` | 外层及数量约束 | `reason` |
|---|---|---|
| `complete` | 200，`created` 为 Unix 秒，`response_images = len(data) = n` | `null`，包括中途异常后已全部完成 |
| `partial` | 200，`0 < response_images = len(data) < n` | 下表中的公开字符串 |
| `failed` | 既有非 2xx 状态，保留 `error.type/code/message/param`，无 `data`，`response_images = 0` | 与公开 `error.code` 相同 |

只在部分交付时按[摘要映射](../../../src/cgimg/http_image_summary.py#L12)将内部停止原因转换为下表中的字符串。为新增内部值补归类测试，未知值默认不披露。

| 公开原因 | 内部 `stop_reason` |
|---|---|
| `capacity` | `worker_limit`、`pool_lock_busy`（步骤 2 新增）、`no_eligible_accounts`、`no_accounts_configured`、`replacement_shortfall`、`reselection_exhausted`、`upstream_quota_exhausted` |
| `request_deadline` | `request_deadline` |
| `result_timeout` | `result_poll_timeout` |
| `processing_failed` | `submit_failed`、`account_store_unavailable`、`upscale_failed`、`content_policy_violation`、`local_file_required`、`text_only_response`、`image_result_missing`、`image_upstream_turn_error` |
| `mixed` | `mixed_worker_errors` |
| `unknown` | `reservation_failed`、`worker_failed`、缺失或未知值 |

零图时先按[批次优先级](batch.md)处理混合及历史错误。以下单一故障由[原错误映射](../../../src/cgimg/http_api.py#L349)决定状态。上传或派发前整单预算耗尽返回 504，已派发后轮询超时沿用 502，二者的公开码均为 `image_request_timeout`。等位耗尽返回 429 和既有 `Retry-After`。以下为派发前超时的响应。

```json
{
  "error": {"type": "server_error", "code": "image_request_timeout", "message": "The image request deadline was exceeded.", "param": null},
  "summary": {"outcome": "failed", "requested_images": 4, "response_images": 0, "reason": "image_request_timeout"}
}
```

### SSE 与不完整响应

`stream=true` 的成功响应沿用[整批校验、逐图发送](../../../src/cgimg/http_image_stream.py#L17)。按 SSE 空行划分事件，允许一个事件跨多个网络块。保留每张图片的 `image_generation.completed` 或 `image_edit.completed` 及原字段。校验后、消耗图片队列前固定摘要。仅 v2 在所有逐图事件之后发送一次如下尾部。

```text
event: image_batch.completed
data: {"type":"image_batch.completed","summary":{"outcome":"partial","requested_images":4,"response_images":2,"reason":"result_timeout"}}

data: [DONE]

```

空结果沿用 502。发头前的受控失败使用非 2xx JSON，不发完成事件。第二张缺少必要元数据时，即便第一张有效也按[整批校验失败](../../../tests/test_http_image_sse.py#L122)返回 502、`response_images=0`，不能先发第一张。接收端检查实际有效图片数、请求数、摘要、事件顺序和唯一终止标志。摘要仅说明图服构造了多少张图片。网关实收和下游实收分别观测，摘要不能作为计量或重试依据。

截断、摘要缺失或重复、计数矛盾、未知格式、意外 404 和连接超时均保留已完整验证的图片，并将未确认结果单列。不得伪造完成事件、依据摘要覆盖既有计量和终止规则，或把同一图片请求重发给另一版本。

### Sub2API 适配

以下保留早期适配方案，行号以 Sub2API 提交 `f7eb869b4` 的 `backend/internal/` 为基准。退役时按[网关分册](api-retirement-gateway.md)对照目标提交。旧客户端继续消费原有成功体、错误、响应头和事件。

| 位置 | 变更与验证 |
|---|---|
| `service/openai_images.go:1102` | 私有图服识别精确匹配旧基地址。并存期仅为该图服同时识别两个版本。复核 `service/openai_images_failure.go:147`、`service/openai_image_recovery.go:93`、`handler/openai_images.go:301,349` 的错误、恢复和忙时行为。 |
| `service/openai_images.go:1204`、`service/openai_endpoint_url.go:8` | 复用现有版本后缀处理。测试带或不带末尾斜杠的基地址，断言最终三条路径各只有一个版本段。保留其他服务的通用地址构造。 |
| `service/upstream_models.go:1222,1438`、`service/openai_models_list.go:42` | 管理端同步、预览及公开列表复用目录请求。分别覆盖冷缓存和命中缓存，确认切换后不会再向旧路径查询。 |
| `service/openai_images.go:914-944,1342,1485`、`service/openai_images_failure.go:331` | 在旧版严格校验前独立解析私有 v2，核对摘要和有效图片后还原旧外层。现有 422 和 502 结果错误解析要求顶层仅有 `error`，不得放宽通用校验。对外去掉摘要，保留实际张数与旧错误语义。 |
| `service/openai_images.go:829,1027-1031` | 当前多图流式请求转成批量 JSON，单图收到私有 SSE 会进入失败分支。试用前补齐私有 v2 单图事件解析，内部消费摘要，保留对外逐图及结束事件。多图仍按[现有批量路径](../../../deploy/README.md#L120)验收，另外直连替身验证多图 SSE。 |
| `server/routes/gateway.go:232,266-270,428-431` | 保留公开 `/v1/models`、生成、编辑、无前缀和异步入口。沿既有外层客户端验证。 |

### 兼容矩阵和试用次序

| 图服 | 网关 | 新请求路径与验收 |
|---|---|---|
| 仅 v1 | 旧版 | 固定三条路由、状态、响应头、JSON、SSE、实际图片数和计量基线 |
| 双版 | 旧版 | 仅 v1，旧行为与基线一致 |
| 仅 v1 | 双版 | 接收端可先交付，保持 v1 |
| 双版 | 双版 | 默认 v1，指定一个入口试用 v2，核对三条路径和对外格式 |
| 双版 | 已迁移 | 默认 v2，逐批迁移旧直连、脚本和备用配置 |
| 仅 v2 | 已迁移 | 仅内部 v2，对外兼容基线。禁止搭配仅支持 v1 的网关 |

每笔请求在入口确定版本，执行中不切换。先验证接收端，再试用一个可回切入口。按操作、张数和传输方式预先登记观察时长、同配置基线、最少样本数和容差。逐组对照完整率、部分率、零图率、429、超时率、P95 和峰值内存，区分校验失败。样本不足或超过容差时暂停扩大。

**进入下一批**要求已展示约定收益，实际图片和计量可核对，丢图、重复执行、重复结算和对外协议破坏均为零。发现正确性问题立即将后续新请求切回 v1，保留已收图片和未决记录。复核时若收益不足，迁回试用方，排空后删除 v2 三条路由、专用格式、开关和样本，保留通用修复。到此结束。

## 步骤 7 · 单独交付退役清理

### sys1 内部 v1 退役计划

这份计划保留 2026 年 12 月 15 日切换前的基线和门禁。范围限于图服私网的 `GET /v1/models`、`POST /v1/images/generations`、`POST /v1/images/edits`。客户端访问网关公开的 `/v1`，可以沿用现有 SDK 和请求格式。SQLite 存储退役工作与协议版本独立。

各阶段的代码阅读顺序、反例、验收记录和回退决定见[五阶段开发总册](api-retirement-development.md)。按角色查阅[图服 HTTP](api-retirement-http.md)、[网关与调用方](api-retirement-gateway.md)及[测试与计费](api-retirement-testing.md)。

**评估依据**　已知图服主机名对应 1 条有效网关配置，指向内部 v2。检查到的网关日志含 98 条完整、5 条部分交付的 v2 摘要。这些摘要证明 v2 有实际使用，无法覆盖直连、模型查询或所有失败。图服关闭了访问日志，现有业务事件只记生成或编辑。12 月 15 日只读复核时，图片网关在用版本为 `352709d61e`，可回退版本 `87a125fd23` 仍依赖内部 v1。本次没有变更 sys1。

| 顺序 | 负责方与改动 | 满足什么条件才继续 |
|---|---|---|
| 1. 补齐统计 | 图服保持双版，在请求入口按固定版本、三种操作和结果类别计数，覆盖未鉴权、参数错误、断连和直连。单列可确认的测试与探活。网关统计发往图服的内部版本。 | 用隔离样例验证六条路径都能计数，记录采集起止、重启和缺口。仅留聚合，不记录原始 URL、请求体、凭据或图片。 |
| 2. 消除回退依赖 | Sub2API 通过正常图片角色发布，让当前和可回退版本均能消费 v2。核对部署配置、冷缓存模型查询、管理自测、直连工具、定时任务和 `.deploy/smoke.py`。 | 每个调用方均已迁移或停用。隔离演练切回备用版，无需改回内部 v1。保留可恢复双版的图服镜像及配置。 |
| 3. 核对交付与计费 | 网关和图服用合成夹具覆盖 JSON、SSE、单图、多图、编辑、部分交付、断流和失败。优先从已有自然请求核对生成和编辑的交付、用量与最终账单。 | 公开响应无私有摘要，完整流只有一次结束标记，截断流无虚假完成。实收张数与最终计费一致，无重复提交、重复扣费或跨版本重放。样本不足单列，缺失业务验收时保留双版。 |
| 4. 先停用 | 双版镜像增加独立的内部 v1 开关，默认开启。禁止同时关闭两版。统计覆盖完整、无未解释的 v1 请求后，先排空既有请求，再关闭内部 v1，保留旧路径命中计数。 | 在私网验证旧路径停用、v2 可用，复查三条公开接口及低频任务。发现真实旧调用、异常 404、丢图或计费不一致，立即恢复双版，核对已有结果，禁止自动重发。 |
| 5. 再删代码 | 单独发版移除图服内部 v1、过渡开关和旧样例。确认全部允许回退的组合都支持 v2，再移除网关的内部 v1 分支。 | 重跑公开协议、交付、计费与回退验收。将部署示例和测试改为保留版本，归档变更前后的版本、计数及处置结果。 |

**学习环境的短验收选择。** 先确认所有调用方都可枚举。逐一运行代表性工作流，低频任务可在隔离环境按同一调用路径演练。确认采集没有缺口、内部 v1 只有可解释的测试、现用及可回退的网关均通过 v2 验收，且交付与最终计费已核对，再安排可逆停用。此路径不能排除未登记的低频调用。若清单不完整，保持双版并按下列建议观察。无需为凑样本重复发起真实生图。

### 常规观察与删除条件

图服和网关负责人共同确认下列条件。时间为建议值，按业务调用周期调整。资料有缺口时登记阻塞项、负责人和下次复核日。

- v2 已稳定并设为默认。可用且已通知迁移示例、停用日期和回退办法后，建议两版并存至少 30 天。
- 图服入口与网关按路径核对三条旧路由，覆盖失败和直连。扣除已确认的探活与测试后，建议连续 14 天无真实 v1 流量。两段观察期可重叠。采集缺失或来源不明时不能判定零流量。
- 调用方逐一确认迁移或停用。低频任务覆盖一次实际周期或完成等价验收。核对回退配置，保留并验证上一组兼容双版的镜像与配置。

**清理顺序**

1. 完成可逆停用验收，将网关测试使用的旧版响应迁为独立的公开预期。换版前停止新请求，按[SQLite 排空与同库恢复](account-pool-rollout.md#L169)和[运行时约束](runtime.md)核对活动请求、活动图片、在途传输、生成与维护进程、未决和待收尾记录。状态不可读时暂停清理。
2. 图服删除 v1 生成、编辑和模型路由，清理路径表、旧格式、临时包装并核对[图服编辑提示](../../../src/cgimg/http_result_errors.py#L25)。保留网关面向客户端的 `/v1/images/edits` 提示。保留共享模型目录、健康检查、管理入口和 CLI/MCP 的独立模型查询。
3. 所有图服实例及允许的回退组合都支持 v2 后，网关移除内部 v1 基地址、解析分支、临时切换配置和迁移专用监控。保留面向客户端的转换逻辑及外部 v1。
4. 更新[部署说明](../../../deploy/README.md#L15)、示例和脚本来源。清查本机 `.deploy/smoke.py:27-33` 的旧查询和生成检查，该目录[未纳入版本控制](../../../.gitignore#L23)。共用测试迁至保留版，移除过渡期重复样本，保留历史记录。

**单版回退**先恢复支持双版的图服，验证三条路由后再按需恢复配套网关。只切换新请求，保留持久数据和未决结果。

## 离线验收与定向命令

新增合成图片夹具和替身 HTTP 接收端，按矩阵记录图服与网关提交、样例、发送次数、可解码张数、请求结果事件数、计量次数和对外快照。同一传输模式下 v1 和 v2 复用合成结果，JSON 与 SSE 共用图片字节。请求输入校验失败时零次调度。SSE 输出校验失败时已经调度一次，返回 502 JSON 和零图，不得再次调度。

| 样例 | 必查断言 |
|---|---|
| 完整、请求 4 张返回 2 张、零图、校验失败 | JSON 与 SSE 数量一致，部分原因逐项对表。错误覆盖 400、401、413、422、429、502、503、504 和原响应头，含 401 的 `WWW-Authenticate`。测坏 JSON、上传中断与请求结果事件 0/1 边界 |
| multipart 编辑、生成、GIF | 上传槽归还，正常请求级事件一次，逐图顺序不变。失败在发头前返回 JSON |
| SSE 跨块、首图后断流、摘要后缺结束、摘要重复或计数矛盾 | 每张有效图片只计一次，未确认状态保留，无版本重发。网关对外无私有字段或事件 |
| 冷缓存查模型、后台同步和预览、备用配置 | 最终请求路径正确，目录及原公开列表兼容 |
| 退役后用原方法请求三个已移除路径 | 404，无重定向、无调度和业务执行。保留版三条路径与网关外部 v1 仍通过 |

以下为历史双版联调命令。开发时按[测试与计费分册](api-retirement-testing.md)选择定向检查。前两条从图服执行。两条 Go 命令从 Sub2API 的 `backend/` 执行，使用本机缓存的 Go 1.27.5 并关闭依赖下载。退役后改跑保留版和旧路径负例。

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_http_image_v2.py tests/test_http_api_migration.py tests/test_http_api.py tests/test_http_image_sse.py tests/test_http_edits.py tests/test_http_edit_deadline.py tests/test_http_request_logging.py tests/test_http_result_errors.py tests/test_http_batch_outcomes.py tests/test_http_admission_stop.py tests/test_http_dispatch.py tests/test_http_dispatch_failures.py tests/test_http_request_deadline.py
.venv/bin/python -B -m tests.export_image_http_fixtures > /tmp/cgimg-http-fixtures.json

env GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off CGIMG_HTTP_FIXTURES=/tmp/cgimg-http-fixtures.json go test -mod=readonly ./internal/service -run '^(TestPrivateImageProtocol.*|TestAccountTestService_OpenAIImageAPIKey(UsesConfiguredV1BaseURL|OmitsUnsupportedResponseFormat))$' -count=1 -timeout=30s -v
env GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off GOVCS='*:off' GOFLAGS='' GOWORK=off go test -mod=readonly -tags unit ./internal/handler -run '^(TestPrivateImageProtocolNoReplayAcrossVersions|TestOpenAIGatewayHandlerImages_WebImageReplayBoundary)$' -count=1 -timeout=35s -v
```

图服 496 例通过，Starlette TestClient 有一条既有弃用提醒。随后调整测试环境隔离，工厂用例以同一 pytest 选项加 `tests/test_http_image_v2.py -k default_factory` 单独复测通过。夹具导出 32 条响应，两次导出内容一致。服务及网关定向 Go 测试、两个仓库的 `git diff --check` 均通过。全量测试未运行。
